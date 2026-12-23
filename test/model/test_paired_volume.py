# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Emulate instrument endpoints only, exercising paired coordination and disk IO."""

from __future__ import annotations
from contextlib import nullcontext
from importlib.resources import files
from unittest.mock import Mock
import json

import pytest
import yaml

from navigate.config.slab_instrument import SlabInstrument
from navigate.model import physical_pair
from navigate.model.devices.daq.ni_pair import verify_pair_timing
from navigate.model.frame_pipeline import FrameReceipt, FrameBatch
from navigate.model.physical_pair import PhysicalPairBackend, MonotonicSweepClock
from navigate.model.slab_acquisition import _normalize
from navigate.model.slab_manifest import load_slab_manifest, validate_pair_resume
from navigate.model.slab_reader import open_saved_slab
from navigate.model.sweep_contract import CoordinatorOptions, SweepCapabilities
from navigate.model.sweep_coordinator import SweepCoordinator, threaded_sweep_writer
from navigate.tools.simulate_dual_slab import example_settings
from navigate.tools.slab_mirror import SlabMirror

# The cameras are emulated, but the threaded writers use real disk I/O.
# Match the physical acquisition deadlines for draining and closing writers.
DISK_OPTIONS = CoordinatorOptions(
    drain_timeout_ns=30_000_000_000,
    writer_close_timeout_s=30.0,
)


def profile():
    path = files("navigate.config").joinpath("slab_instrument_quest_pair.yml")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_pair_window_requires_both_guards():
    data = profile()
    assert data["motion"]["max_height_span_um"] == 2
    data["motion"]["max_height_span_um"] = 100
    with pytest.raises(ValueError, match="Quest pair"):
        SlabInstrument.from_dict(data).require_quest_pair()
    data["motion"]["axis_max_span_um"]["Z"] = 100
    SlabInstrument.from_dict(data).require_quest_pair()
    data["motion"].update(axis_max_span_um={"Z": 2001}, max_height_span_um=2001)
    with pytest.raises(ValueError):
        SlabInstrument.from_dict(data).require_quest_pair()


def test_every_sync_and_camera_window_is_required():
    enc = [5000, 7667, 10333, 55000, 57667, 60333]
    data = {
        k: [n + delay for n in enc]
        for k, delay in dict(enc=0, At=1, Ax=4, Ae=934, Bx=1046, Be=1976).items()
    }
    data["sync"] = [10000, 20335, 60000, 70335]
    result = verify_pair_timing(data, 6, rows=2)
    assert result["row_sync_lead_ms"] == [50, 50]
    assert len(result["encoder_intervals_ms"]) == 4
    assert min(result["gap_ab_ms"]) == 1.12
    for key, index, delta in [
        ("sync", 2, -5100),
        ("sync", 1, 50),
        ("sync", 3, -40),
        ("Be", 4, 50),
        ("enc", 2, 5000),
    ]:
        other = {k: list(v) for k, v in data.items()}
        other[key][index] += delta
        with pytest.raises(RuntimeError):
            verify_pair_timing(other, 6, rows=2)


