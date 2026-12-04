"""Independent XML axis, affine, calibration and source-identity checks."""

import json
import xml.etree.ElementTree as ET
from dataclasses import FrozenInstanceError, replace
from typing import Any, cast

import numpy as np
import pytest

from navigate.model.metadata_sources.slab_bdv_metadata import BdvSetup, slab_bdv_xml


def setup(**changes: Any) -> BdvSetup:
    values: dict[str, Any] = {
        "setup_id": 0,
        "name": "height 2, row 3, green <left>",
        "shape_zyx": (3, 4, 5),
        "affine_xyz_from_zyx": (
            (0.7, 1.2, 2.1, 10),
            (-0.4, 2.3, 0.5, -11),
            (3, 0.2, 0.9, 12),
            (0, 0, 0, 1),
        ),
        "view_id": "left & view",
        "channel_id": "green <channel>",
        "height_index": 2,
        "row_index": 3,
        "sweep_id": "sweep-5",
        "attempt_id": 1,
        "provenance_json": json.dumps(
            {
                "motion_quality": "planned_constant_velocity",
                "native_start_zyx": [1, 2, 3],
            }
        ),
    }
    return BdvSetup(**{**values, **changes})


def test_xml_maps_raw_xyz_voxel_centers_to_specimen_without_double_scaling():
    source = setup()
    root = ET.fromstring(slab_bdv_xml([source]))
    view = root.find("SequenceDescription/ViewSetups/ViewSetup")
    assert view is not None
    assert view.findtext("size") == "5 4 3"
    assert view.findtext("name") == source.name
    assert view.findtext("voxelSize/unit") == "um"
    affine_text = root.findtext(
        "ViewRegistrations/ViewRegistration/ViewTransform/affine"
    )
    assert affine_text is not None
    affine = np.fromstring(affine_text, sep=" ").reshape(3, 4)
    for z, row, column in [(0, 0, 0), (2, 3, 4), (1.5, 2.1, 0.3)]:
        actual = affine @ [column, row, z, 1]
        expected = np.asarray(source.affine_xyz_from_zyx)[:3] @ [z, row, column, 1]
        np.testing.assert_allclose(actual, expected)
    voxel_text = view.findtext("voxelSize/size")
    assert voxel_text is not None
    voxel = np.fromstring(voxel_text, sep=" ")
    np.testing.assert_allclose(voxel, np.linalg.norm(affine[:, :3], axis=0))
    assert len(root.findall("ViewRegistrations/ViewRegistration/ViewTransform")) == 1
    assert root.findtext("BasePath") == "."
    image_loader = root.find("SequenceDescription/ImageLoader")
    assert image_loader is not None
    assert image_loader.attrib == {"format": "bdv.hdf5"}


def test_neuroglancer_direct_n5_transform_preserves_bdv_voxel_centers():
    source = setup()
    bdv = np.asarray(source.affine_xyz_from_xyz)
    ng = np.asarray(source.neuroglancer_affine_xyz_from_xyz)
    for point in ([0, 0, 0], [4, 3, 2], [1.5, 2.1, 0.3]):
        np.testing.assert_allclose(
            ng @ [*(np.asarray(point) + 0.5), 1], bdv @ [*point, 1]
        )
    assert source.to_dict()["neuroglancer_affine_xyz_from_xyz"] == ng.tolist()
    transform = source.to_dict()["neuroglancer_source_transform"]
    assert transform["matrix"] == ng[:3].tolist()
    assert (
        transform["inputDimensions"]
        == transform["outputDimensions"]
        == {axis: [1e-6, "m"] for axis in "xyz"}
    )


