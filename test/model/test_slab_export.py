"""Reopen offline slab exports and check calibrated pixels, identity and state."""

import json
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from typing import Any

import h5py
import numpy as np
import pytest
import zarr

from navigate.model import slab_export
from navigate.model.slab_export import (
    ReconstructionBinding,
    ReconstructionProfile,
    export_slab,
    main,
    synthetic_reconstruction_profile,
)
from navigate.model.slab_manifest import load_slab_manifest
from navigate.model.slab_reader import open_saved_slab
from navigate.model.slab_resampling import ResamplingOptions
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import SyntheticSweepBackend, SyntheticSweepConfig
from navigate.tools.slab_geometry import plan_slab
from navigate.tools.slab_reconstruction import ReconstructionCalibration, SweepTiming
from test.model.test_slab_reader import snapshot
from test.model.test_synthetic_slab_acquisition import make_slab


def acquire(tmp_path, *, plan=None, confirmed=True, stop_after_sweep=False):
    """Save a real coordinator/writer acquisition with explicit simulator timing."""
    plan = make_slab() if plan is None else plan
    config = SyntheticSweepConfig(exposure_ns=4_000_000, row_interval_ns=2_000_000)
    root = tmp_path / "raw"
    stop = False

    def progress(value):
        nonlocal stop
        if stop_after_sweep and value.status == "complete":
            stop = True

    result = SweepCoordinator(SyntheticSweepBackend(config)).run_slab(
        plan,
        root,
        "export-fixture",
        confirmed_context=(
            {"simulation": True, "synthetic_config": asdict(config)}
            if confirmed
            else None
        ),
        cancelled=lambda: stop,
        progress=progress,
    )
    assert result.cancelled if stop_after_sweep else result.complete
    return root, plan


def profile_for(root, *, timing=None, flips=(False, False), translation=(0, 0, 0)):
    manifest = load_slab_manifest(root)
    registration = np.eye(4)
    registration[:3, 3] = translation
    calibration = ReconstructionCalibration(
        timing or SweepTiming(4_000_000, row_model="linear", row_interval_ns=2_000_000),
        flip_rows=flips[0],
        flip_columns=flips[1],
        registration_xyz=tuple(
            tuple(float(value) for value in row) for row in registration
        ),
        registration_id="analytic-registration",
    )
    return ReconstructionProfile(
        "test-profile",
        manifest.identity_hash,
        tuple(
            ReconstructionBinding(view, channel, calibration)
            for view, channel in dict.fromkeys(
                (sweep.view.view_id, sweep.channel) for sweep in manifest.plan.sweeps
            )
        ),
    )


def output_plan(root, format):
    if format == "zarr":
        return json.loads((root / "reconstruction_plan.json").read_text())
    return json.loads((root / "export_manifest.json").read_text())["source_context"]


def read_output(root, format, sweep_index) -> tuple[np.ndarray, np.ndarray]:
    if format == "zarr":
        group = zarr.open_group(str(root / f"sweep-{sweep_index:06d}.zarr"), mode="r")
        pixels, valid = group["0"], group["valid"]
        assert isinstance(pixels, zarr.Array) and isinstance(valid, zarr.Array)
        return np.asarray(pixels[:]), np.asarray(valid[:])
    if format == "n5":
        stored = zarr.open_group(zarr.N5Store(str(root / "data.n5")), mode="r")
        return (
            np.asarray(stored[f"setup{sweep_index}/timepoint0/s0"][:]),
            np.asarray(stored[f"navigate/validity/s{sweep_index:02d}"][:], dtype=bool),
        )
    with h5py.File(root / "data.h5", "r") as stored:
        pixels = stored[f"t00000/s{sweep_index:02d}/0/cells"]
        valid = stored[f"navigate/validity/s{sweep_index:02d}"]
        assert isinstance(pixels, h5py.Dataset) and isinstance(valid, h5py.Dataset)
        return np.asarray(pixels[:]), np.asarray(valid[:], dtype=bool)


