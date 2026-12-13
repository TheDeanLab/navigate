# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Import per-strip BigStitcher corrections without changing acquisition metadata.

Corrections act in specimen XYZ micrometers, after the complete optical and
trajectory transform. They are independent of proxy sampling and BDV's XYZ
array ordering, so the same corrections can be applied to the full raw strips.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit
from urllib.request import url2pathname
import xml.etree.ElementTree as ET

import numpy as np

if TYPE_CHECKING:
    from navigate.model.slab_export import ReconstructionProfile
    from navigate.model.slab_reader import SavedSlab
    from navigate.tools.slab_derived_optics import DerivedOpticalGeometry

_SCHEMA = "navigate.slab.tile-registration"


def _encoded(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_encoded(value)).hexdigest()


def _matrix(value: Any) -> np.ndarray:
    array = np.asarray(value)
    if array.dtype.kind not in "iuf" or array.shape != (4, 4):
        raise ValueError("Registration requires a real 4 by 4 matrix")
    array = array.astype(float)
    if (
        not np.isfinite(array).all()
        or not np.array_equal(array[3], [0, 0, 0, 1])
        or np.linalg.cond(array[:3, :3]) > 1e10
    ):
        raise ValueError("Registration affine is nonfinite, projective or singular")
    return array


@dataclass(frozen=True)
class TileRegistration:
    """Validated acquisition-bound residual corrections for selected strips.

    Parameters
    ----------
    document_json : str
        Serialized versioned artifact from :func:`import_bdv_registration`.
        Optical/timing assumptions and exact attempts are bound independently
        from the downstream fitting method and its quality report.
    """

    document_json: str

    def __post_init__(self) -> None:
        value = json.loads(self.document_json)
        fields = {
            "schema",
            "schema_version",
            "source_manifest_identity",
            "profile_sha256",
            "derived_optics_fingerprint",
            "method",
            "evidence",
            "entries",
        }
        if not isinstance(value, dict) or set(value) != fields:
            raise ValueError("Invalid tile registration fields")
        if (
            value["schema"] != _SCHEMA
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
        ):
            raise ValueError("Unsupported tile registration schema")
        for name in ("source_manifest_identity", "profile_sha256"):
            digest = value[name]
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise ValueError(f"Invalid registration {name}")
        derived = value["derived_optics_fingerprint"]
        if derived is not None and (
            not isinstance(derived, str)
            or len(derived) != 64
            or any(c not in "0123456789abcdef" for c in derived)
        ):
            raise ValueError("Invalid registration optical fingerprint")
        if (
            not isinstance(value["method"], str)
            or not value["method"].strip()
            or not isinstance(value["evidence"], dict)
        ):
            raise ValueError("Registration requires method and evidence metadata")
        if not isinstance(value["entries"], list) or not value["entries"]:
            raise ValueError("Registration requires selected strips")
        seen = set()
        for item in value["entries"]:
            if not isinstance(item, dict) or set(item) != {
                "sweep_index",
                "sweep_id",
                "attempt_id",
                "view_id",
                "channel_id",
                "correction_xyz",
            }:
                raise ValueError("Invalid registration entry fields")
            for name in ("sweep_index", "attempt_id"):
                if type(item[name]) is not int or item[name] < 0:
                    raise ValueError("Invalid registration strip identity")
            for name in ("sweep_id", "view_id", "channel_id"):
                if not isinstance(item[name], str) or not item[name]:
                    raise ValueError("Invalid registration strip identity")
            if item["sweep_index"] in seen:
                raise ValueError("Duplicate registration strip")
            seen.add(item["sweep_index"])
            item["correction_xyz"] = _matrix(item["correction_xyz"]).tolist()
        value["entries"].sort(key=lambda item: item["sweep_index"])
        object.__setattr__(self, "document_json", _encoded(value).decode())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> TileRegistration:
        """Load a detached registration artifact, rejecting malformed matrices."""
        return cls(_encoded(dict(value)).decode())

    def to_dict(self) -> dict[str, Any]:
        """Return a detached registration document."""
        return json.loads(self.document_json)

    @property
    def fingerprint(self) -> str:
        """Return a stable content fingerprint for viewer/export provenance."""
        return hashlib.sha256(self.document_json.encode()).hexdigest()

    def validate_binding(
        self,
        source: SavedSlab,
        profile: ReconstructionProfile,
        derived: DerivedOpticalGeometry | None = None,
    ) -> None:
        """Check source, optical/timing assumptions, and selected raw attempts."""
        document = self.to_dict()
        if document["source_manifest_identity"] != source.manifest.identity_hash:
            raise ValueError("Tile registration belongs to another acquisition")
        if document["profile_sha256"] != _digest(profile.to_dict()):
            raise ValueError("Tile registration timing/profile differs from export")
        if document["derived_optics_fingerprint"] != (
            None if derived is None else derived.fingerprint
        ):
            raise ValueError("Tile registration optical geometry differs from export")
        available = {saved.attempt.sweep_index: saved for saved in source.sweeps}
        for item in document["entries"]:
            saved = available.get(item["sweep_index"])
            if saved is None or (
                item["sweep_id"],
                item["attempt_id"],
                item["view_id"],
                item["channel_id"],
            ) != (
                str(saved.sweep.sweep_id),
                saved.attempt.stream.attempt_id,
                saved.sweep.view.view_id,
                saved.sweep.channel,
            ):
                raise ValueError(
                    "Tile registration references an unavailable or different strip attempt"
                )

    def corrections(self) -> dict[int, np.ndarray]:
        """Return specimen-space corrections keyed by original sweep index."""
        return {
            v["sweep_index"]: np.asarray(v["correction_xyz"])
            for v in self.to_dict()["entries"]
        }


