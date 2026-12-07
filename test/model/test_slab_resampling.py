"""Independent physical-coordinate signals through bounded composed sampling."""

import json
from dataclasses import replace

import numpy as np
import pytest

from navigate.model.slab_resampling import (
    CartesianGrid,
    ReconstructionCancelled,
    ResamplingOptions,
    grid_for_transform,
    iter_reconstructed_blocks,
    reconstruct_region,
)
from navigate.tools.slab_geometry import plan_slab
from navigate.tools.slab_reconstruction import (
    ReconstructionCalibration,
    SweepTiming,
    SweepTransform,
)
from test.model.test_synthetic_slab_acquisition import make_slab


class ArraySource:
    def __init__(self, pixels, valid=None, max_read_bytes=1024 * 1024):
        self.pixels = np.asarray(pixels)
        self.valid = np.ones(self.pixels.shape, dtype=bool) if valid is None else valid
        self.max_read_bytes = max_read_bytes
        self.reads = []

    @property
    def shape_zyx(self):
        return self.pixels.shape

    @property
    def dtype(self):
        return self.pixels.dtype

    def read_region(self, slices_zyx):
        self.reads.append(slices_zyx)
        pixels = self.pixels[slices_zyx].copy()
        assert pixels.nbytes + pixels.size <= self.max_read_bytes
        return pixels, self.valid[slices_zyx].copy()


class IdentityTransform:
    def __init__(self, shape, valid_bounds=None):
        self.shape_zyx = tuple(shape)
        self.valid_bounds_zyx = (
            tuple((0, count - 1) for count in shape)
            if valid_bounds is None
            else valid_bounds
        )
        self.bounds_xyz_um: tuple[tuple[float, ...], tuple[float, ...]] = (
            tuple(value[0] for value in reversed(self.valid_bounds_zyx)),
            tuple(value[1] for value in reversed(self.valid_bounds_zyx)),
        )

    def inverse_points(self, points_xyz):
        return np.asarray(points_xyz)[..., ::-1].copy()


def assemble(source, transform, grid, options=None):
    dtype = (
        source.dtype
        if options is not None and options.interpolation == "nearest"
        else np.dtype("float32")
    )
    output = np.empty(grid.shape_zyx, dtype=dtype)
    valid = np.zeros(grid.shape_zyx, dtype=bool)
    coverage = np.zeros(grid.shape_zyx, dtype=np.uint8)
    blocks = []
    for block in iter_reconstructed_blocks(source, transform, grid, options=options):
        output[block.slices_zyx] = block.pixels
        valid[block.slices_zyx] = block.valid
        coverage[block.slices_zyx] += 1
        blocks.append(block)
    assert np.all(coverage == 1)
    return output, valid, blocks


def world_grid(grid):
    z, y, x = np.indices(grid.shape_zyx)
    return np.stack((x, y, z), axis=-1) * grid.spacing_xyz_um + grid.origin_xyz_um


def oracle_raw_coordinates(sweep, calibration):
    """Compute coordinates directly from the physical terms, not SweepTransform."""
    k, r, c = np.indices((sweep.frame_count, *sweep.view.shape), dtype=np.float64)
    height, width = sweep.view.shape
    if calibration.flip_rows:
        r = height - 1 - r
    if calibration.flip_columns:
        c = width - 1 - c
    timing = calibration.timing
    q = r if timing.row_direction == 1 else height - 1 - r
    if timing.row_model == "global":
        row_offset = 0
    elif timing.row_model == "linear":
        row_offset = q * timing.row_interval_ns
    else:
        row_offset = np.floor(q / timing.row_group_size) * timing.row_interval_ns
    if timing.illumination_start_ns is None:
        midpoint = timing.exposure_ns / 2
    else:
        midpoint = timing.illumination_start_ns + timing.illumination_duration_ns / 2
    seconds = (timing.trigger_latency_ns + midpoint + row_offset) / 1e9
    world = (
        np.asarray(sweep.origin_um)
        + k[..., None] * abs(sweep.signed_step_um) * sweep.fast_direction
        + (r - (height - 1) / 2)[..., None] * sweep.view.row_vector_um
        + (c - (width - 1) / 2)[..., None] * sweep.view.column_vector_um
        + np.asarray(seconds)[..., None] * sweep.speed_um_s * sweep.fast_direction
    )
    registration = np.asarray(calibration.registration_xyz)
    return world @ registration[:3, :3].T + registration[:3, 3]