def assert_analytic_ramp(pixels, valid, grid, sweep, calibration):
    """Invert the aligned fixture independently of production reconstruction."""
    z, y, x = np.indices(pixels.shape, dtype=float)
    origin = grid["origin_xyz_um"]
    spacing = grid["spacing_xyz_um"]
    xyz = np.stack(
        (
            origin[0] + x * spacing[0],
            origin[1] + y * spacing[1],
            origin[2] + z * spacing[2],
        ),
        axis=-1,
    )
    xyz -= np.asarray(calibration.registration_xyz)[:3, 3]
    rows, columns = sweep.view.shape
    native_row = xyz[..., 2] - sweep.origin_um[2] + (rows - 1) / 2
    native_column = xyz[..., 1] - sweep.origin_um[1] + (columns - 1) / 2
    timing = calibration.timing
    row = native_row if timing.row_direction == 1 else rows - 1 - native_row
    if timing.row_model == "grouped":
        delay = np.interp(
            row,
            np.arange(rows),
            np.floor(np.arange(rows) / timing.row_group_size) * timing.row_interval_ns,
        )
    else:
        delay = row * timing.row_interval_ns
    midpoint = timing.trigger_latency_ns + timing.exposure_ns / 2
    sign = sweep.fast_direction[0]
    k = (
        xyz[..., 0]
        - sweep.origin_um[0]
        - sign * sweep.speed_um_s * (midpoint + delay) * 1e-9
    ) / (sign * abs(sweep.signed_step_um))
    row = rows - 1 - native_row if calibration.flip_rows else native_row
    column = columns - 1 - native_column if calibration.flip_columns else native_column
    crop_row, crop_column = sweep.view.crop_pixels
    expected_valid = np.ones(pixels.shape, dtype=bool)
    for coordinate, lower, upper in (
        (k, sweep.valid_frame_start, sweep.valid_frame_stop - 1),
        (row, crop_row, rows - crop_row - 1),
        (column, crop_column, columns - crop_column - 1),
    ):
        expected_valid &= (coordinate >= lower - 1e-10) & (coordinate <= upper + 1e-10)
    np.testing.assert_array_equal(valid, expected_valid)
    assert valid.any() and (~valid).any()
    np.testing.assert_allclose(
        pixels[valid], (17 * k + 3 * row + column)[valid], rtol=2e-6, atol=1e-5
    )
    assert np.isnan(pixels[~valid]).all()


@pytest.mark.parametrize("direction", [-1, 1])
def test_reopened_zarr_and_bdv_match_analytic_multiheight_channel_ramps(
    tmp_path, direction
):
    original = make_slab(multi=True, direction=direction, channels=("green", "red"))
    right = replace(
        original.calibration.views[0],
        view_id="right",
        shape=(6, 8),
        center_um=(0.25, 0.5, -0.25),
    )
    planned = plan_slab(
        replace(original.calibration, views=(*original.calibration.views, right)),
        replace(original.request, spacing_view="left"),
    )
    root, plan = acquire(
        tmp_path,
        plan=planned,
    )
    before = snapshot(root)
    profile = profile_for(root, flips=(True, False), translation=(0.35, -0.45, 0.25))
    options = ResamplingOptions(chunk_shape_zyx=(2, 3, 4))
    for format in ("zarr", "bdv", "n5"):
        output = tmp_path / format
        result = export_slab(
            root,
            output,
            profile=profile,
            format=format,
            spacing_xyz_um=(0.5, 0.75, 0.25),
            options=options,
        )
        assert result.complete and result.completed_volumes == len(plan.sweeps)
        assert len({sweep.view.view_id for sweep in plan.sweeps}) == 2
        assert len({sweep.height_index for sweep in plan.sweeps}) >= 2
        assert len({sweep.row_index for sweep in plan.sweeps}) >= 2
        metadata = output_plan(output, format)
        assert metadata["resampling_passes"] == 1 and metadata["fusion"] == "none"
        assert metadata["profile"] == profile.to_dict()
        assert metadata["source"]["pixel_integrity"] == "not_hashed"
        for index, sweep in enumerate(plan.sweeps):
            pixels, valid = read_output(output, format, index)
            volume = metadata["volumes"][index]
            assert volume["height_index"] == sweep.height_index
            assert volume["row_index"] == sweep.row_index
            assert volume["channel_id"] == sweep.channel
            assert_analytic_ramp(
                pixels, valid, volume["grid"], sweep, profile.calibration_for(sweep)
            )
            if format in ("bdv", "n5"):
                other_pixels, other_valid = read_output(
                    tmp_path / "zarr", "zarr", index
                )
                np.testing.assert_equal(pixels, other_pixels)
                np.testing.assert_array_equal(valid, other_valid)
            else:
                group = zarr.open_group(
                    str(output / f"sweep-{index:06d}.zarr"), mode="r"
                )
                scale = group.attrs["multiscales"][0]
                assert scale["version"] == "0.4"
                assert [axis["name"] for axis in scale["axes"]] == ["z", "y", "x"]
                assert all(axis["unit"] == "micrometer" for axis in scale["axes"])
                transforms = scale["datasets"][0]["coordinateTransformations"]
                assert transforms[0] == {"type": "scale", "scale": [0.25, 0.75, 0.5]}
                assert (
                    transforms[1]["translation"]
                    == volume["grid"]["origin_xyz_um"][::-1]
                )
                assert group.attrs["navigate"]["complete"]
                assert group.attrs["navigate"]["validity_path"] == "valid"
    assert snapshot(root) == before


