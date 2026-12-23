# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Synthetic camera-path qualification from preview through saved viewer projects."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import pytest

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_export import synthetic_reconstruction_profile
from navigate.model.slab_manifest import (
    load_slab_manifest,
    plan_from_dict,
    plan_to_dict,
)
from navigate.model.slab_neuroglancer import start_viewer
from navigate.model.slab_profiles import default_reconstruction_profile
from navigate.model.slab_reader import open_saved_slab
from navigate.tools.simulate_dual_slab import example_settings
from navigate.tools.slab_geometry import plan_sweep_groups
from navigate.tools.slab_reconstruction import SweepTransform
from test.model.test_synthetic_slab_acquisition import read_attempt


def _run(settings):
    service = SlabAcquisitionService()
    preview = service.preview(settings)["preview"]
    assert preview["simulation"] and preview["execution_allowed"]
    assert preview["pass_count"] == 4
    assert preview["simultaneous_group_count"] == 0
    assert len(preview["height_positions_um"]) == len(preview["slow_positions_um"]) == 2
    assert not Path(settings["output_directory"]).exists()
    frozen = preview["normalized_settings"]
    # Previewing again must not apply the inter-camera delay a second time.
    assert service.preview(frozen)["preview"]["normalized_settings"] == frozen
    service.start(frozen)
    assert service.join(30)
    result = service.status()
    assert result["status"] == "complete" and result["cleanup_safe"], result
    assert result["visualization_status"] == "complete", result
    assert result["bigstitcher_status"] == "complete", result
    return preview