@pytest.mark.parametrize("interpolation", ["nearest", "linear"])
def test_identity_preserves_samples_dtype_and_output_ownership(interpolation):
    raw = np.arange(4 * 5 * 6, dtype=np.uint16).reshape(4, 5, 6)
    source = ArraySource(raw)
    options = ResamplingOptions(interpolation, chunk_shape_zyx=(2, 3, 4))
    output, valid, blocks = assemble(
        source,
        IdentityTransform(raw.shape),
        CartesianGrid((0, 0, 0), (1, 1, 1), raw.shape),
        options,
    )
    np.testing.assert_array_equal(output, raw)
    assert np.all(valid)
    assert output.dtype == (np.float32 if interpolation == "linear" else np.uint16)
    assert len(blocks) > 1
    assert not np.shares_memory(blocks[0].pixels, blocks[1].pixels)
    assert not np.shares_memory(blocks[0].pixels, raw)


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("row_model", ["global", "linear", "grouped"])
@pytest.mark.parametrize(
    "flip_rows,flip_columns,row_direction",
    [
        (False, False, 1),
        (True, False, 1),
        (False, True, -1),
        (True, True, -1),
    ],
)
def test_physical_ramp_survives_one_composed_resampling(
    direction, row_model, flip_rows, flip_columns, row_direction
):
    plan = make_slab(direction=direction)
    timing = SweepTiming(
        20_000_000,
        trigger_latency_ns=2_000_000,
        row_model=row_model,
        row_interval_ns=0 if row_model == "global" else 5_000_000,
        row_group_size=2 if row_model == "grouped" else 1,
        row_direction=row_direction,
        illumination_start_ns=2_000_000,
        illumination_duration_ns=8_000_000,
        provenance="synthetic",
    )
    registration = ((0.8, -0.6, 0, -2), (0.6, 0.8, 0, 3), (0, 0, 1.1, 4), (0, 0, 0, 1))
    calibration = ReconstructionCalibration(
        timing, flip_rows, flip_columns, registration, "fixture-registration"
    )
    sweep = plan.sweeps[0]
    transform = SweepTransform(sweep, calibration)
    coefficients = np.array((0.7, 1.1, 1.9))
    raw = (oracle_raw_coordinates(sweep, calibration) @ coefficients + 100).astype(
        np.float32
    )
    grid = grid_for_transform(transform, (0.25, 0.25, 0.25))
    output, valid, _ = assemble(ArraySource(raw), transform, grid)
    assert np.count_nonzero(valid) > 10
    expected = world_grid(grid) @ coefficients + 100
    np.testing.assert_allclose(output[valid], expected[valid], atol=2e-5, rtol=1e-7)
    assert np.isnan(output[~valid]).all()


@pytest.mark.parametrize("direction", [-1, 1])
def test_shared_physical_bead_aligns_across_rows_heights_and_views(direction):
    plan = make_slab(multi=True, direction=direction)
    first = plan.calibration.views[0]
    second = replace(
        first,
        view_id="right",
        column_vector_um=tuple(-v for v in first.column_vector_um),
    )
    plan = plan_slab(
        replace(plan.calibration, views=(first, second)),
        replace(plan.request, spacing_view="left"),
    )
    calibration = ReconstructionCalibration(
        SweepTiming(50_000_000, provenance="synthetic")
    )
    center = np.array((1.5, 0.5, 0.5))
    peaks = []
    for sweep in plan.sweeps:
        world = oracle_raw_coordinates(sweep, calibration)
        raw = (
            1000 * np.exp(-np.sum((world - center) ** 2, axis=-1) / (2 * 0.4**2))
        ).astype(np.float32)
        transform = SweepTransform(sweep, calibration)
        grid = grid_for_transform(transform, (0.5, 0.5, 0.5))
        output, valid, _ = assemble(ArraySource(raw), transform, grid)
        peak = np.unravel_index(np.nanargmax(output), output.shape)
        assert valid[peak]
        peaks.append(world_grid(grid)[peak])
        assert output[peak] == pytest.approx(1000)
    assert len(peaks) == 8
    np.testing.assert_allclose(peaks, np.broadcast_to(center, (8, 3)))