def test_setups_preserve_multiheight_view_channel_attributes_and_sparse_ids():
    sources = [
        setup(setup_id=9),
        setup(setup_id=2, channel_id="red", sweep_id="sweep-6"),
        setup(
            setup_id=14,
            view_id="right",
            height_index=3,
            row_index=4,
            sweep_id="sweep-7",
        ),
    ]
    root = ET.fromstring(slab_bdv_xml(sources))
    setups = root.findall("SequenceDescription/ViewSetups/ViewSetup")
    assert [node.findtext("id") for node in setups] == ["2", "9", "14"]
    attributes = root.find("SequenceDescription/ViewSetups")
    assert attributes is not None
    channel_names = [
        node.findtext("name")
        for node in attributes.findall("Attributes[@name='channel']/Channel")
    ]
    view_names = [
        node.findtext("name")
        for node in attributes.findall("Attributes[@name='angle']/Angle")
    ]
    tile_names = [
        node.findtext("name")
        for node in attributes.findall("Attributes[@name='tile']/Tile")
    ]
    assert channel_names == ["red", "green <channel>"]
    assert view_names == ["left & view", "right"]
    assert tile_names == ["height 2, row 3", "height 3, row 4"]
    assert len(root.findall("ViewRegistrations/ViewRegistration")) == 3
    assert root.findtext("SequenceDescription/Timepoints/first") == "0"
    assert root.findtext("SequenceDescription/Timepoints/last") == "0"


def test_immutable_calibration_detaches_input_and_exposed_provenance():
    matrix = np.eye(4)
    value = setup(affine_xyz_from_zyx=matrix)
    matrix[0, 0] = 100
    assert value.affine_xyz_from_zyx[0][0] == 1
    with pytest.raises(FrozenInstanceError):
        cast(Any, value).setup_id = 1
    exposed = value.to_dict()
    exposed["provenance"]["native_start_zyx"][0] = 900
    assert value.to_dict()["provenance"]["native_start_zyx"] == [1, 2, 3]


@pytest.mark.parametrize("scale", [1e-200, 1e200])
def test_voxel_lengths_do_not_square_into_numeric_underflow_or_overflow(scale):
    matrix = np.diag([scale, scale, scale, 1])
    value = setup(affine_xyz_from_zyx=matrix)
    assert value.voxel_size_xyz_um == (scale, scale, scale)


@pytest.mark.parametrize(
    "field,value",
    [
        ("setup_id", True),
        ("setup_id", -1),
        ("setup_id", 2**31),
        ("attempt_id", 1.5),
        ("height_index", -1),
        ("row_index", False),
        ("name", ""),
        ("name", "bad\x00text"),
        ("name", "bad\ufffftext"),
        ("view_id", 2),
        ("shape_zyx", (1, 2)),
        ("shape_zyx", (0, 2, 3)),
        ("shape_zyx", (True, 2, 3)),
        ("shape_zyx", (1, 2, 2**63)),
        ("affine_xyz_from_zyx", None),
        ("affine_xyz_from_zyx", np.eye(4).astype(complex) + 1j),
        ("affine_xyz_from_zyx", np.eye(4).astype(str)),
        ("affine_xyz_from_zyx", np.eye(4).astype(bool)),
        ("affine_xyz_from_zyx", np.zeros((4, 4))),
        ("affine_xyz_from_zyx", np.eye(3)),
        (
            "affine_xyz_from_zyx",
            [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1e-12, 0], [0, 0, 0, 1]],
        ),
        (
            "affine_xyz_from_zyx",
            [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [1, 0, 0, 1]],
        ),
        ("provenance_json", "[]"),
        ("provenance_json", '{"x": NaN}'),
    ],
)
def test_rejects_ambiguous_or_unrepresentable_setup_metadata(field, value):
    with pytest.raises((ValueError, TypeError)):
        setup(**{field: value})


@pytest.mark.parametrize(
    "filename", ["../data.h5", "sub/data.h5", "sub\\data.h5", "C:data.h5", "..", ""]
)
def test_hdf5_reference_cannot_escape_export_directory(filename):
    with pytest.raises(ValueError):
        slab_bdv_xml([setup()], filename)


def test_empty_and_duplicate_setups_are_rejected():
    with pytest.raises(ValueError):
        slab_bdv_xml([])
    with pytest.raises(ValueError, match="unique"):
        slab_bdv_xml([setup(), replace(setup(), name="another")])
