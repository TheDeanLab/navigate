# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Calibrated BigDataViewer metadata without the legacy stage-axis permutation.

Source arrays have indices (plane, saved row, saved column), abbreviated ZYX.
The supplied affine maps those indices directly to specimen XYZ micrometers.
BDV instead addresses a volume as (column, row, plane); only the affine input
columns and the declared image dimensions are permuted here. The full affine
already includes voxel scale: ``voxelSize`` does not add another transform.

The XML follows SPIM Data's ViewSetup/ViewRegistration schema. HDF5 coordinates
follow the BDV core ``bdv.img.hdf5.Util`` reversal between ImgLib2 and HDF5.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from numbers import Integral
from typing import Any

import numpy as np

Matrix4 = tuple[tuple[float, float, float, float], ...]


def _index(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError(f"{name} must be an integer")
    value = int(value)
    if not 0 <= value <= 2**31 - 1:
        raise ValueError(f"{name} is outside the BDV integer identifier range")
    return int(value)


def _text(value: Any, name: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    if not value.strip() or any(
        not (
            ord(char) in (9, 10, 13)
            or 32 <= ord(char) <= 0xD7FF
            or 0xE000 <= ord(char) <= 0xFFFD
            or 0x10000 <= ord(char) <= 0x10FFFF
        )
        for char in value
    ):
        raise ValueError(f"{name} must be nonempty XML-compatible text")


@dataclass(frozen=True)
class BdvSetup:
    """One exported sweep with its already-cropped calibration and identity.

    Parameters
    ----------
    setup_id : int
        Unique nonnegative BDV setup identifier.
    name : str
        Human-readable source name.
    shape_zyx : tuple of int
        Exported plane, row, column counts, after any caller-selected crop.
    affine_xyz_from_zyx : array-like, shape (4, 4)
        Complete mapping from exported voxel centers to specimen micrometers.
        Crop offsets must already be composed. Non-affine row timing must be
        resampled before constructing this descriptor.
    view_id, channel_id : str
        Original acquisition view and channel labels.
    height_index, row_index : int
        Structured original slab placement identifiers.
    sweep_id : str
        Original sweep identifier.
    attempt_id : int
        Selected original attempt; retries remain independently identified.
    segment_index : int, optional
        Separate tile for each independently armed part of a long strip.
    provenance_json : str, optional
        Finite JSON object describing timing, source crop, stream identity and
        assumptions. It is canonicalized and detached from mutable callers.
    """

    setup_id: int
    name: str
    shape_zyx: tuple[int, int, int]
    affine_xyz_from_zyx: Matrix4
    view_id: str
    channel_id: str
    height_index: int
    row_index: int
    sweep_id: str
    attempt_id: int
    provenance_json: str = "{}"
    segment_index: int = 0

    def __post_init__(self) -> None:
        for name in (
            "setup_id",
            "height_index",
            "row_index",
            "attempt_id",
            "segment_index",
        ):
            object.__setattr__(self, name, _index(getattr(self, name), name))
        for name in ("name", "view_id", "channel_id", "sweep_id"):
            _text(getattr(self, name), name)
        shape = tuple(self.shape_zyx)
        if len(shape) != 3 or any(
            isinstance(value, bool)
            or not isinstance(value, Integral)
            or not 1 <= value <= 2**63 - 1
            for value in shape
        ):
            raise ValueError("shape_zyx must contain three positive integer sizes")
        object.__setattr__(self, "shape_zyx", tuple(int(value) for value in shape))
        supplied = np.asarray(self.affine_xyz_from_zyx)
        if supplied.dtype.kind not in "iuf":
            raise ValueError("BDV affine values must be real numbers")
        matrix = np.asarray(supplied, dtype=float)
        if matrix.shape != (4, 4) or not np.isfinite(matrix).all():
            raise ValueError("BDV requires a finite 4 by 4 affine matrix")
        if not np.array_equal(matrix[3], [0, 0, 0, 1]):
            raise ValueError("BDV transform must be affine, not projective")
        condition = np.linalg.cond(matrix[:3, :3])
        if not np.isfinite(condition) or condition > 1e10:
            raise ValueError("BDV calibration is singular or poorly conditioned")
        with np.errstate(over="ignore"):
            lengths = np.hypot.reduce(matrix[:3, :3], axis=0)
        if not np.isfinite(lengths).all() or np.any(lengths <= 0):
            raise ValueError("BDV voxel sizes must be finite and positive")
        object.__setattr__(
            self,
            "affine_xyz_from_zyx",
            tuple(tuple(float(value) for value in row) for row in matrix),
        )
        provenance = json.loads(self.provenance_json)
        if not isinstance(provenance, dict):
            raise TypeError("BDV provenance must be a JSON object")
        object.__setattr__(
            self,
            "provenance_json",
            json.dumps(
                provenance, allow_nan=False, sort_keys=True, separators=(",", ":")
            ),
        )

    @property
    def affine_xyz_from_xyz(self) -> Matrix4:
        """Return the full affine in BDV's column, row, plane coordinate order."""
        matrix = np.asarray(self.affine_xyz_from_zyx)
        return tuple(
            (float(row[2]), float(row[1]), float(row[0]), float(row[3]))
            for row in matrix
        )

    @property
    def voxel_size_xyz_um(self) -> tuple[float, float, float]:
        """Return physical lengths of the transformed column, row and plane steps."""
        lengths = np.hypot.reduce(np.asarray(self.affine_xyz_from_xyz)[:3, :3], axis=0)
        return float(lengths[0]), float(lengths[1]), float(lengths[2])

    @property
    def neuroglancer_affine_xyz_from_xyz(self) -> Matrix4:
        """Map direct N5 voxel-corner coordinates to specimen micrometers.

        BDV uses integer voxel centers; Neuroglancer's direct N5 loader uses
        centers at index + 0.5. This translation is for direct N5 sources only.
        The OME-Zarr loader already performs its own center conversion.
        """
        matrix = np.asarray(self.affine_xyz_from_xyz).copy()
        matrix[:3, 3] -= matrix[:3, :3] @ np.full(3, 0.5)
        return tuple(tuple(float(value) for value in row) for row in matrix)

    def to_dict(self) -> dict[str, Any]:
        """Return detached identity and calibration metadata for export provenance."""
        return {
            "setup_id": self.setup_id,
            "name": self.name,
            "shape_zyx": list(self.shape_zyx),
            "affine_xyz_from_zyx": [list(row) for row in self.affine_xyz_from_zyx],
            "affine_xyz_from_xyz": [list(row) for row in self.affine_xyz_from_xyz],
            "neuroglancer_affine_xyz_from_xyz": [
                list(row) for row in self.neuroglancer_affine_xyz_from_xyz
            ],
            "neuroglancer_source_transform": {
                # Direct N5 defaults to nm in Neuroglancer. Override both spaces
                # so the numeric affine remains in specimen micrometers.
                "inputDimensions": {axis: [1e-6, "m"] for axis in "xyz"},
                "outputDimensions": {axis: [1e-6, "m"] for axis in "xyz"},
                "matrix": [
                    list(row) for row in self.neuroglancer_affine_xyz_from_xyz[:3]
                ],
            },
            "voxel_size_xyz_um": list(self.voxel_size_xyz_um),
            "view_id": self.view_id,
            "channel_id": self.channel_id,
            "height_index": self.height_index,
            "row_index": self.row_index,
            **({"segment_index": self.segment_index} if self.segment_index else {}),
            "sweep_id": self.sweep_id,
            "attempt_id": self.attempt_id,
            "provenance": json.loads(self.provenance_json),
        }


def _element(parent: ET.Element, name: str, text: str, **attributes: str) -> ET.Element:
    child = ET.SubElement(parent, name, attributes)
    child.text = text
    return child


def _numbers(values: Sequence[float | int]) -> str:
    return " ".join(format(value, ".17g") for value in values)


def slab_bdv_xml(
    setups: Sequence[BdvSetup],
    hdf5_name: str = "data.h5",
    *,
    storage_format: str = "hdf5",
) -> bytes:
    """Serialize a single-timepoint calibrated XML/HDF5 or XML/N5 dataset.

    Parameters
    ----------
    setups : sequence of BdvSetup
        Every declared setup must have a corresponding complete exported volume.
    hdf5_name : str, optional
        Local data filename (or N5 directory) alongside the XML.
        Directory traversal is rejected.
    storage_format : {'hdf5', 'n5'}
        BDV loader and data-reference element to publish.

    Returns
    -------
    bytes
        UTF-8 XML with one already-composed affine per setup.
    """
    if storage_format not in ("hdf5", "n5"):
        raise ValueError("Unknown BDV storage format")
    setups = tuple(setups)
    if not setups or any(not isinstance(setup, BdvSetup) for setup in setups):
        raise ValueError("BDV export requires at least one calibrated setup")
    if len({setup.setup_id for setup in setups}) != len(setups):
        raise ValueError("BDV setup identifiers must be unique")
    _text(hdf5_name, "HDF5 filename")
    if hdf5_name in (".", "..") or any(char in hdf5_name for char in "/\\:"):
        raise ValueError("HDF5 reference must be a local filename")
    setups = tuple(sorted(setups, key=lambda setup: setup.setup_id))
    channels = tuple(dict.fromkeys(setup.channel_id for setup in setups))
    views = tuple(dict.fromkeys(setup.view_id for setup in setups))
    tiles = tuple(
        dict.fromkeys(
            (setup.height_index, setup.row_index, setup.segment_index)
            for setup in setups
        )
    )
    root = ET.Element("SpimData", {"version": "0.2"})
    _element(root, "BasePath", ".", type="relative")
    sequence = ET.SubElement(root, "SequenceDescription")
    loader = ET.SubElement(sequence, "ImageLoader", {"format": f"bdv.{storage_format}"})
    _element(loader, storage_format, hdf5_name, type="relative")
    sources = ET.SubElement(sequence, "ViewSetups")
    for setup in setups:
        node = ET.SubElement(sources, "ViewSetup")
        _element(node, "id", str(setup.setup_id))
        _element(node, "name", setup.name)
        _element(node, "size", " ".join(str(value) for value in setup.shape_zyx[::-1]))
        voxel = ET.SubElement(node, "voxelSize")
        _element(voxel, "unit", "um")
        _element(voxel, "size", _numbers(setup.voxel_size_xyz_um))
        attributes = ET.SubElement(node, "attributes")
        _element(attributes, "channel", str(channels.index(setup.channel_id)))
        _element(attributes, "angle", str(views.index(setup.view_id)))
        _element(
            attributes,
            "tile",
            str(
                tiles.index((setup.height_index, setup.row_index, setup.segment_index))
            ),
        )
    for name, kind, labels in (
        ("channel", "Channel", channels),
        ("angle", "Angle", views),
        (
            "tile",
            "Tile",
            tuple(
                f"height {height}, row {row}"
                + (f", segment {segment}" if segment else "")
                for height, row, segment in tiles
            ),
        ),
    ):
        attributes = ET.SubElement(sources, "Attributes", {"name": name})
        for index, label in enumerate(labels):
            entity = ET.SubElement(attributes, kind)
            _element(entity, "id", str(index))
            _element(entity, "name", label)
    timepoints = ET.SubElement(sequence, "Timepoints", {"type": "range"})
    _element(timepoints, "first", "0")
    _element(timepoints, "last", "0")
    registrations = ET.SubElement(root, "ViewRegistrations")
    for setup in setups:
        registration = ET.SubElement(
            registrations,
            "ViewRegistration",
            {"timepoint": "0", "setup": str(setup.setup_id)},
        )
        transform = ET.SubElement(registration, "ViewTransform", {"type": "affine"})
        _element(transform, "Name", "calibrated slab voxel centers to specimen um")
        _element(
            transform,
            "affine",
            _numbers(
                tuple(value for row in setup.affine_xyz_from_xyz[:3] for value in row)
            ),
        )
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