def test_missing_plane_invalidates_only_contributing_interpolation_support():
    raw = np.arange(3 * 3 * 3, dtype=np.uint16).reshape(3, 3, 3)
    mask = np.ones(raw.shape, dtype=bool)
    mask[1] = False
    grid = CartesianGrid((0, 0, 0), (1, 1, 0.5), (5, 3, 3))
    output, valid, _ = assemble(
        ArraySource(raw, mask), IdentityTransform(raw.shape), grid
    )
    assert valid[0].all() and valid[-1].all()
    assert not valid[1:4].any()
    assert np.isnan(output[1:4]).all()
    np.testing.assert_array_equal(output[0], raw[0])
    np.testing.assert_array_equal(output[-1], raw[-1])


def test_single_bad_pixel_is_not_replaced_by_zero_or_blended_as_valid():
    raw = np.ones((2, 2, 2), dtype=np.float32) * 123
    mask = np.ones(raw.shape, dtype=bool)
    mask[1, 1, 1] = False
    grid = CartesianGrid((0, 0, 0), (0.5, 0.5, 0.5), (3, 3, 3))
    output, valid, _ = assemble(
        ArraySource(raw, mask), IdentityTransform(raw.shape), grid
    )
    assert output[0, 0, 0] == 123 and valid[0, 0, 0]
    assert not valid[1, 1, 1] and np.isnan(output[1, 1, 1])
    assert np.all(output[valid] == 123)


@pytest.mark.parametrize("bad", [np.nan, np.inf, -np.inf])
def test_nonfinite_source_pixels_are_explicitly_invalid(bad):
    raw = np.ones((2, 2, 2), dtype=np.float32)
    raw[0, 0, 0] = bad
    output, valid, _ = assemble(
        ArraySource(raw),
        IdentityTransform(raw.shape),
        CartesianGrid((0, 0, 0), (1, 1, 1), raw.shape),
    )
    assert not valid[0, 0, 0] and np.isnan(output[0, 0, 0])
    assert valid.sum() == 7


def test_retained_crop_and_padding_domain_is_not_claimed_as_valid():
    raw = np.ones((5, 6, 7), dtype=np.uint16)
    transform = IdentityTransform(raw.shape, ((1, 3), (1, 4), (2, 4)))
    output, valid, _ = assemble(
        ArraySource(raw), transform, CartesianGrid((0, 0, 0), (1, 1, 1), raw.shape)
    )
    expected = np.zeros(raw.shape, dtype=bool)
    expected[1:4, 1:5, 2:5] = True
    np.testing.assert_array_equal(valid, expected)
    assert np.isnan(output[~valid]).all()


def test_outside_support_never_reads_raw_data():
    source = ArraySource(np.ones((3, 3, 3), dtype=np.uint16))
    output, valid, _ = assemble(
        source,
        IdentityTransform(source.shape_zyx),
        CartesianGrid((100, 100, 100), (1, 1, 1), (2, 2, 2)),
    )
    assert not source.reads and not valid.any() and np.isnan(output).all()


def test_read_budget_and_working_memory_force_bounded_adaptive_chunks():
    raw = np.arange(17**3, dtype=np.uint16).reshape(17, 17, 17)
    source = ArraySource(raw, max_read_bytes=128)
    options = ResamplingOptions(chunk_shape_zyx=(9, 9, 9), max_working_bytes=4096)
    output, valid, blocks = assemble(
        source,
        IdentityTransform(raw.shape),
        CartesianGrid((0, 0, 0), (2, 2, 2), (9, 9, 9)),
        options,
    )
    np.testing.assert_array_equal(output, raw[::2, ::2, ::2])
    assert valid.all() and len(blocks) > 1
    assert max(block.pixels.size for block in blocks) <= 4096 // 384
    assert all(
        np.prod([item.stop - item.start for item in selection]) * (raw.itemsize + 1)
        <= 128
        for selection in source.reads
    )


