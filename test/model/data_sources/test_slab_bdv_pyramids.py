"""Mipmap values, masks and centers remain consistent across BDV backends."""

import json
from itertools import product

import h5py
import numpy as np
import pytest
import zarr

from navigate.model.data_sources.slab_bdv_export import (
    downsample_bdv_volume,
    export_slab_bdv,
)
from test.model.data_sources.test_slab_bdv_export import volume


def reference_mean(pixels, valid, factors_zyx):
    shape = tuple((s + f - 1) // f for s, f in zip(pixels.shape, factors_zyx))
    expected = np.zeros(shape, dtype=pixels.dtype)
    expected_valid = np.zeros(shape, dtype=bool)
    for index in product(*(range(size) for size in shape)):
        region = tuple(
            slice(i * f, min((i + 1) * f, s))
            for i, f, s in zip(index, factors_zyx, pixels.shape)
        )
        samples = pixels[region]
        selected = samples[valid[region] & np.isfinite(samples)]
        if selected.size:
            mean = selected.astype(np.float64).mean()
            expected[index] = np.rint(mean) if pixels.dtype.kind in "ui" else mean
            expected_valid[index] = True
    return expected, expected_valid


@pytest.mark.parametrize("storage", ["n5", "hdf5"])
@pytest.mark.parametrize("dtype", ["uint8", "uint16", "float32"])
def test_mipmaps_match_independent_valid_means_and_preserve_level_zero(
    tmp_path, storage, dtype
):
    source, pixels, valid, calls = volume(shape=(5, 7, 9), dtype=dtype)
    valid[:2, :3, :4] = False
    factors = ((1, 1, 1), (2, 3, 1), (4, 3, 2))
    result = export_slab_bdv(
        [source],
        tmp_path / "pyramid",
        source_manifest_identity="original",
        storage_format=storage,
        chunk_shape_zyx=(2, 4, 3),
        resolution_factors_xyz=factors,
    )
    assert result.complete, result.error
    assert len(calls) == 18  # Each raw base chunk read only once.
    root = tmp_path / "pyramid"
    target = (
        h5py.File(root / "data.h5", "r")
        if storage == "hdf5"
        else zarr.open_group(zarr.N5Store(str(root / "data.n5")), mode="r")
    )
    try:
        if storage == "hdf5":
            np.testing.assert_array_equal(target["s00/resolutions"][:], factors)
            assert target["s00/subdivisions"].shape == (3, 3)
        else:
            assert target["setup0"].attrs["downsamplingFactors"] == [
                list(f) for f in factors
            ]
        for level, xyz in enumerate(factors):
            path = (
                f"t00000/s00/{level}/cells"
                if storage == "hdf5"
                else f"setup0/timepoint0/s{level}"
            )
            mask_path = (
                "navigate/validity/s00"
                if level == 0
                else f"navigate/validity_levels/s00/{level}"
            )
            if level == 0:
                expected, expected_valid = pixels, valid
            else:
                expected, expected_valid = reference_mean(pixels, valid, xyz[::-1])
            np.testing.assert_allclose(target[path][:], expected, equal_nan=True)
            np.testing.assert_array_equal(target[mask_path][:], expected_valid)
            assert target[path].dtype == np.dtype(dtype)
            if storage == "n5":
                assert target[path].attrs["downsamplingFactors"] == list(xyz)
        metadata = json.loads((root / "export_manifest.json").read_text())
        assert metadata["resolution_factors_xyz"] == [list(f) for f in factors]
        assert "multiresolution" in metadata["format_profile"]
    finally:
        if storage == "hdf5":
            target.close()
        else:
            target.store.close()


@pytest.mark.parametrize("dtype", ["uint8", "uint16", "float32"])
def test_registration_proxy_is_bounded_and_places_centers_without_double_scale(dtype):
    source, pixels, valid, calls = volume(shape=(9, 11, 13), dtype=dtype)
    valid[:4, :5, :6] = False
    proxy = downsample_bdv_volume(
        source, (3, 4, 2), source_chunk_shape_zyx=(2, 3, 4), max_buffer_bytes=100000
    )
    assert source.setup.shape_zyx == (9, 11, 13)
    assert proxy.setup.shape_zyx == (5, 3, 5)
    region = (slice(1, 5), slice(0, 3), slice(1, 4))
    actual, mask = proxy.read_block(region)
    expected, expected_valid = reference_mean(pixels, valid, (2, 4, 3))
    np.testing.assert_allclose(actual, expected[region], equal_nan=True)
    np.testing.assert_array_equal(mask, expected_valid[region])
    assert all(
        all(part.stop - part.start <= n for part, n in zip(call, (2, 3, 4)))
        for call in calls
    )
    index = np.array([1, 1, 2, 1])
    original_center = np.array([2 * 1 + 0.5, 4 * 1 + 1.5, 3 * 2 + 1, 1])
    np.testing.assert_allclose(
        np.asarray(proxy.setup.affine_xyz_from_zyx) @ index,
        np.asarray(source.setup.affine_xyz_from_zyx) @ original_center,
    )
    assert json.loads(proxy.setup.provenance_json)["registration_proxy"][
        "factors_xyz"
    ] == [3, 4, 2]


def test_proxy_integer_rounding_and_all_invalid_cells_are_deterministic():
    source, pixels, valid, _ = volume(shape=(2, 2, 4), dtype="uint16")
    pixels[:] = np.array([0, 1, 1, 2], dtype="uint16")
    valid[:, 1, 2:] = False
    proxy = downsample_bdv_volume(source, (2, 1, 1))
    result, mask = proxy.read_block((slice(0, 2), slice(0, 2), slice(0, 2)))
    np.testing.assert_array_equal(result, [[[0, 2], [0, 0]], [[0, 2], [0, 0]]])
    assert not mask[:, 1, 1].any()


def test_proxy_excludes_nonfinite_samples_even_when_marked_valid():
    source, pixels, valid, _ = volume(shape=(1, 1, 6), dtype="float32")
    pixels[:] = [[[np.nan, 6.0, np.inf, -np.inf, 2.0, 4.0]]]
    valid[:] = True
    proxy = downsample_bdv_volume(source, (2, 1, 1))
    result, mask = proxy.read_block((slice(0, 1), slice(0, 1), slice(0, 3)))
    np.testing.assert_array_equal(result, [[[6.0, 0.0, 3.0]]])
    np.testing.assert_array_equal(mask, [[[True, False, True]]])
    assert valid.all() and np.isnan(pixels[0, 0, 0])


def test_proxy_memory_bound_rejects_before_source_read():
    source, _, _, calls = volume()
    proxy = downsample_bdv_volume(
        source, (2, 2, 2), source_chunk_shape_zyx=(2, 2, 2), max_buffer_bytes=100
    )
    with pytest.raises(ValueError, match="memory budget"):
        proxy.read_block((slice(0, 1), slice(0, 1), slice(0, 1)))
    assert not calls


@pytest.mark.parametrize(
    "levels",
    [
        (),
        ((2, 2, 2),),
        ((1, 1, 1), (1, 1, 1)),
        ((1, 1, 1), (2, 2, 2), (4, 1, 2)),
        ((1, 1, 1), (0, 2, 2)),
        ((1, 1, 1), (2.0, 2, 2)),
    ],
)
def test_invalid_pyramid_factors_fail_before_creating_output(tmp_path, levels):
    source, _, _, calls = volume()
    output = tmp_path / "invalid"
    with pytest.raises(ValueError, match="Resolution"):
        export_slab_bdv(
            [source],
            output,
            source_manifest_identity="source",
            resolution_factors_xyz=levels,
        )
    assert not output.exists() and not calls


def test_pyramid_memory_is_checked_before_source_or_output(tmp_path):
    source, _, _, calls = volume()
    with pytest.raises(ValueError, match="pyramid chunk.*memory budget"):
        export_slab_bdv(
            [source],
            tmp_path / "large",
            source_manifest_identity="source",
            resolution_factors_xyz=((1, 1, 1), (2, 2, 2)),
            max_buffer_bytes=5000,
        )
    assert not (tmp_path / "large").exists() and not calls


def test_cancellation_during_pyramid_does_not_publish_partial_dataset(tmp_path):
    source, _, _, calls = volume()
    stopped = False

    def progress(value):
        nonlocal stopped
        stopped = value["written_chunks"] > len(calls)

    result = export_slab_bdv(
        [source],
        tmp_path / "cancel",
        source_manifest_identity="source",
        storage_format="n5",
        resolution_factors_xyz=((1, 1, 1), (2, 2, 2)),
        chunk_shape_zyx=(1, 2, 3),
        progress=progress,
        cancelled=lambda: stopped,
    )
    assert result.status == "cancelled"
    assert result.completed_setup_ids == ()
    assert not (tmp_path / "cancel/dataset.xml").exists()