@pytest.mark.parametrize("format", ["bdv", "n5"])
@pytest.mark.parametrize("direction", [-1, 1])
def test_raw_bdv_crops_without_resampling_and_places_flipped_pixels(
    tmp_path, direction, format
):
    original = make_slab(direction=direction)
    view = replace(original.calibration.views[0], crop_pixels=(1, 1))
    plan = plan_slab(
        replace(original.calibration, views=(view,)),
        replace(original.request, padding_frames=1),
    )
    root, _ = acquire(tmp_path, plan=plan)
    timing = SweepTiming(
        4_000_000,
        trigger_latency_ns=3_000_000,
        row_model="linear",
        row_interval_ns=2_000_000,
        row_direction=-1,
    )
    profile = profile_for(
        root, timing=timing, flips=(True, True), translation=(2, -1, 4)
    )
    output = tmp_path / "raw-bdv"
    result = export_slab(root, output, profile=profile, format=format, mode="raw")
    assert result.complete
    xml = ET.parse(output / "dataset.xml").getroot()
    matrices = xml.findall("ViewRegistrations/ViewRegistration/ViewTransform/affine")
    for index, (sweep, node) in enumerate(zip(plan.sweeps, matrices)):
        pixels, valid = read_output(output, format, index)
        k, r, c = np.indices(pixels.shape)
        k += sweep.valid_frame_start
        r += 1
        c += 1
        np.testing.assert_array_equal(pixels, 17 * k + 3 * r + c)
        assert pixels.dtype == np.uint16 and valid.all()
        assert node.text is not None
        matrix = np.fromstring(node.text, sep=" ").reshape(3, 4)
        for local in ((0, 0, 0), tuple(size - 1 for size in pixels.shape)):
            ordinal, row, column = np.asarray(local) + [sweep.valid_frame_start, 1, 1]
            native_row = view.shape[0] - 1 - row
            native_column = view.shape[1] - 1 - column
            expected = np.asarray(
                sweep.image_point(int(ordinal), native_row, native_column)
            )
            delay = 5_000_000 + (view.shape[0] - 1 - native_row) * 2_000_000
            expected += (
                np.asarray(sweep.fast_direction) * sweep.speed_um_s * delay * 1e-9
            )
            expected += [2, -1, 4]
            np.testing.assert_allclose(matrix @ [*reversed(local), 1], expected)
    metadata = output_plan(output, "bdv")
    assert metadata["resampling_passes"] == 0
    assert all(item["grid"] is None for item in metadata["volumes"])


@pytest.mark.parametrize("format", ["zarr", "bdv", "n5"])
def test_grouped_timing_requires_resampling_and_retains_exact_row_center_model(
    tmp_path, format
):
    root, plan = acquire(tmp_path)
    timing = SweepTiming(
        4_000_000,
        row_model="grouped",
        row_group_size=2,
        row_interval_ns=6_000_000,
        row_direction=-1,
    )
    profile = profile_for(root, timing=timing, flips=(True, True))
    rejected = tmp_path / "raw-grouped"
    with pytest.raises(ValueError, match="Nonaffine"):
        export_slab(
            root,
            rejected,
            profile=profile,
            format="n5" if format == "n5" else "bdv",
            mode="raw",
        )
    assert not rejected.exists()
    output = tmp_path / format
    result = export_slab(
        root, output, profile=profile, format=format, spacing_xyz_um=(0.25, 0.5, 0.25)
    )
    assert result.complete
    metadata = output_plan(output, format)
    assert metadata["volumes"][0]["transform"]["affine_xyz_from_zyx"] is None
    pixels, valid = read_output(output, format, 0)
    assert_analytic_ramp(
        pixels,
        valid,
        metadata["volumes"][0]["grid"],
        plan.sweeps[0],
        profile.calibration_for(plan.sweeps[0]),
    )


def test_profile_round_trip_freezes_bindings_and_auto_uses_confirmed_timing(tmp_path):
    root, plan = acquire(tmp_path)
    with open_saved_slab(root) as source:
        profile = synthetic_reconstruction_profile(source)
        assert profile.source_manifest_identity == source.manifest.identity_hash
    timing = profile.calibration_for(plan.sweeps[0]).timing
    assert timing.provenance == "synthetic" and timing.exposure_ns == 4_000_000
    assert timing.row_model == "linear" and timing.row_interval_ns == 2_000_000
    assert (
        ReconstructionProfile.from_dict(json.loads(json.dumps(profile.to_dict())))
        == profile
    )
    detached = profile.to_dict()
    detached["bindings"][0]["calibration"]["timing"]["exposure_ns"] = 1
    assert timing.exposure_ns == 4_000_000
    result = export_slab(root, tmp_path / "auto", spacing_xyz_um=(1, 1, 1))
    assert result.complete
    assert output_plan(tmp_path / "auto", "zarr")["profile"] == profile.to_dict()


