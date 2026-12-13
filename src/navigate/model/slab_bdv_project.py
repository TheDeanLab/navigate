# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Portable BigStitcher metadata over original indexed Zarr pixels.

This is a project description, not an image export. The Fiji OME-Zarr loader
selects the acquired channel/timepoint/position from each six-dimensional
array. A standard split loader crops padding and unusable camera edges without
copying pixels. Compatibility metadata lives only in the new project; the sole
additional source-root file is the Zarr-v2 group marker, when absent.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import ntpath
import nturl2path
import os
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import posixpath
import shutil
import tempfile
from typing import Any
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, urlsplit

import numpy as np

from navigate.model.data_sources.slab_bdv_export import _atomic_bytes
from navigate.model.metadata_sources.slab_bdv_metadata import BdvSetup, slab_bdv_xml
from navigate.model.slab_neuroglancer import _optical_snapshot
from navigate.model.slab_profiles import default_reconstruction_profile
from navigate.model.slab_reader import open_saved_slab
from navigate.model.slab_export import ReconstructionProfile
from navigate.tools.slab_reconstruction import SweepTransform
from navigate.tools.slab_derived_optics import DerivedOpticalGeometry

_SCHEMA = "navigate.slab.bdv-project"
_LOADER = "bdv.multimg.zarr"
_GROUP = b'{"zarr_format":2}\n'
_MAX_XML_BYTES = 32 * 1024 * 1024


def _json(value: Any) -> bytes:
    return (
        json.dumps(value, indent=2, allow_nan=False, sort_keys=True) + "\n"
    ).encode()


def _xml(root: ET.Element) -> bytes:
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _project_xml(
    setups: Sequence[BdvSetup],
    source_paths: Sequence[str],
    indices: Sequence[list[int]],
    shapes: Sequence[tuple[int, int, int]],
    crops: Sequence[tuple[int, int, int]],
    source_root: str,
) -> bytes:
    """Describe standard Zarr selection and zero-copy retained-volume cropping."""
    root = ET.fromstring(slab_bdv_xml(setups))
    sequence = root.find("SequenceDescription")
    assert sequence is not None
    sequence.remove(sequence.find("ImageLoader"))
    original = deepcopy(sequence)
    for node, shape in zip(original.findall("ViewSetups/ViewSetup"), shapes):
        node.find("size").text = " ".join(str(n) for n in shape[::-1])
    wrapper = ET.SubElement(
        sequence, "ImageLoader", {"format": "split.viewerimgloader"}
    )
    # 9.0.11 writes version 3.1 but reads hyperslice indices only for 3.0.
    # 3.0 is also accepted by the corrected upstream loader.
    loader = ET.SubElement(
        wrapper,
        "ImageLoader",
        {
            "format": _LOADER,
            "version": "3.0",
            "zarr.version": "ZarrV2",
        },
    )
    ET.SubElement(loader, "zarr", {"type": "relative"}).text = source_root
    groups = ET.SubElement(loader, "zgroups")
    definitions = ET.SubElement(wrapper, "SetupIds")
    for setup, path, selection, start in zip(setups, source_paths, indices, crops):
        ET.SubElement(
            groups,
            "zgroup",
            {
                "setup": str(setup.setup_id),
                "tp": "0",
                "path": path,
                # The misspelling is the upstream file-format field name.
                "indicies": " ".join(str(i) for i in selection),
            },
        )
        definition = ET.SubElement(definitions, "SetupIdDefinition")
        stop = tuple(a + n - 1 for a, n in zip(start, setup.shape_zyx))
        for tag, text in (
            ("NewId", str(setup.setup_id)),
            ("OldId", str(setup.setup_id)),
            ("min", " ".join(str(n) for n in start[::-1])),
            ("max", " ".join(str(n) for n in stop[::-1])),
        ):
            ET.SubElement(definition, tag).text = text
    wrapper.append(original)
    return _xml(root)


