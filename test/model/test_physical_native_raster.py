"""Native receiver/disk integration with emulated devices, never physical motion."""

from test.model.slab_instrument_helpers import instrument, inventory, configured_service
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from navigate.model.devices.APIs.asi.native_raster import native_execution_groups
from navigate.model.devices.daq.ni_native_raster import NativeLineBoundaries
from navigate.model.frame_pipeline import (
    FrameBatch,
    FrameReceipt,
    FrameIssue,
    OwnedFramePool,
)
from navigate.model.physical_native_raster import (
    PhysicalNativeRasterBackend,
    PhysicalNativeRasterSession,
)
from navigate.model.physical_sweep import PhysicalEncoderSession, MonotonicSweepClock
from navigate.model.slab_manifest import load_slab_manifest
from navigate.model.sweep_contract import (
    CoordinatorOptions,
    SweepCapabilities,
    SweepObservation,
    WriterProgress,
)
from navigate.model.sweep_coordinator import SweepCoordinator, threaded_sweep_writer
from test.model.test_synthetic_slab_acquisition import make_slab, read_attempt
from test.model.test_physical_sweep import setup as physical_setup


def emulated_backend(monkeypatch, *, bad_boundary=False, cadence_ns=None):
    """Replace device operations while retaining real row demultiplexing/copy APIs."""
    caps = SweepCapabilities(
        "emulated-quest", "uint16", simulation=False, exposure_feedback_required=True
    )
    backend = SimpleNamespace(
        native_raster=True,
        clock=MonotonicSweepClock(),
        sessions=[],
        preflight=lambda plan: None,
        describe=lambda sweep: caps,
        execution_groups=native_execution_groups,
        program=lambda frames: instrument().program(frames, native=True),
        motion_adapter=SimpleNamespace(create_session=lambda *args: MagicMock()),
        camera_adapter=SimpleNamespace(create_capture=lambda *args: MagicMock()),
    )

    def create(specs, ring):
        session = PhysicalNativeRasterSession(backend, specs, ring)
        session.trace = []
        session.cursor = 0
        session.started_ns = backend.clock.now_ns
        session.ni = SimpleNamespace(
            boundaries=NativeLineBoundaries(len(specs), specs[0].sweep.frame_count)
        )
        n = specs[0].sweep.frame_count
        for row in range(len(specs)):
            session.ni.boundaries.observe(True, (row * n,) * 3, row * 100 + 1)
            session.ni.boundaries.observe(False, ((row + 1) * n,) * 3, row * 100 + 99)
        session.ni.boundaries.finish((len(specs) * n,) * 3)
        for name in (
            "prepare",
            "arm_camera",
            "arm_daq",
            "arm_receiver",
            "start_scan",
            "inhibit_outputs",
            "stop_stage",
            "stop_camera",
            "restore_camera",
            "restore_stage",
            "restore_daq",
            "restore_polling",
        ):
            setattr(session, name, lambda *a, event=name: session.trace.append(event))
        session.is_ready = lambda: True

        def restored():
            session.trace.append("restore_polling")
            session.restored = True

        session.restore_polling = restored
        session.finalize_position = lambda **kw: session.trace.append(
            ("return", kw["success"])
        )
        backend.sessions.append(session)
        return session

    def collect(self, max_frames):
        end = min(self.frame_count, self.cursor + max_frames)
        produced = (
            min(self.frame_count, (self.clock.now_ns - self.started_ns) // cadence_ns)
            if cadence_ns is not None
            else end
        )
        issues = (
            (FrameIssue("ring_overwrite", "Emulated camera ring was overwritten"),)
            if cadence_ns is not None and produced - self.cursor > self.ring_capacity
            else ()
        )
        end = min(end, produced)
        receipts = tuple(
            FrameReceipt(
                self.spec.stream, k, k % self.ring_capacity, k // self.ring_capacity
            )
            for k in range(self.cursor, end)
        )
        self.cursor = end
        if bad_boundary and end == self.frame_count:
            raise RuntimeError("Missing native row SYNC")
        return SweepObservation(
            FrameBatch(receipts, issues, camera_count=produced),
            produced,
            produced,
            produced,
            produced == self.frame_count,
            produced == self.frame_count,
            produced == self.frame_count,
            exposure_events=produced,
        )

    def copy(self, receipt, target):
        self.trace.append(("copy", receipt.camera_sequence))
        target[:] = receipt.camera_sequence

    monkeypatch.setattr(PhysicalEncoderSession, "collect_status", collect)
    monkeypatch.setattr(PhysicalEncoderSession, "copy_frame", copy)
    backend.create_group_session = create
    return backend


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize(
    "stall_ns, complete, cancel",
    [
        (1_100_000_000, True, False),
        (5_000_000_000, False, False),
        (1_100_000_000, False, True),
    ],
)
def test_eight_native_rows_share_bounded_buffers_during_disk_stall(
    tmp_path, monkeypatch, direction, stall_ns, complete, cancel
):
    from navigate.model.sweep_coordinator import _simulation_writer
    from navigate.model.synthetic_sweep import VirtualClock
    from navigate.tools.slab_geometry import Bounds3D, plan_slab

    source = make_slab(direction=direction)
    plan = plan_slab(
        source.calibration,
        replace(
            source.request,
            bounds=Bounds3D((0, -23, -1), (3, 23, 1)),
            frame_rate_hz=10,
            overscan_um=0,
            focus_positions_um=(),
        ),
    )
    assert len(plan.sweeps) == 8
    backend = emulated_backend(monkeypatch, cadence_ns=100_000_000)
    backend.clock = VirtualClock()
    pools = []

    def pool(*args, **kwargs):
        result = OwnedFramePool(*args, **kwargs)
        pools.append(result)
        return result

    monkeypatch.setattr("navigate.model.multiview_sweep.OwnedFramePool", pool)

    def delayed_writer(path, spec, caps, options, clock):
        # Real indexed files, with a deterministic initial storage stall; no
        # wall-clock deadline or thread scheduling dependency in this test.
        writer = _simulation_writer(path, spec, caps, options, clock)
        poll = writer.poll
        writer.poll = lambda: WriterProgress() if clock.now_ns < stall_ns else poll()
        return writer

    image_bytes = int(np.prod(plan.sweeps[0].view.shape)) * 2
    options = CoordinatorOptions(
        ring_capacity=4,
        pool_capacity=8,
        writer_capacity=8,
        max_buffer_bytes=image_bytes * 12,
    )
    result = SweepCoordinator(
        backend, options, writer_factory=delayed_writer, allow_physical=True
    ).run_slab(
        plan,
        tmp_path / "slab",
        "native-stall",
        confirmed_context={"native_raster_groups": [list(range(8))]},
        cancelled=lambda: cancel and backend.clock.now_ns >= 900_000_000,
    )
    assert result.complete is complete
    assert len(pools) == 1 and pools[0].capacity == 8
    assert pools[0].outstanding == 0
    assert not any(attempt.cleanup_errors for attempt in result.attempts)
    if complete:
        for row, attempt in enumerate(result.attempts):
            records, checkpoint = read_attempt(attempt)
            assert checkpoint["complete"]
            assert len(records) == plan.sweeps[row].frame_count
            for ordinal, (record, pixels) in enumerate(records):
                assert record["row_index"] == row
                assert record["frame_ordinal"] == ordinal
                assert np.all(pixels == row * len(records) + ordinal)
    elif not cancel:
        assert all(not attempt.complete for attempt in result.attempts)
        assert (
            "ring_overwrite"
            in (
                tmp_path / "slab" / "sweep-000000" / "attempt-000" / "checkpoint.json"
            ).read_text()
        )
    else:
        assert result.cancelled
        fresh = SweepCoordinator(
            backend, options, writer_factory=delayed_writer, allow_physical=True
        ).run_slab(
            plan,
            tmp_path / "fresh",
            "after-cancel",
            confirmed_context={"native_raster_groups": [list(range(8))]},
        )
        assert fresh.complete
        assert len(pools) == 2 and all(pool.outstanding == 0 for pool in pools)


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("frames", [4, 1000])
def test_native_rows_save_global_camera_pixels_to_exact_local_coordinates(
    tmp_path, monkeypatch, direction, frames
):
    from navigate.tools.slab_geometry import Bounds3D, plan_slab

    plan = make_slab(multi=True, direction=direction)
    plan = plan_slab(
        replace(
            plan.calibration,
            axes=tuple(
                replace(axis, limits_um=(-2000, 2000)) for axis in plan.calibration.axes
            ),
        ),
        replace(plan.request, bounds=Bounds3D((0, -5, -3), (frames - 1, 5, 3))),
    )
    backend = emulated_backend(monkeypatch)
    # This verifies thousands of real threaded disk writes through deliberately
    # small buffers, not acquisition timing. Coverage and Windows filesystem
    # latency can exceed the production default's 60 s deadline. Keep the test
    # bounded while leaving deadline behavior to the virtual-clock tests in
    # test_multiview_sweep and test_sweep_coordinator.
    options = CoordinatorOptions(
        ring_capacity=8,
        pool_capacity=4,
        writer_capacity=4,
        sweep_timeout_ns=300_000_000_000,
        drain_timeout_ns=30_000_000_000,
    )
    result = SweepCoordinator(
        backend, options, writer_factory=threaded_sweep_writer, allow_physical=True
    ).run_slab(
        plan,
        tmp_path / "slab",
        "native-test",
        confirmed_context={
            "native_raster_groups": [list(g) for g in native_execution_groups(plan)]
        },
    )
    assert result.complete
    assert len(backend.sessions) == 2  # Two heights, one camera epoch per height.
    manifest = load_slab_manifest(tmp_path / "slab")
    assert len(manifest.attempts) == 4
    for index, attempt in enumerate(result.attempts):
        records, checkpoint = read_attempt(attempt)
        assert checkpoint["complete"]
        sweep = plan.sweeps[index]
        assert len(records) == frames == sweep.frame_count
        for ordinal, (record, pixels) in enumerate(records):
            assert np.all(pixels == (index % 2) * sweep.frame_count + ordinal)
            assert record["frame_ordinal"] == ordinal
            assert record["row_index"] == sweep.row_index
            assert record["height_index"] == sweep.height_index
            assert record["planned_position_um"] == pytest.approx(
                sweep.image_center(ordinal)
            )
            assert record["receipt"]["sequence_source"] == "native_batch_camera_counter"
        assert attempt.reconciliation.exposure_events == sweep.frame_count
        group = json.loads((Path(attempt.output_path) / "group.json").read_text())
        assert group["mode"] == "native_raster"
        assert group["trigger_offsets_ns"] is None
        assert group["native_global_sequence_offsets"] == [0, sweep.frame_count]
    for session in backend.sessions:
        assert session.trace.count("start_scan") == 1
        copies = [
            v[1] for v in session.trace if isinstance(v, tuple) and v[0] == "copy"
        ]
        assert copies == list(range(session.frame_count))
        assert session.trace[-2:] == [("return", True), "restore_polling"]
        assert not session._raw_receipts


def test_split_native_batches_preserve_saved_row_identity(tmp_path, monkeypatch):
    from navigate.tools.slab_geometry import Bounds3D, plan_slab

    source = make_slab()
    plan = plan_slab(
        source.calibration,
        replace(source.request, bounds=Bounds3D((0, -39, -1), (3, 39, 1))),
    )
    groups = native_execution_groups(plan)
    assert [len(group) for group in groups] == [7, 6]
    backend = emulated_backend(monkeypatch)
    result = SweepCoordinator(
        backend,
        CoordinatorOptions(ring_capacity=8, pool_capacity=4, writer_capacity=4),
        writer_factory=threaded_sweep_writer,
        allow_physical=True,
    ).run_slab(
        plan,
        tmp_path / "split",
        "native-split",
        confirmed_context={"native_raster_groups": [list(g) for g in groups]},
    )
    assert result.complete and len(backend.sessions) == 2
    assert len(result.attempts) == 13
    for group in groups:
        for local_row, index in enumerate(group):
            records, checkpoint = read_attempt(result.attempts[index])
            assert checkpoint["complete"] and len(records) == 4
            for ordinal, (record, pixels) in enumerate(records):
                assert record["row_index"] == index
                assert record["destination"]["position"] == index
                assert np.all(pixels == local_row * 4 + ordinal)
    for session in backend.sessions:
        assert session.trace.count("start_scan") == 1
        copies = [
            v[1] for v in session.trace if isinstance(v, tuple) and v[0] == "copy"
        ]
        assert copies == list(range(session.frame_count))
        assert session.trace[-2:] == [("return", True), "restore_polling"]
        assert not session._raw_receipts


def test_native_boundary_failure_invalidates_every_row_and_prevents_return(
    tmp_path, monkeypatch
):
    backend = emulated_backend(monkeypatch, bad_boundary=True)
    plan = make_slab(multi=True)
    result = SweepCoordinator(
        backend, writer_factory=threaded_sweep_writer, allow_physical=True
    ).run_slab(
        plan,
        tmp_path / "slab",
        "bad-sync",
        confirmed_context={
            "native_raster_groups": [list(g) for g in native_execution_groups(plan)]
        },
    )
    assert not result.complete
    assert len(backend.sessions) == 1
    assert len(result.attempts) == 2 and all(not a.complete for a in result.attempts)
    assert ("return", False) in backend.sessions[0].trace
    assert not any(
        a.execution_complete for a in load_slab_manifest(tmp_path / "slab").attempts
    )


def test_native_memory_budget_rejected_before_creating_disk_or_session(
    tmp_path, monkeypatch
):
    backend = emulated_backend(monkeypatch)
    plan = make_slab(multi=True)
    size = np.prod(plan.sweeps[0].view.shape) * 2
    options = CoordinatorOptions(
        ring_capacity=8, pool_capacity=8, max_buffer_bytes=int(size * 15)
    )
    with pytest.raises(ValueError, match="memory budget"):
        SweepCoordinator(
            backend, options, writer_factory=threaded_sweep_writer, allow_physical=True
        ).run_slab(plan, tmp_path / "slab", "memory")
    assert not (tmp_path / "slab").exists() and not backend.sessions


def test_unconfirmed_sync_is_readonly_and_never_claims_hardware(physical_setup):
    env = physical_setup
    backend = PhysicalNativeRasterBackend(
        camera=env.camera,
        stage=env.backend.stage,
        daq=env.backend.daq,
        instrument=env.backend.requested_instrument.to_dict(),
        operating_point=env.backend.point,
        scope_only=True,
        controller_exclusive=True,
    )
    env.camera.reset_mock()
    env.tiger.reset_mock()
    with pytest.raises(ValueError, match="row-SYNC wiring"):
        backend.preflight(make_slab(multi=True))
    assert not backend.camera.mock_calls and not env.tiger.mock_calls
    assert not backend.sessions


def test_cancelled_native_batch_drains_and_a_new_disk_scan_completes(
    tmp_path, monkeypatch
):
    backend = emulated_backend(monkeypatch)
    plan = make_slab(multi=True)
    # The emulated producer delivers a whole row immediately; hold that row
    # independently of filesystem thread scheduling during the restart check.
    options = CoordinatorOptions(pool_capacity=4, writer_capacity=4)
    coordinator = SweepCoordinator(
        backend, options, writer_factory=threaded_sweep_writer, allow_physical=True
    )
    context = {"native_raster_groups": [list(g) for g in native_execution_groups(plan)]}

    def cancel():
        return bool(backend.sessions and backend.sessions[0].cursor >= 2)

    result = coordinator.run_slab(
        plan,
        tmp_path / "cancelled",
        "cancel-native",
        confirmed_context=context,
        cancelled=cancel,
    )
    assert result.cancelled and not result.complete
    assert len(result.attempts) == 2
    assert all(
        a.status == "cancelled" and not a.cleanup_errors for a in result.attempts
    )
    assert backend.sessions[0].trace[-2:] == [("return", False), "restore_polling"]
    new = coordinator.run_slab(
        plan, tmp_path / "new", "new-native", confirmed_context=context
    )
    assert new.complete and len(new.attempts) == 4


def test_native_service_previews_batches_and_runs_the_threaded_disk_writer(
    tmp_path, monkeypatch
):
    from navigate.model.slab_acquisition import SlabAcquisitionService
    from test.model.test_slab_acquisition import settings_for

    created = []

    def factory(settings):
        assert settings["native_sync_confirmed"] is True
        backend = emulated_backend(monkeypatch)
        backend.preflight = lambda plan: setattr(backend, "plan", plan)
        backend.confirmed_context = lambda: {
            "simulation": False,
            "scope_only": True,
            "native_raster_groups": [
                list(g) for g in native_execution_groups(backend.plan)
            ],
        }
        created.append(backend)
        return backend

    service = configured_service(factory)
    settings = settings_for(tmp_path, multi=True)
    settings.update(
        backend="physical",
        scope_only=True,
        scan_execution="native",
        native_sync_confirmed=True,
        exposure_time_ms=10,
    )
    settings["request"]["frame_rate_hz"] = 10
    settings["request"]["spacing_um"] = 1.4
    preview = service.preview(settings)["preview"]
    assert preview["execution_allowed"] and preview["native_raster_execution_enabled"]
    assert preview["pass_count"] == 2 and preview["sweep_count"] == 4
    service.start(preview["normalized_settings"])
    assert service.join(10)
    assert service.status()["status"] == "complete", service.status()
    manifest = load_slab_manifest(tmp_path / "slab")
    assert manifest.requested_context["scan_execution"] == "native"
    assert all(item.execution_complete for item in manifest.attempts)
    assert service._coordinator.options.ring_capacity == 32
    assert service._coordinator.options.pool_capacity == 16
    assert service._coordinator.options.writer_capacity == 16
    assert service._coordinator.options.max_buffer_bytes == 1024**3


@pytest.mark.parametrize(
    "slow_endpoints",
    [
        (0, 0.02),
        (1.58023824, 1.69596176),
        (-1.69596176, -1.58023824),
        tuple(-4.08267056 + 0.59434112 * i / 7 for i in range(8)),
    ],
)
@pytest.mark.parametrize(
    "row_speed, actual_speed", [(100, 0.1), (99, 0.0991), (2000, 1.34)]
)
def test_native_preparation_arms_one_camera_and_restores_slow_axis(
    physical_setup, monkeypatch, slow_endpoints, row_speed, actual_speed
):
    import navigate.model.devices.stage.slab_asi as module
    from navigate.model.devices.APIs.asi.native_raster import NativeRasterProgram
    from navigate.model.devices.APIs.asi.scan_protocol import (
        ScanProgram,
        number_assignment,
    )

    env = physical_setup
    original_inputs = {"X": 2, "Y": 3, "Z": 22}
    env.manual_inputs.update(original_inputs)
    env.backend.motion_adapter.motion["row_speed_um_s"] = row_speed
    env.backend.motion_adapter.set_settling_time(100)
    settling = [0.03631]
    acknowledge = env.tiger._scan_ack.side_effect
    exchange = env.tiger._scan_exchange.side_effect

    def ack(command):
        if command == "S Y=0.099000":
            command = "S Y=0.099100"
        if command.startswith("1SCANV T="):
            value = float(command.split("=")[1])
            settling[0] = 0.03630 if value == 0.03631 else round(value, 5)
        return acknowledge(command)

    def read(command, **kwargs):
        if command == "1SCANV T?":
            return f":A T={settling[0]}"
        return exchange(command, **kwargs)

    env.tiger._scan_ack.side_effect = ack
    env.tiger._scan_exchange.side_effect = read
    first = replace(
        env.session.spec, destination_bounds=(len(slow_endpoints), 1, 1, 10)
    )
    specs = tuple(
        replace(
            first,
            sweep=replace(
                first.sweep,
                sweep_id=i,
                row_index=i,
                slow_um=(value - slow_endpoints[0]) * 1000,
            ),
            stream=replace(first.stream, sweep_id=str(i)),
            position_index=i,
        )
        for i, value in enumerate(slow_endpoints)
    )
    env.backend.plan = replace(env.plan, sweeps=tuple(s.sweep for s in specs))
    env.backend.stage.z_min, env.backend.stage.z_max = -5000, 5000
    program = NativeRasterProgram(
        ScanProgram(0, 0.0126, 0.01375, (-10, 10), encoder_divider=140),
        slow_endpoints,
        (-10, 10),
        tuple((str(i),) for i in range(len(specs))),
        10,
        101818182,
    )
    monkeypatch.setattr(module, "compile_native_raster", lambda *args: program)
    seen = []

    def stage(controller, fast, slow, raster, *, terminal_margin_mm):
        seen.append(raster)
        assert number_assignment(controller._scan_exchange("S Y?"), "Y") == actual_speed
        assert number_assignment(controller._scan_exchange("1SCANV T?"), "T") == 0
        assert terminal_margin_mm == 0.0007
        env.scan.program = replace(
            raster.fast, stop_mm=0.0133, expected_encoder_pulses=10
        )
        return env.scan

    monkeypatch.setattr(module, "stage_native_raster", stage)
    env.backend.daq.create_native_encoder_sweep.return_value = env.ni
    env.backend.motion_adapter.plan = env.backend.plan
    env.backend.motion_adapter.native = True
    env.backend.native_raster = True
    session = PhysicalNativeRasterSession(env.backend, specs, 8)
    session.prepare()
    assert session.evidence["fast_approach"]["readback_um"] == pytest.approx(-1.6775)
    assert seen[0].fast.start_mm == 0
    assert env.manual_inputs == dict.fromkeys("XYZ", 0)
    assert seen[0].fast.travel_limits_mm == (-5, 5)
    assert seen[0].fast.settling_ms == 100
    assert seen[0].slow_positions_mm == pytest.approx(
        tuple(
            (
                round(slow_endpoints[0] * 100000)
                + i
                * round(
                    (slow_endpoints[-1] - slow_endpoints[0]) * 100000 / (len(specs) - 1)
                )
            )
            / 100000
            for i in range(len(specs))
        ),
        abs=1e-12,
    )
    quantization = session.evidence["slow_axis_command_quantization"]
    assert quantization["max_error_um"] <= len(specs) * 0.005
    assert all(
        abs((b - a) * 100000 - round((b - a) * 100000)) < 1e-7
        for a, b in zip(seen[0].slow_positions_mm, seen[0].slow_positions_mm[1:])
    )
    assert quantization["requested_positions_um"] == [v * 1000 for v in slow_endpoints]
    assert (
        env.backend.daq.create_native_encoder_sweep.call_args.args[0].expected_frames
        == len(specs) * 10
    )
    env.ni.configure_rows.assert_called_once_with(len(specs), 10)
    for spec in specs:
        session.arm_camera(spec.stream)
    session.arm_daq()
    for spec in specs[:-1]:
        session.arm_receiver(spec.stream)
    assert not session.is_ready()
    session.arm_receiver(specs[-1].stream)
    assert session.is_ready()
    session.start_scan()
    env.scan.start.assert_called_once_with(receivers_ready=True)
    env.dcam.start_acquisition.assert_called_once_with([], 8)
    session.inhibit_outputs()
    session.stop_stage()
    session.stop_camera()
    session.restore_camera()
    session.restore_daq()
    session.restore_stage()
    session.finalize_position(success=False)
    assert env.manual_inputs == dict.fromkeys("XYZ", 0)
    session.restore_polling()
    assert env.manual_inputs == original_inputs
    assert session.evidence["final_positions_um"] == {
        axis: env.tiger.get_axis_position_um(axis) for axis in "XYZ"
    }
    session.restore_polling()
    assert session.restored and not session.motion._transition_saved
    assert env.tiger._scan_exchange("S Y?") == ":A Y=1.34"
    assert settling[0] == session.motion.saved_t == 0.03631