class Camera:
    def __init__(self, adapter, spec, capacity):
        self.spec = spec
        self.backend = adapter
        self.capacity = capacity
        self._camera = self
        self.evidence = {}
        self._camera_count = 0
        self._camera_stopped = self._camera_restored = False
        self.quiet_since = None

    def arm(self):
        self._capture_started = True

    def poll(self, limit):
        session = self.backend.sessions[-1]
        start = self._camera_count
        if session.started and not session.inhibited:
            self._camera_count = min(start + limit, session.expected)
        return FrameBatch(
            tuple(
                FrameReceipt(self.spec.stream, i, i % self.capacity, i // self.capacity)
                for i in range(start, self._camera_count)
            ),
            camera_count=self._camera_count,
        )

    def copy_frame(self, receipt, target):
        assert receipt.stream == self.spec.stream
        target.fill(
            (1000 if receipt.stream.camera_id == "PHX3" else 2000)
            + receipt.camera_sequence
        )

    def stop_camera(self):
        self._camera_stopped = True

    def restore_camera(self):
        self._camera_restored = True


def bench(monkeypatch, root, native, direction):
    data = profile()
    data["motion"].update(axis_max_span_um={"Z": 50}, max_height_span_um=50)
    settings = example_settings(root, direction=direction)
    settings["instrument"]["interleaving"] = data["interleaving"]
    _, plan = _normalize(settings)
    b = object.__new__(PhysicalPairBackend)
    b.instrument = SlabInstrument.from_dict(data)
    b.paths = b.instrument.paths_for("interleaved")
    b.config = data
    b.point = data["timing"]["operating_points"][0]
    b.native_raster = native
    b.sessions = []
    b.clock = MonotonicSweepClock()
    b.suspend_polling = Mock()
    b.resume_polling = Mock()
    b.cameras = lambda: nullcontext([b, b])
    monkeypatch.setattr(physical_pair, "_Member", Camera)
    b.describe = lambda s: SweepCapabilities(
        "PHX3" if s.view.view_id == "quest" else "PHX2",
        "uint16",
        timing_modes=("encoder",),
        simulation=False,
        exposure_feedback_required=True,
    )
    b.motion_adapter = a = Mock(
        axes=("X", "Y", "Z"),
        logical=dict(fast="x", slow="y", height="z"),
        settling_time_ms=2000,
    )
    a.stage.stage_limits = True
    a.confirmed_context.return_value = {
        "height_window_um": [-10, 10],
        "axis_travel_windows_um": {"Z": [-10, 10]},
    }
    a._limits.return_value = (-100, 100)
    pos = dict(X=0, Y=0, Z=0)
    a.tiger.get_axis_position_um.side_effect = pos.get

    def create(specs, evidence):
        s = specs[0].sweep
        motion = Mock()
        motion.prepare.side_effect = lambda: pos.update(Y=s.slow_um, Z=s.height_um)
        motion.poll_idle.return_value = True
        return motion

    a.create_session.side_effect = create
    b.daq = Mock()

    def ni(program):
        task = Mock(closed=False, armed=True)

        def counts():
            n = program.frames if b.sessions[-1].started else 0
            return dict(
                sync=2 * program.rows if n else 0, enc=n, At=n, Bt=n, Ax=n, Bx=n
            )

        task.counts.side_effect = counts
        task.close.side_effect = lambda: setattr(task, "closed", True)
        return task

    b.daq.create_pair_sweep.side_effect = ni
    co = SweepCoordinator(
        b, DISK_OPTIONS, writer_factory=threaded_sweep_writer, allow_physical=True
    )
    co.preflight(plan)

    def run(**kw):
        return co.run_slab(
            plan,
            root,
            "pair",
            requested_context={"path_mode": "interleaved"},
            confirmed_context=b.confirmed_context(),
            **kw,
        )

    return b, plan, run


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("native", [False, True])
def test_grouped_disk_cancel_resume(tmp_path, monkeypatch, direction, native):
    root = tmp_path / "disk"
    b, plan, run = bench(monkeypatch, root, native, direction)

    def cancel():
        return len(b.sessions) > 1 and b.sessions[-1].started

    first = run(cancelled=cancel)
    saved = load_slab_manifest(root)
    assert first.cancelled, str(first.attempts[-1])[:1000]
    assert sum(a.execution_complete for a in saved.attempts) == (4 if native else 2)
    validate_pair_resume(saved)
    target = tmp_path / "mirror"
    mirror = SlabMirror(root, target)
    assert not mirror.step()
    assert not target.exists()
    assert len(mirror.copied) == len(saved.attempts)
    if native and direction == 1:
        with pytest.raises(ValueError, match="outside"):
            SlabMirror(root, root / "nested")
        pixel = next(
            f
            for f in (
                mirror.staging / saved.attempts[0].relative_path / "pixels"
            ).iterdir()
            if not f.name.startswith(".")
        )
        data = pixel.read_bytes()
        pixel.write_bytes(bytes(len(data)))
        with pytest.raises(ValueError, match="differs"):
            SlabMirror(root, target).step()
        pixel.write_bytes(data)
        mirror = SlabMirror(root, target)
    assert not mirror.step()
    b, plan, run = bench(monkeypatch, root, native, direction)
    b.restore_resume_windows(saved.confirmed_context)
    assert b.motion_adapter.height_window_um == (-10, 10)
    result = run(resume=True)
    assert result.complete, str(result.attempts[-1])[:1000]
    assert len(b.sessions) == (1 if native else 3)
    assert mirror.step()
    assert len(list(target.glob("hardware-evidence-*.json"))) == 2
    report = json.loads((target / "run_result.json").read_bytes())
    assert (target / report["hardware_evidence_file"]).is_file()
    with pytest.raises(FileExistsError):
        mirror.step()
    with open_saved_slab(target) as mirrored:
        assert mirrored.manifest == load_slab_manifest(root)
    with open_saved_slab(root) as slab:
        with pytest.raises(ValueError, match="already complete"):
            validate_pair_resume(slab.manifest)
        assert len(slab.sweeps) == 8
        for i, raw in enumerate(slab.sweeps):
            n = raw.sweep.frame_count
            off = raw.sweep.row_index * n if native else 0
            pixels, valid = raw.read_region(tuple(slice(0, k) for k in raw.shape_zyx))
            assert valid.all()
            assert pixels[:, 0, 0].tolist() == [
                (1000 if raw.sweep.view.view_id == "quest" else 2000) + off + j
                for j in range(n)
            ]
            path = root / raw.attempt.relative_path
            group = json.loads((path / "group.json").read_bytes())
            assert group["mode"] == ("native_interleaved" if native else "interleaved")
            assert group["trigger_offsets_ns"] == [10000, 10430000] * (
                2 if native else 1
            )


def test_timing_budget_uses_earliest_edge_and_separate_busy_times(tmp_path):
    from navigate.model.slab_interleaving import timing_report

    settings = example_settings(tmp_path)
    cfg = settings["instrument"]
    point = cfg["timing"]["operating_points"][-1]
    point.update(
        phase_fraction=0.375,
        minimum_period_ns=21_000_000,
        path_a_active_ns=8_000_000,
        path_b_active_ns=9_000_000,
    )
    _, plan = _normalize(settings)
    schedule = timing_report(plan, "interleaved", SlabInstrument.from_dict(cfg))
    a, b = schedule["paths"]
    assert schedule["minimum_period_ns"] == 21_000_000
    assert b["timing"]["trigger_delay_ns"] == 10_010_000
    assert a["planned_clearance_ns"] + b["planned_clearance_ns"] == 4_000_000
    assert b["first_group_relative_motion_um"]["1"] == pytest.approx(0.525)
    point["path_b_active_ns"] = 10_500_000
    with pytest.raises(ValueError, match="guard"):
        _normalize(settings)
    point["minimum_period_ns"] = 30_000_000
    with pytest.raises(ValueError, match="Minimum period"):
        _normalize(settings)


@pytest.mark.parametrize("fault", ["limits", "start", "window", "identity"])
def test_pair_resume_refuses_bad_start_before_task_creation(
    tmp_path, monkeypatch, fault
):
    b, plan, _ = bench(monkeypatch, tmp_path, True, 1)
    context = b.confirmed_context()
    if fault == "limits":
        b.motion_adapter.stage.stage_limits = False
    elif fault == "start":
        b.motion_adapter.tiger.get_axis_position_um.side_effect = lambda axis: 101
    elif fault == "window":
        context["height_window_um"] = [-100, 100]
    else:
        context["instrument_fingerprint"] = "other"
    with pytest.raises(ValueError):
        b.restore_resume_windows(context)
        b.preflight(plan)
    b.daq.create_pair_sweep.assert_not_called()


@pytest.mark.parametrize("direction", [-1, 1])
def test_service_pair_native_preview_and_limits(tmp_path, monkeypatch, direction):
    """Check physical GUI planning with full Quest dimensions and no device writes."""
    from navigate.model.slab_acquisition import SlabAcquisitionService

    b, _, _ = bench(monkeypatch, tmp_path, True, direction)
    b.describe = PhysicalPairBackend.describe.__get__(b)
    b.point = b.config["timing"]["operating_points"][0]
    b.motion_adapter._limits.return_value = (-2000, 2000)
    settings = example_settings(tmp_path / "physical", direction=direction)
    del settings["instrument"]
    settings.update(
        backend="physical",
        settling_time_ms=2000,
        scope_only=True,
        native_sync_confirmed=True,
        scan_execution="native",
        height_mode="list",
    )
    settings["request"].update(
        bounds=dict(lower=[-7, -600, -1], upper=[7, 600, 1]),
        height_positions_um=[0, 10],
    )
    for view, optics, path in zip(
        settings["calibration"]["views"], settings["optical_geometry"]["views"], b.paths
    ):
        view["shape"] = optics["shape"] = path["camera"]["shape"]
        optics["camera_identity"] = path["camera"]["serial_number"]
    service = SlabAcquisitionService(
        physical_backend_factory=lambda settings: b,
        instrument_configuration=lambda: dict(
            microscope="bench",
            pair_profile=b.config,
            bindings={
                "stage": {
                    axis + "_" + side: limit
                    for axis in "xyz"
                    for side, limit in (("min", -2000), ("max", 2000))
                }
            },
        ),
    )
    preview = service.preview(settings)["preview"]
    assert preview["native_raster_execution_enabled"]
    assert preview["pass_count"] == 2 and preview["sweep_count"] == 8
    assert preview["camera_schedule"]["minimum_period_ns"] == 20_840_000
    assert [p["planned_clearance_ns"] for p in preview["camera_schedule"]["paths"]] == [
        1_120_000
    ] * 2
    assert set(b.transition_axes) == {"Y", "Z"}
    assert not b.sessions and not (tmp_path / "physical").exists()
    b.motion_adapter.stage.stage_limits = False
    with pytest.raises(ValueError, match="stage limits"):
        service.preview(settings)


def test_native_lost_camera_receipt_invalidates_entire_batch(monkeypatch, tmp_path):
    """An intact aggregate count cannot conceal a missing B frame at row change."""
    from dataclasses import replace

    root = tmp_path / "fault"
    b, _, run = bench(monkeypatch, root, True, -1)
    original = Camera.poll

    def drop(self, limit):
        batch = original(self, limit)
        if self.spec.stream.camera_id == "PHX2":
            return replace(
                batch,
                receipts=tuple(
                    r
                    for r in batch.receipts
                    if r.camera_sequence != self.spec.sweep.frame_count
                ),
            )
        return batch

    monkeypatch.setattr(Camera, "poll", drop)
    result = run()
    assert not result.complete and len(b.sessions) == 1
    saved = load_slab_manifest(root)
    assert len(saved.attempts) == 4 and not any(
        a.execution_complete for a in saved.attempts
    )
    assert b.sessions[0].restored
    b.sessions[0].motion.finalize_position.assert_not_called()
    validate_pair_resume(saved)
    unresolved = replace(
        saved.attempts[0],
        result=replace(saved.attempts[0].result, cleanup_errors=("stop_camera",)),
    )
    with pytest.raises(ValueError, match="unresolved"):
        validate_pair_resume(replace(saved, attempts=(unresolved, *saved.attempts[1:])))


def test_second_sync_gets_its_own_startup_timer(monkeypatch):
    """A skipped polling interval cannot charge the previous row to the next."""
    s = object.__new__(physical_pair.PairSession)
    s._waiting_for_encoder_since = None
    s.frames_per_row = 10
    s.ni = Mock()
    s.evidence = {}
    times = iter((0, 3, 3.2))
    monkeypatch.setattr(physical_pair, "time", Mock(monotonic=lambda: next(times)))
    s._check_encoder_start(dict(sync=1, enc=0))
    waiting = dict(sync=3, enc=10)
    assert s._check_encoder_start(waiting) == waiting
    s.ni.counts.assert_not_called()
    s.ni.counts.return_value = waiting
    with pytest.raises(RuntimeError, match="first encoder"):
        s._check_encoder_start(waiting)


@pytest.mark.parametrize("mode", ["interleaved", "path_a", "path_b"])
@pytest.mark.parametrize("compressed", [False, True])
def test_long_independent_pair_timeout_includes_retrace(
    monkeypatch, tmp_path, mode: str, compressed: bool
) -> None:
    """The controller returns after SYNC, long before the DAQ can be released."""
    from navigate.model.slab_acquisition import SlabAcquisitionService

    backend, _, _ = bench(monkeypatch, tmp_path, False, -1)
    settings = example_settings(tmp_path, mode=mode, direction=-1)
    settings["calibration"]["axes"][0]["limits_um"] = [-30000, 30000]
    settings["request"]["bounds"].update(lower=[-24560, -5, -1], upper=[24560, 5, 1])
    settings["instrument"]["motion"]["max_frames"] = 36000
    _, plan = _normalize(settings)
    service = SlabAcquisitionService(
        physical_backend_factory=lambda s: backend,
        instrument_configuration=lambda: dict(
            microscope="bench", pair_profile=backend.config
        ),
    )
    _, coordinator = service._execution(
        plan,
        dict(
            backend="physical",
            path_mode=mode,
            scope_only=True,
            resume=False,
            instrument_microscope="bench",
            instrument=backend.config,
            settling_time_ms=2000,
            **({"compress_pixels": True} if compressed else {}),
        ),
    )
    assert plan.sweeps[0].frame_count > 35000
    assert coordinator.options.sweep_timeout_ns > 1800e9
    assert coordinator.options.drain_timeout_ns == 30e9
    options = coordinator.options
    assert options.compress_pixels is compressed
    if compressed and mode == "interleaved":
        assert (options.ring_capacity, options.pool_capacity) == (32, 64)
        assert options.max_buffer_bytes == 4 * 1024**3
        assert options.max_batch_frames == 4
    else:
        assert options.ring_capacity == (16 if mode == "interleaved" else 32)
        assert options.pool_capacity == (10 if mode == "interleaved" else 16)
        assert options.max_buffer_bytes == 1024**3
    assert options.writer_capacity == options.pool_capacity


@pytest.mark.parametrize("arm", ["A", "B"])
@pytest.mark.parametrize("native", [False, True])
def test_solo_acquires_only_requested_stream(tmp_path, monkeypatch, native, arm):
    root = tmp_path / "solo"
    mode = "path_" + arm.lower()
    b, _, _ = bench(monkeypatch, root, native, -1)
    b.path_mode = mode
    b.paths = b.instrument.paths_for(mode)
    b.cameras = lambda: nullcontext([b])
    settings = example_settings(root, mode=mode, direction=-1)
    settings["request"]["height_positions_um"] = [0]
    _, plan = _normalize(settings)

    def ni(program):
        assert program.path_mode == mode
        assert program.delays_ns == (10000,)
        task = Mock(closed=False, armed=True)
        task.counts.side_effect = lambda: (
            program.expected_counts()
            if b.sessions[-1].started
            else {k: 0 for k in program.expected_counts()}
        )
        task.close.side_effect = lambda: setattr(task, "closed", True)
        return task

    b.daq.create_pair_sweep.side_effect = ni
    co = SweepCoordinator(
        b, DISK_OPTIONS, writer_factory=threaded_sweep_writer, allow_physical=True
    )
    co.preflight(plan)
    result = co.run_slab(
        plan,
        root,
        "solo",
        requested_context={"path_mode": mode},
        confirmed_context=b.confirmed_context(),
    )
    assert result.complete, result
    serial = "PHX3" if arm == "A" else "PHX2"
    assert all(set(session.evidence["cameras"]) == {serial} for session in b.sessions)
    with open_saved_slab(root) as saved:
        assert len(saved.sweeps) == len(plan.sweeps)
        for raw in saved.sweeps:
            assert raw.attempt.stream.camera_id == serial
            assert raw.sweep.view.view_id == b.paths[0]["view_id"]
            n = raw.sweep.frame_count
            off = raw.sweep.row_index * n if native else 0
            image, valid = raw.read_region((slice(0, n), slice(0, 2), slice(0, 2)))
            assert valid.all()
            assert image[:, 0, 0].tolist() == [
                (1000 if arm == "A" else 2000) + off + i for i in range(n)
            ]