def export_bigstitcher_project(
    source_dir: str | Path,
    profile: ReconstructionProfile | None = None,
    *,
    output_directory: str | Path | None = None,
    incomplete_policy: str = "error",
    sweep_indices: Sequence[int] | None = None,
    derived_optics: DerivedOpticalGeometry | None = None,
) -> Path:
    """Publish metadata pointing to verified original pixels, without image I/O.

    Parameters
    ----------
    source_dir : str or pathlib.Path
        Acquisition directory or manifest. Its exclusive lease must be available.
    profile : ReconstructionProfile, optional
        Source-bound image timing/orientation. Missing physical timing is marked
        assumed, using the same policy as the Neuroglancer geometric preview.
    output_directory : str or pathlib.Path, optional
        New directory inside the acquisition. Defaults to
        ``visualization/bigstitcher``. Keep the acquisition and project together.
    incomplete_policy : {'error', 'skip'}
        Incomplete acquisition requires explicit selection of ``skip``.
    sweep_indices : sequence of int, optional
        Original completed sweep indices to expose, preserving their identities.
    derived_optics : DerivedOpticalGeometry, optional
        Explicit camera-basis replacement for historical processing only.

    Returns
    -------
    pathlib.Path
        Published project directory containing ``dataset.xml``.
    """
    if incomplete_policy not in ("error", "skip"):
        raise ValueError("Incomplete policy must be error or skip")
    with open_saved_slab(
        source_dir,
        incomplete_policy="reject" if incomplete_policy == "error" else "skip",
    ) as source:
        output = (
            source.root / "visualization" / "bigstitcher"
            if output_directory is None
            else Path(output_directory).expanduser().absolute()
        )
        if ".." in output.parts:
            raise ValueError("Project output must not contain parent traversal")
        if output == source.root or source.root not in output.parents:
            raise ValueError(
                "BigStitcher project must be inside its acquisition directory"
            )
        for path in (output, *output.parents):
            if path == source.root:
                break
            if path.is_symlink():
                raise ValueError("BigStitcher project path must not traverse symlinks")
        if output.exists():
            raise FileExistsError(
                "BigStitcher project already exists; choose a new directory"
            )
        available = {saved.attempt.sweep_index for saved in source.sweeps}
        if sweep_indices is not None:
            if (
                not isinstance(sweep_indices, Sequence)
                or not sweep_indices
                or any(type(i) is not int or i < 0 for i in sweep_indices)
                or len(set(sweep_indices)) != len(sweep_indices)
                or not set(sweep_indices).issubset(available)
            ):
                raise ValueError("Select unique completed acquisition sweep indices")
            source = replace(
                source,
                sweeps=tuple(
                    s for s in source.sweeps if s.attempt.sweep_index in sweep_indices
                ),
            )
        warnings: list[str] = []
        if profile is None:
            profile, warnings = default_reconstruction_profile(source)
        if not isinstance(profile, ReconstructionProfile):
            raise TypeError("BigStitcher requires a ReconstructionProfile")
        if profile.source_manifest_identity != source.manifest.identity_hash:
            raise ValueError("Reconstruction profile belongs to another acquisition")
        expected = {(s.view.view_id, s.channel) for s in source.manifest.plan.sweeps}
        if {(b.view_id, b.channel_id) for b in profile.bindings} != expected:
            raise ValueError(
                "Profile bindings must exactly cover planned views/channels"
            )
        if any(b.calibration.timing.provenance == "assumed" for b in profile.bindings):
            warnings.append(
                "Timing includes assumptions; this is not measured optical reconstruction."
            )
        optics, optical_warnings = _optical_snapshot(source, None)
        warnings.extend(optical_warnings)
        if derived_optics is not None:
            if (
                not isinstance(derived_optics, DerivedOpticalGeometry)
                or derived_optics.source_manifest_identity
                != source.manifest.identity_hash
            ):
                raise ValueError("Derived optics belong to another acquisition")
            if any(
                not np.array_equal(b.calibration.registration_xyz, np.eye(4))
                for b in profile.bindings
            ):
                raise ValueError("Derived optics require identity profile registration")
            optics = derived_optics.geometry.to_dict()
            serial = source.manifest.confirmed_context.get("camera_serial")
            if (
                len(optics["views"]) == 1
                and serial is not None
                and optics["views"][0]["camera_identity"]
                and optics["views"][0]["camera_identity"] != str(serial)
            ):
                raise ValueError(
                    "Derived optical camera identity differs from acquired camera"
                )
            warnings.append(
                "Derived optical geometry changes camera vectors only; acquired stage positions and raw pixels are preserved. Re-evaluate overlap under this geometry."
            )
        if optics is not None and any(
            v["qualification"]["status"] != "measured" for v in optics["views"]
        ):
            warnings.append(
                "Optical geometry is nominal or imported, not physically calibrated."
            )
        if not source.source_complete:
            warnings.append(
                f"Incomplete source: omitted sweeps {list(source.skipped_sweep_indices)}"
            )
        setups, paths, selections, shapes, crops, descriptions = [], [], [], [], [], []
        files: dict[str, bytes] = {".zgroup": _GROUP, "sources/.zgroup": _GROUP}
        for saved in source.sweeps:
            sweep = (
                saved.sweep
                if derived_optics is None
                else derived_optics.apply(saved.sweep, source.manifest.plan.calibration)
            )
            transform = SweepTransform(sweep, profile.calibration_for(saved.sweep))
            if transform.affine_xyz_from_zyx is None:
                raise ValueError(
                    "Nonaffine grouped row timing requires resampled reconstruction, not a metadata-only project"
                )
            start = transform.valid_start_zyx
            shape = tuple(b - a for a, b in zip(start, transform.valid_stop_zyx))
            affine = np.asarray(transform.affine_xyz_from_zyx).copy()
            affine[:3, 3] += affine[:3, :3] @ np.asarray(start)
            index = saved.attempt.sweep_index
            setup = BdvSetup(
                index,
                f"{sweep.view.view_id}/{sweep.channel} height {sweep.height_index} row {sweep.row_index}",
                shape,
                tuple(tuple(float(x) for x in row) for row in affine),
                sweep.view.view_id,
                sweep.channel,
                sweep.height_index,
                sweep.row_index,
                saved.attempt.stream.sweep_id,
                saved.attempt.stream.attempt_id,
            )
            group_name = f"sources/setup{index}"
            group = output / group_name
            source_path = saved.path / "pixels"
            relative = os.path.relpath(source_path, group).replace(os.sep, "/")
            metadata = {
                "multiscales": [
                    {
                        "version": "0.4",
                        "name": f"Navigate strip {index}",
                        "axes": [
                            {"name": n, "type": t}
                            for n, t in (
                                ("position", "position"),
                                ("t", "time"),
                                ("c", "channel"),
                                ("z", "space"),
                                ("y", "space"),
                                ("x", "space"),
                            )
                        ],
                        "datasets": [
                            {
                                "path": relative,
                                "coordinateTransformations": [
                                    {"type": "scale", "scale": [1] * 6},
                                    {"type": "translation", "translation": [0] * 6},
                                ],
                            }
                        ],
                    }
                ]
            }
            files[f"{group_name}/.zgroup"] = _GROUP
            files[f"{group_name}/.zattrs"] = _json(metadata)
            setups.append(setup)
            paths.append(group.relative_to(source.root).as_posix())
            selections.append([saved.channel, 0, saved.position])
            shapes.append(saved.shape_zyx)
            crops.append(start)
            descriptions.append(
                {
                    **setup.to_dict(),
                    "sweep_index": index,
                    "raw_array": source_path.relative_to(source.root).as_posix(),
                    "raw_shape_zyx": list(saved.shape_zyx),
                    "retained_start_zyx": list(start),
                    "retained_stop_zyx": list(transform.valid_stop_zyx),
                    "higher_dimension_indices_ctp": selections[-1],
                    "transform_provenance": transform.to_dict(),
                }
            )
        source_root = os.path.relpath(source.root, output).replace(os.sep, "/")
        xml = _project_xml(setups, paths, selections, shapes, crops, source_root)
        document = {
            "schema": _SCHEMA,
            "schema_version": 1,
            "source_root": source_root,
            "source_manifest_identity": source.manifest.identity_hash,
            "source_complete": source.source_complete,
            "skipped_sweep_indices": list(source.skipped_sweep_indices),
            "excluded_sweep_indices": sorted(
                available - set(sweep_indices or available)
            ),
            "selected_sweep_indices": [s.attempt.sweep_index for s in source.sweeps],
            "image_data_copied": False,
            "image_data_resampled": False,
            "pixel_integrity": "not_hashed",
            "loader": "split.viewerimgloader over bdv.multimg.zarr",
            "loader_xml_version": "3.0",
            "array_axes": [
                "position",
                "timepoint",
                "channel",
                "frame",
                "row",
                "column",
            ],
            "world_unit": "um",
            "coordinate_convention": "BDV integer indices are voxel centers; affine includes crop and physical scale once",
            "warnings": list(dict.fromkeys(warnings)),
            "setups": descriptions,
            "derived_optics": (
                None if derived_optics is None else derived_optics.to_dict()
            ),
            "dataset_xml_sha256": hashlib.sha256(xml).hexdigest(),
        }
        files.update(
            {
                "project.json": _json(document),
                "reconstruction-profile.json": _json(profile.to_dict()),
                "calibration.json": _json(source.manifest.plan.calibration.to_dict()),
                "optical-geometry.json": _json(optics),
                "README.txt": (
                    "Navigate BigStitcher project over original Zarr pixels\n\nOpen dataset.xml in Fiji BigStitcher. Keep this project inside the acquisition when moving or sharing it. No pixels were copied, downsampled or rewritten. Original six-dimensional Zarr arrays remain the only pixel source. Compatibility multiscales metadata describes a loader bridge, not a newly exported standards-compliant OME-Zarr image.\n\nEach completed attempt is selected explicitly. A split loader crops padding and unusable camera borders. Stage placement and shear are in the XML affine; the metadata bridge scale is identity, avoiding double calibration. Single-resolution full-frame chunks may browse slowly.\n\nFiji multiview-reconstruction 9.0.11 has a save/reload bug: it writes loader version 3.1 but reads hyperslice indices only for version 3.0. This project writes compatible 3.0. After saving a changed XML in that Fiji version, create a compatible copy with:\n  python -m navigate.model.slab_bdv_project --normalize-xml /path/to/registered.xml\nThe helper never overwrites your XML. Newer corrected loaders accept this project directly.\n\n"
                    + "\n".join(document["warnings"])
                    + "\n"
                ).encode(),
            }
        )
        # Validate existing root metadata before creating any project output.
        marker = source.root / ".zgroup"
        if marker.is_symlink() or (
            marker.exists() and json.loads(marker.read_text()) != {"zarr_format": 2}
        ):
            raise ValueError("Acquisition root has incompatible Zarr group metadata")
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=".bigstitcher-", dir=output.parent))
        created_marker_identity: tuple[int, int] | None = None
        published = False
        try:
            for name, content in files.items():
                path = temporary / name
                path.parent.mkdir(parents=True, exist_ok=True)
                _atomic_bytes(path, content)
            _atomic_bytes(temporary / "dataset.xml", xml)
            if not marker.exists():
                with marker.open("xb") as stream:
                    stat = os.fstat(stream.fileno())
                    created_marker_identity = (stat.st_dev, stat.st_ino)
                    stream.write(_GROUP)
                    stream.flush()
                    os.fsync(stream.fileno())
            source._lease.check()
            temporary.rename(output)
            published = True
            if os.name != "nt":
                for directory in (source.root, output.parent):
                    descriptor = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            if published:
                shutil.rmtree(output, ignore_errors=True)
            # A failed rollback must not leave an otherwise readable published
            # project without its container marker. Never remove pre-existing
            # metadata, or a marker replaced after our exclusive creation.
            if created_marker_identity is not None and not output.exists():
                try:
                    stat = marker.lstat()
                    if (stat.st_dev, stat.st_ino) == created_marker_identity:
                        marker.unlink()
                except FileNotFoundError:
                    pass
            raise
        return output