def test_source_read_budget_includes_mask_and_subdivides_before_reading():
    raw = np.arange(8, dtype=np.uint16).reshape(2, 2, 2)
    source = ArraySource(raw, max_read_bytes=16)
    output, valid, blocks = assemble(
        source,
        IdentityTransform(raw.shape),
        CartesianGrid((0, 0, 0), (1, 1, 1), raw.shape),
    )
    np.testing.assert_array_equal(output, raw)
    assert valid.all() and len(blocks) > 1


def test_float32_overflow_is_invalid_while_nearest_preserves_float64():
    raw = np.full((2, 2, 2), 1e300, dtype=np.float64)
    grid = CartesianGrid((0, 0, 0), (1, 1, 1), raw.shape)
    transform = IdentityTransform(raw.shape)
    output, valid, _ = assemble(ArraySource(raw), transform, grid)
    assert np.isnan(output).all() and not valid.any()
    nearest, valid, _ = assemble(
        ArraySource(raw), transform, grid, ResamplingOptions("nearest")
    )
    np.testing.assert_array_equal(nearest, raw)
    assert valid.all()


@pytest.mark.parametrize("interpolation", ["nearest", "linear"])
def test_requested_region_matches_streaming_without_full_volume_allocation(
    interpolation,
):
    raw = np.arange(6 * 7 * 8, dtype=np.uint16).reshape(6, 7, 8)
    grid = CartesianGrid((0, 0, 0), (1, 1, 1), raw.shape)
    source = ArraySource(raw, max_read_bytes=100)
    region = (slice(1, 5), slice(2, 6), slice(3, 7))
    options = ResamplingOptions(interpolation, max_working_bytes=4096)
    output, valid = reconstruct_region(
        source, IdentityTransform(raw.shape), grid, region, options=options
    )
    np.testing.assert_array_equal(output, raw[region])
    assert valid.all()
    assert all(
        selection[0].start >= 1 and selection[1].start >= 2 and selection[2].start >= 3
        for selection in source.reads
    )


def test_cancel_before_read_or_after_read_never_yields_unconfirmed_block():
    source = ArraySource(np.ones((2, 2, 2), dtype=np.uint16))
    transform = IdentityTransform(source.shape_zyx)
    grid = CartesianGrid((0, 0, 0), (1, 1, 1), source.shape_zyx)
    with pytest.raises(ReconstructionCancelled):
        list(iter_reconstructed_blocks(source, transform, grid, cancelled=lambda: True))
    assert source.reads == []
    with pytest.raises(ReconstructionCancelled):
        list(
            iter_reconstructed_blocks(
                source, transform, grid, cancelled=lambda: bool(source.reads)
            )
        )
    assert len(source.reads) == 1


def test_cancellation_between_blocks_retains_previous_owned_result():
    source = ArraySource(np.arange(8, dtype=np.uint16).reshape(2, 2, 2))
    cancelled = False
    iterator = iter_reconstructed_blocks(
        source,
        IdentityTransform(source.shape_zyx),
        CartesianGrid((0, 0, 0), (1, 1, 1), source.shape_zyx),
        options=ResamplingOptions(chunk_shape_zyx=(1, 1, 1)),
        cancelled=lambda: cancelled,
    )
    first = next(iterator)
    previous = first.pixels.copy()
    cancelled = True
    with pytest.raises(ReconstructionCancelled):
        next(iterator)
    np.testing.assert_array_equal(first.pixels, previous)


@pytest.mark.parametrize(
    "field,value",
    [
        ("shape_zyx", (0, 1, 1)),
        ("shape_zyx", (True, 1, 1)),
        ("shape_zyx", (2**53, 1, 1)),
        ("shape_zyx", (2**30, 2**30, 8)),
        ("origin_xyz_um", (np.nan, 0, 0)),
        ("spacing_xyz_um", (0, 1, 1)),
        ("spacing_xyz_um", (True, 1, 1)),
    ],
)
def test_grid_rejects_invalid_or_unrepresentable_coordinates(field, value):
    kwargs = {
        "origin_xyz_um": (0, 0, 0),
        "spacing_xyz_um": (1, 1, 1),
        "shape_zyx": (2, 2, 2),
    }
    kwargs[field] = value
    with pytest.raises(ValueError):
        CartesianGrid(**kwargs)