def bdv_registration_matrices(path: str | Path) -> dict[int, np.ndarray]:
    """Compose a single-timepoint SPIM Data registration list in XML order.

    SPIM Data concatenates each listed affine to the right of the accumulated
    model. For example, a residual translation listed before the calibration
    yields ``translation @ calibration``.
    """
    root = ET.parse(path).getroot()
    result = {}
    for node in root.findall("./ViewRegistrations/ViewRegistration"):
        if node.attrib.get("timepoint") != "0":
            raise ValueError("Only timepoint zero is supported for slab registration")
        setup = int(node.attrib["setup"])
        if setup < 0 or setup in result:
            raise ValueError("Duplicate or invalid BDV setup registration")
        matrix = np.eye(4)
        transforms = node.findall("ViewTransform")
        if not transforms:
            raise ValueError("BDV setup has no registration transform")
        for transform in transforms:
            if transform.attrib.get("type") != "affine":
                raise ValueError("Only affine BDV registration is supported")
            values = np.asarray(
                [float(v) for v in (transform.findtext("affine") or "").split()]
            )
            if values.size != 12:
                raise ValueError("BDV affine requires twelve values")
            affine = np.eye(4)
            affine[:3] = values.reshape(3, 4)
            matrix = matrix @ _matrix(affine)
        result[setup] = _matrix(matrix)
    if not result:
        raise ValueError("BDV XML has no view registrations")
    return result