def test_unconfirmed_source_requires_profile_but_explicit_assumptions_are_recorded(
    tmp_path,
):
    root, _ = acquire(tmp_path, confirmed=False)
    output = tmp_path / "explicit"
    with pytest.raises(ValueError, match="explicit reconstruction profile"):
        export_slab(root, output, spacing_xyz_um=(1, 1, 1))
    assert not output.exists()
    profile = profile_for(root)
    assert export_slab(root, output, profile=profile, spacing_xyz_um=(1, 1, 1)).complete
    persisted = output_plan(output, "zarr")["profile"]
    assert persisted["bindings"][0]["calibration"]["timing"]["provenance"] == "assumed"
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize(
    "fault", ["identity", "missing_binding", "extra_binding", "non_affine"]
)
def test_incompatible_profile_fails_before_creating_output(tmp_path, fault):
    root, _ = acquire(tmp_path, plan=make_slab(channels=("green", "red")))
    profile = profile_for(root)
    if fault == "identity":
        profile = replace(profile, source_manifest_identity="0" * 64)
    elif fault == "missing_binding":
        profile = replace(profile, bindings=profile.bindings[:1])
    elif fault == "extra_binding":
        profile = replace(
            profile,
            bindings=(
                *profile.bindings,
                replace(profile.bindings[0], channel_id="blue"),
            ),
        )
    else:
        profile = replace(
            profile,
            bindings=tuple(
                replace(
                    binding,
                    calibration=replace(
                        binding.calibration, motion_quality="non_affine"
                    ),
                )
                for binding in profile.bindings
            ),
        )
    output = tmp_path / "rejected"
    with pytest.raises(ValueError):
        export_slab(root, output, profile=profile, spacing_xyz_um=(1, 1, 1))
    assert not output.exists() and not (root / ".slab-owner").exists()


@pytest.mark.parametrize(
    "fault",
    [
        "version",
        "bool_version",
        "unknown",
        "duplicate",
        "bad_identity",
        "missing_calibration",
    ],
)
def test_strict_profile_serialization_rejects_ambiguous_configuration(tmp_path, fault):
    root, _ = acquire(tmp_path)
    value = profile_for(root).to_dict()
    if fault == "version":
        value["schema_version"] = 2
    elif fault == "bool_version":
        value["schema_version"] = True
    elif fault == "unknown":
        value["guess_timing"] = True
    elif fault == "duplicate":
        value["bindings"] *= 2
    elif fault == "bad_identity":
        value["source_manifest_identity"] = "not-an-identity"
    else:
        del value["bindings"][0]["calibration"]
    with pytest.raises((ValueError, TypeError)):
        ReconstructionProfile.from_dict(value)


@pytest.mark.parametrize("format", ["zarr", "bdv"])
def test_explicit_incomplete_skip_retains_missing_coverage_in_output(tmp_path, format):
    root, plan = acquire(tmp_path, plan=make_slab(multi=True), stop_after_sweep=True)
    output = tmp_path / "partial"
    with pytest.raises(ValueError, match="incomplete"):
        export_slab(root, output, format=format, spacing_xyz_um=(1, 1, 1))
    assert not output.exists()
    result = export_slab(
        root, output, format=format, spacing_xyz_um=(1, 1, 1), incomplete_policy="skip"
    )
    assert (
        result.status == "partial"
        and not result.complete
        and not result.source_complete
    )
    assert result.completed_volumes == result.planned_volumes == 1
    provenance = output_plan(output, format)["source"]
    assert not provenance["source_complete"]
    assert provenance["skipped_sweep_indices"] == list(range(1, len(plan.sweeps)))
    assert len(provenance["selected_attempts"]) == 1