def test_grid_rejects_spacing_that_collapses_at_large_origin():
    with pytest.raises(ValueError, match="precision"):
        CartesianGrid((1e20, 0, 0), (1, 1, 1), (2, 2, 2))


def test_grid_json_roundtrip_axis_matrix_and_global_alignment():
    grid = CartesianGrid((-3, 2, 8), (0.5, 1, 2), (3, 4, 5))
    assert CartesianGrid.from_dict(json.loads(json.dumps(grid.to_dict()))) == grid
    np.testing.assert_array_equal(
        np.asarray(grid.affine_xyz_from_zyx) @ (1, 2, 3, 1), (-1.5, 4, 10, 1)
    )
    transform = IdentityTransform((3, 4, 5))
    transform.bounds_xyz_um = ((-1.2, 0.2, -2.1), (1.3, 3.2, -0.1))
    aligned = grid_for_transform(transform, (0.5, 1, 1))
    assert aligned.origin_xyz_um == (-1.5, 0, -3)
    assert aligned.shape_zyx == (4, 5, 7)


@pytest.mark.parametrize(
    "settings",
    [
        {"interpolation": "cubic"},
        {"chunk_shape_zyx": (0, 2, 2)},
        {"max_working_bytes": True},
        {"max_output_voxels": 0},
    ],
)
def test_invalid_options_are_rejected(settings):
    with pytest.raises(ValueError):
        ResamplingOptions(**settings)


def test_excessive_output_or_tiny_workspace_fails_before_raw_read():
    source = ArraySource(np.ones((2, 2, 2), dtype=np.uint16))
    transform = IdentityTransform(source.shape_zyx)
    grid = CartesianGrid((0, 0, 0), (1, 1, 1), source.shape_zyx)
    for options in (
        ResamplingOptions(max_output_voxels=2),
        ResamplingOptions(max_working_bytes=1),
    ):
        with pytest.raises(ValueError, match="budget"):
            list(iter_reconstructed_blocks(source, transform, grid, options=options))
    with pytest.raises(ValueError, match="budget"):
        reconstruct_region(
            source,
            transform,
            grid,
            (slice(None), slice(None), slice(None)),
            options=ResamplingOptions(max_working_bytes=8),
        )
    assert source.reads == []


@pytest.mark.parametrize(
    "region",
    [
        (slice(0, 1),),
        (slice(0, 3),) * 3,
        (slice(-1, 1),) * 3,
        (slice(1, 1),) * 3,
        (slice(0, 2, 2),) * 3,
    ],
)
def test_invalid_output_region_fails_before_raw_read(region):
    source = ArraySource(np.ones((2, 2, 2), dtype=np.uint16))
    with pytest.raises(ValueError):
        list(
            iter_reconstructed_blocks(
                source,
                IdentityTransform(source.shape_zyx),
                CartesianGrid((0, 0, 0), (1, 1, 1), source.shape_zyx),
                region_zyx=region,
            )
        )
    assert source.reads == []


@pytest.mark.parametrize(
    "broken", ["pixel_shape", "pixel_dtype", "mask_shape", "mask_dtype"]
)
def test_reader_contract_mismatch_is_rejected(broken):
    class BrokenSource(ArraySource):
        def read_region(self, slices_zyx):
            pixels, valid = super().read_region(slices_zyx)
            if broken == "pixel_shape":
                pixels = pixels[0]
            elif broken == "pixel_dtype":
                pixels = pixels.astype(np.float64)
            elif broken == "mask_shape":
                valid = valid[0]
            else:
                valid = valid.astype(np.uint8)
            return pixels, valid

    source = BrokenSource(np.ones((2, 2, 2), dtype=np.uint16))
    with pytest.raises(ValueError, match="Source reader"):
        list(
            iter_reconstructed_blocks(
                source,
                IdentityTransform(source.shape_zyx),
                CartesianGrid((0, 0, 0), (1, 1, 1), source.shape_zyx),
            )
        )