def import_bdv_registration(
    export_directory: str | Path,
    registered_xml: str | Path,
    *,
    method: str = "BigStitcher residual registration",
    evidence: Mapping[str, Any] | None = None,
) -> TileRegistration:
    """Import corrections from a separately saved BigStitcher XML project.

    The completed export sidecar supplies the original proxy/crop affine and
    raw stream identities. No image data or original XML is rewritten. The
    returned correction is ``registered_world @ inverse(exported_world)``.
    """
    directory = Path(export_directory)
    sidecar = directory / "export_manifest.json"
    document = json.loads(sidecar.read_text())
    if document.get("state") != "complete":
        raise ValueError("Registration requires a complete published BDV export")
    setups = document["setups"]
    expected = {item["setup_id"] for item in setups}
    if len(expected) != len(setups) or set(document["completed_setup_ids"]) != expected:
        raise ValueError("BDV export setup identities are incomplete or duplicated")
    baseline_path = directory / document["xml_file"]
    before = bdv_registration_matrices(baseline_path)
    after = bdv_registration_matrices(registered_xml)
    if set(before) != expected or set(after) != expected:
        raise ValueError("Registered XML setup identities differ from BDV export")

    def geometry(path: Path) -> dict[int, tuple[int, ...]]:
        root = ET.parse(path).getroot()
        result = {}
        for node in root.findall("./SequenceDescription/ViewSetups/ViewSetup"):
            identity = int(node.findtext("id"))
            shape = tuple(int(v) for v in node.findtext("size").split())
            if identity in result or len(shape) != 3 or min(shape) < 1:
                raise ValueError("Invalid or duplicate BDV setup geometry")
            result[identity] = shape
        return result

    def pixels(path: Path) -> tuple[str, Path]:
        def local_path(value: str) -> Path:
            # SPIM Data's Java writer uses URI-valued absolute BasePath entries,
            # including escaped spaces. Only local files may bind this export.
            address = urlsplit(value)
            if address.scheme == "file":
                if (
                    address.netloc not in ("", "localhost")
                    or address.query
                    or address.fragment
                ):
                    raise ValueError("BDV image paths must refer to local files")
                # Decode using this platform's file-URI rules. On Windows,
                # /C:/... must become C:\\... rather than a rooted, drive-less path.
                return Path(url2pathname(address.path))
            if "://" in value:
                raise ValueError("BDV image paths must refer to local files")
            return Path(value)

        root = ET.parse(path).getroot()
        base = local_path(root.findtext("BasePath") or ".")
        if not base.is_absolute():
            base = path.parent / base
        loader = root.find("./SequenceDescription/ImageLoader")
        if loader is None:
            raise ValueError("BDV XML has no image loader")
        filename = loader.findtext("n5") or loader.findtext("hdf5")
        if not filename:
            raise ValueError("Registration supports the exported N5 or HDF5 loader")
        return loader.attrib.get("format", ""), (base / local_path(filename)).resolve()

    if geometry(baseline_path) != geometry(Path(registered_xml)):
        raise ValueError("Registered XML image dimensions differ from BDV export")
    if pixels(baseline_path) != pixels(Path(registered_xml)):
        raise ValueError("Registered XML refers to different image data")
    entries = []
    for item in setups:
        index = item["setup_id"]
        base = _matrix(item["affine_xyz_from_xyz"])
        if not np.allclose(before[index], base, rtol=1e-12, atol=1e-9):
            raise ValueError(
                "Original BDV XML was changed; preserve the baseline export"
            )
        correction = after[index] @ np.linalg.inv(base)
        correction[3] = [0, 0, 0, 1]
        entries.append(
            {
                "sweep_index": index,
                "sweep_id": item["sweep_id"],
                "attempt_id": item["attempt_id"],
                "view_id": item["view_id"],
                "channel_id": item["channel_id"],
                "correction_xyz": correction.tolist(),
            }
        )
    context = document["source_context"]
    derived = context.get("derived_optics")
    from navigate.tools.slab_derived_optics import DerivedOpticalGeometry

    return TileRegistration.from_dict(
        {
            "schema": _SCHEMA,
            "schema_version": 1,
            "source_manifest_identity": document["source_manifest_identity"],
            "profile_sha256": _digest(context["profile"]),
            "derived_optics_fingerprint": (
                None
                if derived is None
                else DerivedOpticalGeometry.from_dict(derived).fingerprint
            ),
            "method": method,
            "evidence": {
                **dict(evidence or {}),
                "export_manifest_sha256": hashlib.sha256(
                    sidecar.read_bytes()
                ).hexdigest(),
                "initial_xml_sha256": hashlib.sha256(
                    baseline_path.read_bytes()
                ).hexdigest(),
                "registered_xml_sha256": hashlib.sha256(
                    Path(registered_xml).read_bytes()
                ).hexdigest(),
            },
            "entries": entries,
        }
    )


def main(argv: list[str] | None = None) -> int:
    """Import a separately saved project into a new, acquisition-bound artifact."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export_directory", type=Path)
    parser.add_argument("registered_xml", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--evidence", type=Path, help="Registration quality report JSON"
    )
    args = parser.parse_args(argv)
    result = import_bdv_registration(
        args.export_directory,
        args.registered_xml,
        evidence=(
            None if args.evidence is None else json.loads(args.evidence.read_text())
        ),
    )
    with args.output.open("x") as output:
        json.dump(result.to_dict(), output, indent=2, allow_nan=False)
        output.write("\n")
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