@pytest.mark.parametrize(
    "settings",
    [
        {"max_output_bytes": 1},
        {"max_output_bytes": True},
        {"options": ResamplingOptions(max_output_voxels=1)},
        {"spacing_xyz_um": None},
        {"spacing_xyz_um": (0, 1, 1)},
        {"mode": "raw"},
        {"format": "unknown"},
        {"profile": False},
        {"profile": {}},
        {"options": False},
        {"options": {}},
        {"cancelled": False},
        {"progress": False},
    ],
)
def test_invalid_or_excessive_output_is_rejected_before_creation(tmp_path, settings):
    root, _ = acquire(tmp_path)
    output = tmp_path / "rejected"
    kwargs: dict[str, Any] = {"spacing_xyz_um": (1, 1, 1), **settings}
    with pytest.raises((ValueError, TypeError)):
        export_slab(root, output, **kwargs)
    assert not output.exists() and not (root / ".slab-owner").exists()


def test_outputs_are_disjoint_and_existing_files_are_never_overwritten(tmp_path):
    root, _ = acquire(tmp_path)
    before = snapshot(root)
    with pytest.raises(ValueError, match="disjoint"):
        export_slab(root, root / "export", spacing_xyz_um=(1, 1, 1))
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "keep").write_text("unrelated data")
    with pytest.raises(FileExistsError):
        export_slab(root, existing, spacing_xyz_um=(1, 1, 1))
    assert (existing / "keep").read_text() == "unrelated data"
    assert snapshot(root) == before


@pytest.mark.parametrize("format", ["zarr", "bdv"])
def test_cancellation_between_chunks_preserves_incomplete_state_and_releases_source(
    tmp_path, format
):
    root, _ = acquire(tmp_path)
    output = tmp_path / "cancelled"
    stop = False

    def progress(value):
        nonlocal stop
        stop = stop or value.get("written_chunks", 0) >= 1

    result = export_slab(
        root,
        output,
        format=format,
        spacing_xyz_um=(0.5, 0.5, 0.5),
        options=ResamplingOptions(chunk_shape_zyx=(1, 2, 3)),
        cancelled=lambda: stop,
        progress=progress,
    )
    assert result.status == "cancelled" and not result.complete
    assert result.completed_volumes == 0
    assert not (root / ".slab-owner").exists()
    if format == "zarr":
        persisted = json.loads((output / "reconstruction_result.json").read_text())
        assert (
            persisted["status"] == "cancelled" and persisted["completed_volumes"] == 0
        )
        group = zarr.open_group(str(output / "sweep-000000.zarr"), mode="r")
        assert not group.attrs["navigate"]["complete"]
    else:
        persisted = json.loads((output / "export_manifest.json").read_text())
        assert persisted["state"] == "cancelled"
        assert not (output / "dataset.xml").exists()
        assert (output / "data.h5.partial").exists()


@pytest.mark.parametrize("format", ["zarr", "bdv"])
def test_progress_observer_failure_cannot_corrupt_export(tmp_path, format):
    root, _ = acquire(tmp_path)

    def failed_observer(_value):
        raise RuntimeError("GUI observer is unavailable")

    result = export_slab(
        root,
        tmp_path / format,
        format=format,
        spacing_xyz_um=(1, 1, 1),
        progress=failed_observer,
    )
    assert result.complete


@pytest.mark.parametrize("format", ["zarr", "n5"])
def test_cli_reads_profile_and_reports_success_then_existing_output_failure(
    tmp_path, capsys, format
):
    root, _ = acquire(tmp_path, confirmed=False)
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps(profile_for(root).to_dict()))
    args = [
        str(root),
        str(tmp_path / "cli"),
        "--spacing-xyz",
        "1",
        "1",
        "1",
        "--profile",
        str(profile_path),
        "--format",
        format,
    ]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "complete"
    assert main(args) == 1
    value = json.loads(capsys.readouterr().out)
    assert value["status"] == "failed" and "exists" in value["error"]


def test_cli_output_voxel_budget_prevents_accidental_large_export(tmp_path, capsys):
    root, _ = acquire(tmp_path)
    output = tmp_path / "too-large"
    assert (
        main(
            [
                str(root),
                str(output),
                "--spacing-xyz",
                "1",
                "1",
                "1",
                "--max-volume-voxels",
                "1",
            ]
        )
        == 1
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "failed" and "voxel limit" in result["error"]
    assert not output.exists()


def test_cli_partial_export_is_distinct_from_failed_or_cancelled(
    tmp_path, capsys, monkeypatch
):
    root, _ = acquire(tmp_path, plan=make_slab(multi=True), stop_after_sweep=True)
    assert (
        main(
            [
                str(root),
                str(tmp_path / "partial"),
                "--spacing-xyz",
                "1",
                "1",
                "1",
                "--incomplete",
                "skip",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "partial"

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(slab_export, "export_slab", interrupt)
    assert main([str(root), str(tmp_path / "interrupt")]) == 130
    assert json.loads(capsys.readouterr().out)["status"] == "cancelled"