@pytest.mark.parametrize("direction", (1, -1))
def test_interleaved_saved_timing_and_both_viewer_transforms(tmp_path, direction):
    root = tmp_path / "pair"
    settings = example_settings(root, direction=direction)
    settings["request"]["padding_frames"] = 1
    preview = _run(settings)
    assert preview["interleaved_pass_count"] == 4
    report = preview["camera_schedule"]
    assert report["aggregate_hz"] == pytest.approx(75)
    assert report["per_camera_hz"] == pytest.approx(37.5)
    assert report["paths"][1]["first_group_relative_motion_um"][
        str(direction)
    ] == pytest.approx(direction * 0.7)
    output = root / "visualization"
    ng = json.loads((output / "neuroglancer/sources.json").read_bytes())
    bdv = ElementTree.parse(output / "bigstitcher/dataset.xml")
    affines = bdv.findall(".//ViewRegistration/ViewTransform/affine")
    assert len(affines) == len(ng["sources"]) == 8
    with open_saved_slab(root) as saved:
        manifest = saved.manifest
        plan = manifest.plan
        assert plan_from_dict(json.loads(json.dumps(plan_to_dict(plan)))) == plan
        assert manifest.requested_context["path_mode"] == "interleaved"
        exact = synthetic_reconstruction_profile(saved)
        viewer, warnings = default_reconstruction_profile(saved)
        assert all("1800 ns" in warning for warning in warnings) and len(warnings) == 2
        assert set(warnings).issubset(ng["warnings"])
        by_view = dict(plan.view_timings)
        assert by_view["quest"].trigger_delay_ns == 10_000
        assert by_view["quest_b"].trigger_delay_ns == 13_343_333
        for i, raw in enumerate(saved.sweeps):
            s = raw.sweep
            count = s.frame_count
            assert raw.attempt.sweep_index == i
            stats = raw.attempt.result.reconciliation
            assert (
                stats.position_events
                == stats.frame_launches
                == stats.exposure_events
                == count
            )
            assert (
                stats.camera_frames
                == stats.received_frames
                == stats.written_frames
                == count
            )
            pixels, valid = raw.read_region(tuple(slice(0, n) for n in raw.shape_zyx))
            assert valid.all() and np.ptp(pixels) > 0
            timing = by_view[s.view.view_id]
            assert timing == exact.calibration_for(s).timing
            assert timing.row_model == "grouped"
            transform = SweepTransform(s, exact.calibration_for(s))
            linear = SweepTransform(s, viewer.calibration_for(s))
            # Both packages must locate the same retained voxel after crop,
            # half-pixel conversion, rolling timing, scan sign and arm shear.
            g = np.asarray(ng["sources"][i]["matrix"])
            b = np.fromstring(affines[i].text, sep=" ").reshape(3, 4)
            for row in (0, 1, 46, 47):
                point = [1, row, 12]
                expected = s.image_point(*point)
                offset = timing.trigger_delay_ns + 28_800 + 500_000 + (row // 2) * 7200
                expected = np.asarray(expected) + [
                    direction * 52.5 * offset * 1e-9,
                    0,
                    0,
                ]
                np.testing.assert_allclose(
                    transform.map_points(point), expected, atol=1e-11
                )
                world = linear.map_points(point)
                np.testing.assert_allclose(
                    g @ [0.5, row + 0.5, 12.5, 1], world, atol=1e-11
                )
                np.testing.assert_allclose(b @ [12, row, 0, 1], world, atol=1e-11)
                np.testing.assert_allclose(
                    world, expected, rtol=0, atol=52.5 * 1800e-9 + 1e-11
                )
        for left, right in plan_sweep_groups(plan):
            a, b = plan.sweeps[left], plan.sweeps[right]
            assert a.fast_start_um == b.fast_start_um
            assert a.view.row_vector_um[0] < 0 < b.view.row_vector_um[0]
            records = [
                read_attempt(saved.sweeps[i].attempt.result)[0] for i in (left, right)
            ]
            for (record_a, _), (record_b, _) in zip(*records):
                # Both indexed records keep the encoder origin. Exposure time
                # carries the phase, applied exactly once by reconstruction.
                assert (
                    record_a["planned_position_um"] == record_b["planned_position_um"]
                )
                t_a = record_a["receipt"]["timestamp"]["value_ns"]
                t_b = record_b["receipt"]["timestamp"]["value_ns"]
                assert t_b - t_a == 13_333_333
            centers = [
                SweepTransform(s, exact.calibration_for(s)).map_points([1, 23.5, 31.5])
                for s in (a, b)
            ]
            np.testing.assert_allclose(
                centers[1] - centers[0], [direction * 0.7, 0, 0], atol=2e-8
            )
    server = start_viewer(root, open_browser=False)
    server.close()
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("mode,view", [("path_a", "quest"), ("path_b", "quest_b")])
def test_single_path_writes_only_its_own_stream_without_partner_phase(
    tmp_path, mode, view
):
    root = tmp_path / mode
    settings = example_settings(root, mode, 25)
    preview = _run(settings)
    assert preview["interleaved_pass_count"] == 0
    assert preview["camera_schedule"]["aggregate_hz"] == pytest.approx(25)
    manifest = load_slab_manifest(root)
    assert len(manifest.plan.sweeps) == len(manifest.attempts) == 4
    assert manifest.plan.request.view_ids == (view,)
    assert dict(manifest.plan.view_timings)[view].trigger_delay_ns == 10_000
    serial = settings["instrument"]["paths"][mode]["camera"]["serial_number"]
    assert {a.stream.camera_id for a in manifest.attempts} == {serial}
    assert {s.view.view_id for s in manifest.plan.sweeps} == {view}
    with open_saved_slab(root) as saved:
        context = manifest.confirmed_context
        binding = context["synthetic_view_configs"][view]
        binding["timing"]["trigger_delay_ns"] += 1
        inconsistent = replace(
            saved,
            manifest=replace(manifest, confirmed_context_json=json.dumps(context)),
        )
        with pytest.raises(ValueError, match="timing differs"):
            synthetic_reconstruction_profile(inconsistent)


def test_reversed_order_asymmetric_calibration_normal_pitch_and_serpentine(tmp_path):
    request = example_settings(tmp_path / "pair")
    request["request"].update(
        spacing_mode="normal",
        spacing_view="quest",
        spacing_um=1.4 / np.sqrt(2),
        traversal="serpentine",
    )
    request["optical_geometry"]["views"][1]["angle_xz_deg"] = 39.0
    profile = request.pop("instrument")
    profile["interleaving"].update(order=["path_b", "path_a"], phase_fraction=0.25)
    profile["paths"]["path_a"]["timing"]["trigger_latency_ns"] += 200_000
    service = SlabAcquisitionService(
        instrument_configuration=lambda: {"profile": profile}
    )
    preview = service.preview(request)["preview"]
    paths = preview["camera_schedule"]["paths"]
    assert [p["view_id"] for p in paths] == ["quest_b", "quest"]
    assert paths[1]["first_group_relative_motion_um"] == pytest.approx(
        {"1": 0.3605, "-1": -0.3605}
    )
    assert preview["sampling"]["mechanical_spacing_um"] == pytest.approx(1.4)
    normal = dict(preview["sampling"]["normal_spacings_um"])
    assert normal["quest_b"] == pytest.approx(1.4 * np.sin(np.deg2rad(39)))
    assert normal["quest"] == pytest.approx(1.4 / np.sqrt(2))
    frozen = preview["normalized_settings"]
    frozen["instrument"]["interleaving"]["phase_fraction"] = 0.5
    with pytest.raises(ValueError, match="changed"):
        service.start(frozen)


@pytest.mark.parametrize("phase", [0.05, 0.94])
def test_guard_includes_rolling_tail_and_wraparound(tmp_path, phase):
    settings = example_settings(tmp_path / "invalid")
    settings["instrument"]["interleaving"]["phase_fraction"] = phase
    with pytest.raises(ValueError, match="guard"):
        SlabAcquisitionService().preview(settings)
    assert not (tmp_path / "invalid").exists()


def test_guard_must_fit_even_shorter_fractional_clock_ticks(tmp_path):
    settings = example_settings(tmp_path / "invalid")
    interleaving = settings["instrument"]["interleaving"]
    interleaving.update(phase_fraction=0.6, guard_ns=9_501_067)
    with pytest.raises(ValueError, match="guard"):
        SlabAcquisitionService().preview(settings)
    interleaving["guard_ns"] -= 1
    assert SlabAcquisitionService().preview(settings)["preview"]["execution_allowed"]


def test_missing_camera_calibration_does_not_fall_back_to_first_view(tmp_path):
    settings = example_settings(tmp_path / "invalid")
    settings["calibration"]["views"].pop()
    settings["optical_geometry"]["views"].pop()
    with pytest.raises(ValueError, match="not calibrated: quest_b"):
        SlabAcquisitionService().preview(settings)
    settings["path_mode"] = "path_a"
    assert SlabAcquisitionService().preview(settings)["preview"]["execution_allowed"]


def test_full_size_pair_fits_preflight_without_allocating_images(tmp_path):
    settings = example_settings(tmp_path / "large")
    for path in settings["instrument"]["paths"].values():
        path["camera"]["shape"] = [2304, 4096]
    for key in ("calibration", "optical_geometry"):
        for view in settings[key]["views"]:
            view["shape"] = [2304, 4096]
    preview = SlabAcquisitionService().preview(settings)["preview"]
    assert preview["execution_allowed"]
    assert preview["total_bytes"] == 2304 * 4096 * 2 * preview["total_frames"]
    assert not (tmp_path / "large").exists()


def test_interrupted_pair_restarts_together_and_frozen_phase_cannot_change(tmp_path):
    root = tmp_path / "restart"
    settings = example_settings(root, rate_hz=10)

    def stop_on_first_frame(event):
        if event["status"] == "progress" and event["saved_frames"]:
            service.cancel()

    service = SlabAcquisitionService(emit=stop_on_first_frame)
    frozen = service.preview(settings)["preview"]["normalized_settings"]
    service.start(frozen)
    assert service.join(30)
    assert service.status()["status"] == "cancelled"
    first = load_slab_manifest(root)
    assert len(first.attempts) == 2
    settings["resume"] = True
    settings["instrument"]["interleaving"]["phase_fraction"] = 0.4
    service = SlabAcquisitionService()
    with pytest.raises(ValueError, match="Resume geometry differs"):
        service.preview(settings)
    settings["instrument"]["interleaving"]["phase_fraction"] = 0.5
    service.start(service.preview(settings)["preview"]["normalized_settings"])
    assert service.join(30)
    assert service.status()["status"] == "complete", service.status()
    last = load_slab_manifest(root)
    assert last.identity_hash == first.identity_hash
    for attempt in first.attempts:
        history = [x for x in last.attempts if x.sweep_index == attempt.sweep_index]
        assert [item.stream.attempt_id for item in history] == [0, 1]
        assert history[-1].execution_complete


@pytest.mark.parametrize(
    "change,message",
    [
        (lambda s: s.pop("path_mode"), "path_mode"),
        (lambda s: s.update(backend="physical"), "synthetic only"),
        (lambda s: s["request"].update(view_ids=["quest"]), "conflict"),
        (lambda s: s["request"].update(timing_mode="cyclic"), "encoder"),
        (lambda s: s["request"].update(frame_rate_hz=75), "operating point"),
        (
            lambda s: s["instrument"]["stage"].update(encoder_counts_per_mm=90000),
            "encoder step",
        ),
        (
            lambda s: s["optical_geometry"]["views"][1].update(camera_identity="PHX2"),
            "camera_identity",
        ),
        (
            lambda s: s["optical_geometry"]["views"][0].update(detection_arm="left"),
            "detection_arm",
        ),
        (
            lambda s: s["instrument"]["paths"]["path_b"]["camera"].update(
                shape=[50, 64]
            ),
            "shape",
        ),
    ],
)
def test_reject_inconsistent_path_requests_before_hardware(tmp_path, change, message):
    settings = example_settings(tmp_path / "invalid")
    settings["scope_only"] = True
    change(settings)
    service = SlabAcquisitionService(
        physical_backend_factory=lambda _: pytest.fail("unexpected physical access"),
        camera_readiness=lambda *_: pytest.fail("unexpected readback"),
    )
    with pytest.raises(ValueError, match=message):
        service.preview(settings)


def test_installed_dual_profile_rejected_before_physical_discovery(tmp_path):
    request = example_settings(tmp_path / "invalid")
    request.update(backend="physical", scope_only=True)
    request.pop("path_mode")
    profile = request.pop("instrument")
    service = SlabAcquisitionService(
        instrument_configuration=lambda: {"profile": profile, "microscope": "demo"},
        physical_backend_factory=lambda _: pytest.fail("unexpected physical access"),
    )
    with pytest.raises(ValueError, match="synthetic only"):
        service.preview(request)


def _acquire_for_export(root: Path) -> None:
    settings = example_settings(root)
    settings.update(save_neuroglancer=False, create_bigstitcher_project=False)
    service = SlabAcquisitionService()
    service.start(service.preview(settings)["preview"]["normalized_settings"])
    assert service.join(30)
    assert service.status()["status"] == "complete"


@pytest.mark.parametrize("explicit", [False, True])
def test_nominal_global_pair_reopens_with_provenance(
    tmp_path, monkeypatch, explicit
) -> None:
    from navigate.model import slab_neuroglancer as ng

    root = tmp_path / "pair"
    _acquire_for_export(root)

    def physical_snapshot(*args, **kwargs):
        saved = open_saved_slab(*args, **kwargs)
        manifest = saved.manifest
        timing = tuple(
            (
                view,
                replace(
                    t,
                    provenance="assumed",
                    row_model="global",
                    row_group_size=1,
                    row_interval_ns=0,
                ),
            )
            for view, t in manifest.plan.view_timings
        )
        return replace(
            saved,
            manifest=replace(
                manifest,
                plan=replace(manifest.plan, view_timings=timing),
                capabilities=tuple(
                    replace(c, simulation=False) for c in manifest.capabilities
                ),
            ),
        )

    monkeypatch.setattr(ng, "open_saved_slab", physical_snapshot)
    with physical_snapshot(root) as src:
        profile, warnings = default_reconstruction_profile(src)
    assert len(warnings) == 1 and "Nominal global-reset" in warnings[0]
    package = ng.export_neuroglancer(root, profile if explicit else None)
    doc = json.loads((package / "sources.json").read_bytes())
    assert doc["warnings"].count(warnings[0]) == 1
    start_viewer(package, open_browser=False).close()
    assert not (root / ".slab-owner").exists()


def test_measured_camera_timing_override_is_bound_and_auditable(tmp_path) -> None:
    from navigate.model.slab_bdv_project import export_bigstitcher_project
    from navigate.model.slab_neuroglancer import export_neuroglancer

    root = tmp_path / "pair"
    _acquire_for_export(root)
    with open_saved_slab(root) as saved:
        profile, _ = default_reconstruction_profile(saved)
        binding, other = profile.bindings
        nominal = binding.calibration.timing
        identity = saved.manifest.identity_hash

    def override(**values):
        clock = replace(
            nominal, trigger_latency_ns=nominal.trigger_latency_ns + 1200, **values
        )
        measured = replace(
            binding, calibration=replace(binding.calibration, timing=clock)
        )
        return replace(profile, profile_id="calibrated", bindings=(measured, other))

    updated = override(provenance="measured", evidence_reference="timing-record-17")
    for export, document in (
        (export_neuroglancer, "sources.json"),
        (export_bigstitcher_project, "project.json"),
    ):
        with pytest.raises(ValueError, match="timing differs"):
            export(root, override())
        with pytest.raises(ValueError, match="another acquisition"):
            export(root, replace(updated, source_manifest_identity="b" * 64))
        path = export(root, updated)
        notes = json.loads((path / document).read_bytes())["warnings"]
        assert any(
            "timing-record-17" in n and "trigger_latency_ns 28800 → 30000" in n
            for n in notes
        )
    start_viewer(root, open_browser=False).close()
    assert load_slab_manifest(root).identity_hash == identity