def _local_reference_path(
    text: str, reference_type: str | None, *, windows: bool
) -> str:
    """Decode a filesystem XML reference without accessing its target.

    Parameters
    ----------
    text : str
        Native path or file URI saved in an XML path element.
    reference_type : str or None
        XML path type, normally ``relative`` or ``absolute``. A file URI
        already identifies an absolute target independently of this attribute.
    windows : bool
        Select Windows drive/UNC conventions or POSIX path conventions.

    Returns
    -------
    str
        Native absolute path, or a decoded relative path. Drive-relative and
        rooted drive-less Windows paths are rejected because their target
        depends on process state. UNC file URIs are supported only on Windows.
    """
    if not text or "\x00" in text:
        raise ValueError("Invalid local XML path reference")
    path_type = PureWindowsPath if windows else PurePosixPath
    native = path_type(text)
    # Check native paths before URL parsing: C:\\data is not a URI with scheme c.
    # Native names may contain literal percent signs, '#' or '?'; only file
    # URIs and encoded relative XML references are URL-decoded below.
    if reference_type == "absolute" and native.is_absolute():
        return text

    parsed = urlsplit(text)
    if parsed.scheme:
        if parsed.scheme != "file" or parsed.query or parsed.fragment:
            raise ValueError("Only filesystem references can be normalized")
        host = parsed.netloc
        if host.lower() == "localhost":
            host = ""
        if host and (
            not windows or any(char in host for char in ("@", ":", "\\", "%"))
        ):
            raise ValueError("Unsupported file URI authority")
        if not parsed.path.startswith("/"):
            raise ValueError("File URI must identify an absolute filesystem path")
        if windows:
            # nturl2path accepts legacy drive-relative inputs such as C:folder
            # by adding a slash. Reject them before conversion rather than
            # silently changing which file the XML identifies.
            uri_path = ("//" + host if host else "") + unquote(parsed.path)
            if not host and not uri_path.startswith("//"):
                uri_path = uri_path[1:]
            if not PureWindowsPath(uri_path).is_absolute():
                raise ValueError("File URI must identify an absolute filesystem path")
        decoded = (
            nturl2path.url2pathname(("//" + host if host else "") + parsed.path)
            if windows
            else unquote(parsed.path)
        )
        if not path_type(decoded).is_absolute() or "\x00" in decoded:
            raise ValueError("File URI must identify an absolute filesystem path")
        return decoded

    decoded = unquote(text)
    relative = path_type(decoded)
    if (
        reference_type == "relative"
        and not relative.drive
        and not relative.root
        and not (windows and any(":" in part for part in relative.parts))
        and "\x00" not in decoded
    ):
        return decoded
    raise ValueError("Invalid local XML path reference")


