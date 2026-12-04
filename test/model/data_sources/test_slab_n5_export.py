"""Independently decode N5 bytes and check BDV publication and placement."""

import gzip
import json
import struct
import xml.etree.ElementTree as ET
from dataclasses import replace

import numpy as np
import pytest

from navigate.model.data_sources import slab_bdv_export
from navigate.model.data_sources.slab_bdv_export import export_slab_bdv
from test.model.data_sources.test_slab_bdv_export import volume


@pytest.mark.parametrize("dtype", ["uint8", "uint16", "float32"])
def test_n5_binary_blocks_axis_order_dtype_and_xml(tmp_path, dtype):
    source, pixels, valid, _ = volume(shape=(5, 7, 9), dtype=dtype)
    result = export_slab_bdv(
        [source],
        tmp_path / "export",
        source_manifest_identity="source",
        storage_format="n5",
        chunk_shape_zyx=(2, 3, 4),
    )
    assert result.complete, result.error
    root = tmp_path / "export"
    container = root / "data.n5"
    group = json.loads((container / "setup0/attributes.json").read_text())
    assert group["dataType"] == dtype
    assert group["downsamplingFactors"] == [[1, 1, 1]]
    for path, expected in (
        ("setup0/timepoint0/s0", pixels),
        ("navigate/validity/s00", valid.astype("uint8")),
    ):
        folder = container / path
        meta = json.loads((folder / "attributes.json").read_text())
        assert meta["dimensions"] == [9, 7, 5]
        assert meta["blockSize"] == [4, 3, 2]
        assert meta["compression"]["type"] == "gzip"
        decoded = np.zeros(expected.shape, dtype=expected.dtype)
        for block in folder.glob("*/*/*"):
            x, y, z = map(int, block.relative_to(folder).parts)
            raw = block.read_bytes()
            mode, rank = struct.unpack(">HH", raw[:4])
            assert (mode, rank) == (0, 3)
            xyz = struct.unpack(">III", raw[4:16])
            data = np.frombuffer(
                gzip.decompress(raw[16:]), dtype=expected.dtype.newbyteorder(">")
            )
            data = data.reshape(xyz[::-1])
            starts = (z * 2, y * 3, x * 4)
            stops = tuple(
                min(a + n, end) for a, n, end in zip(starts, data.shape, expected.shape)
            )
            decoded[tuple(slice(a, b) for a, b in zip(starts, stops))] = data[
                tuple(slice(0, b - a) for a, b in zip(starts, stops))
            ]
        np.testing.assert_equal(decoded, expected)
    xml = ET.parse(root / "dataset.xml").getroot()
    loader = xml.find("SequenceDescription/ImageLoader")
    assert loader.attrib["format"] == "bdv.n5"
    assert loader.findtext("n5") == "data.n5"
    assert loader.find("n5").attrib["type"] == "relative"
    matrix = np.fromstring(
        xml.findtext("ViewRegistrations/ViewRegistration/ViewTransform/affine"), sep=" "
    ).reshape(3, 4)
    np.testing.assert_allclose(
        matrix @ [8, 6, 4, 1],
        np.asarray(source.setup.affine_xyz_from_zyx)[:3] @ [4, 6, 8, 1],
    )
    manifest = json.loads((root / "export_manifest.json").read_text())
    assert manifest["n5_file"] == "data.n5"
    assert manifest["compression"] == {"type": "gzip", "level": 1}
    assert manifest["setups"][0]["n5_cells"] == "setup0/timepoint0/s0"
    assert not (root / "data.n5.partial").exists()


@pytest.mark.parametrize("failure", ["cancel", "read", "sync"])
def test_n5_failure_never_publishes_xml(tmp_path, monkeypatch, failure):
    source, _, _, calls = volume()
    reader = source.read_block

    def read(region):
        if failure == "read" and calls:
            raise OSError("source lost")
        return reader(region)

    if failure == "sync":

        def bad_sync(path):
            raise OSError("sync failed")

        monkeypatch.setattr(slab_bdv_export, "_sync_storage", bad_sync)
    result = export_slab_bdv(
        [replace(source, read_block=read)],
        tmp_path / "failed",
        source_manifest_identity="source",
        storage_format="n5",
        chunk_shape_zyx=(1, 2, 3),
        cancelled=lambda: failure == "cancel" and len(calls) >= 2,
    )
    assert result.status == ("cancelled" if failure == "cancel" else "failed")
    assert result.xml_path is None
    assert not (tmp_path / "failed/dataset.xml").exists()
    assert (tmp_path / "failed/data.n5.partial").exists()
    state = json.loads((tmp_path / "failed/export_manifest.json").read_text())
    assert state["state"] == result.status