def _normalized_xml_reference(
    target: PurePath, anchor: PurePath, *, windows: bool
) -> tuple[str, str]:
    """Retain a target using a relative path or an absolute cross-drive URI.

    Parameters
    ----------
    target : pathlib.PurePath
        Resolved absolute filesystem target.
    anchor : pathlib.PurePath
        Resolved absolute directory against which XML resolves relative paths.
    windows : bool
        Select Windows or POSIX path rules without accessing either filesystem.

    Returns
    -------
    tuple of str
        XML ``type`` attribute and encoded text. Separate Windows drives or
        UNC shares cannot have a relative path, so their file URI is retained.
    """
    path_module = ntpath if windows else posixpath
    try:
        relative = path_module.relpath(str(target), str(anchor))
    except ValueError:
        if not windows:
            raise
        return "absolute", target.as_uri()
    if windows:
        relative = relative.replace("\\", "/")
    return "relative", quote(relative, safe="/")


def normalize_saved_xml(path: str | Path, output: str | Path | None = None) -> Path:
    """Write a separate XML fixing Fiji 9.0.11's Zarr hyperslice-version mismatch.

    The output stays beside the input. Filesystem paths are made relative
    where possible; different Windows drives or UNC shares retain absolute
    file URIs. Affines, crops and other references relative to BasePath remain
    unchanged. Unknown versions, missing selections and malformed XML are
    rejected rather than guessed.
    """
    source = Path(path).expanduser().resolve()
    destination = (
        source.with_name(source.stem + "-compatible.xml")
        if output is None
        else Path(output).expanduser().absolute()
    )
    if (
        destination.parent.resolve() != source.parent
        or destination.exists()
        or destination.is_symlink()
    ):
        raise ValueError("Choose a new XML filename beside the source XML")
    with source.open("rb") as stream:
        data = stream.read(_MAX_XML_BYTES + 1)
    if (
        len(data) > _MAX_XML_BYTES
        or b"<!DOCTYPE" in data.upper()
        or b"<!ENTITY" in data.upper()
    ):
        raise ValueError("Unsupported or oversized project XML")
    root = ET.fromstring(data)
    if root.tag != "SpimData":
        raise ValueError("Expected a SpimData project")
    base = root.find("BasePath")
    if base is None:
        raise ValueError("Project has no BasePath")

    def resolve_reference(node: ET.Element, anchor: Path) -> Path:
        reference = Path(
            _local_reference_path(
                node.text or "", node.get("type"), windows=os.name == "nt"
            )
        )
        return (reference if reference.is_absolute() else anchor / reference).resolve()

    original_base = resolve_reference(base, source.parent)
    count = 0
    for loader in root.iter("ImageLoader"):
        if loader.get("format") != _LOADER:
            continue
        if (
            loader.get("version") not in ("3.0", "3.1")
            or loader.get("zarr.version") != "ZarrV2"
        ):
            raise ValueError(
                "Only known Zarr-v2 hyperslice XML versions can be normalized"
            )
        groups = loader.findall("zgroups/zgroup")
        if not groups:
            raise ValueError("Zarr loader has no setup mappings")
        for group in groups:
            selection = group.get("indicies", "").strip()
            if not selection or (
                selection != "[]"
                and any(not item.isdecimal() for item in selection.split())
            ):
                raise ValueError(
                    "Cannot recover missing or malformed hyperslice selections"
                )
        reference = loader.find("zarr")
        if reference is None:
            raise ValueError("Zarr loader has no container path")
        target = resolve_reference(reference, original_base)
        reference_type, reference.text = _normalized_xml_reference(
            target, original_base, windows=os.name == "nt"
        )
        reference.set("type", reference_type)
        loader.set("version", "3.0")
        count += 1
    if not count:
        raise ValueError("No supported Zarr image loader found")
    reference_type, base.text = _normalized_xml_reference(
        original_base, destination.parent, windows=os.name == "nt"
    )
    base.set("type", reference_type)
    _atomic_bytes(destination, _xml(root))
    return destination


def main(argv: Sequence[str] | None = None) -> None:
    """Create a metadata-only project or normalize a saved Fiji project XML."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?")
    parser.add_argument("--output")
    parser.add_argument("--profile")
    parser.add_argument("--derive-optics")
    parser.add_argument("--sweeps", nargs="+", type=int)
    parser.add_argument("--skip-incomplete", action="store_true")
    parser.add_argument("--normalize-xml")
    args = parser.parse_args(argv)
    if args.normalize_xml:
        if (
            args.source
            or args.profile
            or args.derive_optics
            or args.sweeps
            or args.skip_incomplete
        ):
            parser.error(
                "XML normalization cannot be combined with acquisition options"
            )
        print(normalize_saved_xml(args.normalize_xml, args.output))
        return
    if not args.source:
        parser.error("Supply an acquisition directory")
    profile = (
        None
        if not args.profile
        else ReconstructionProfile.from_dict(json.loads(Path(args.profile).read_text()))
    )
    derived = None
    if args.derive_optics:
        from navigate.model.slab_manifest import load_slab_manifest
        from navigate.tools.slab_optical_geometry import OpticalGeometryDocument

        derived = DerivedOpticalGeometry(
            load_slab_manifest(args.source).identity_hash,
            OpticalGeometryDocument.from_dict(
                json.loads(Path(args.derive_optics).read_text())
            ),
        )
    print(
        export_bigstitcher_project(
            args.source,
            profile,
            output_directory=args.output,
            incomplete_policy="skip" if args.skip_incomplete else "error",
            sweep_indices=args.sweeps,
            derived_optics=derived,
        )
    )


if __name__ == "__main__":
    main()
