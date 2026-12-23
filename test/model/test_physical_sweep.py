"""No-device acceptance tests for the restricted physical adapter lifecycle."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import hashlib
import threading
import numpy as np
import pytest

import navigate.model.physical_sweep as module
import navigate.model.devices.camera.slab_hamamatsu as camera_module
from test.model.slab_instrument_helpers import instrument, inventory
from navigate.model.devices.daq.ni_encoder import NIEncoderStatus
from navigate.model.frame_pipeline import (
    FrameBatch,
    FrameIssue,
    FrameReceipt,
    FrameStream,
)
from navigate.model.physical_sweep import PhysicalEncoderBackend, scope_encoder_program
from navigate.model.sweep_contract import SweepSpec
from navigate.tools.slab_calibration import AxisCalibration, AxisRoles
from test.model.test_synthetic_slab_acquisition import make_slab


@pytest.fixture
def setup(monkeypatch, request):
    source = make_slab()
    calibration = replace(
        source.calibration,
        axes=(
            AxisCalibration("z", (1, 0, 0), (-10000, 10000)),
            AxisCalibration("x", (0, 1, 0), (-10000, 10000)),
            AxisCalibration("y", (0, 0, 1), (-10000, 10000)),
        ),
        roles=AxisRoles("z", "x", "y"),
        encoder_step_um=0.01,
    )
    sweep = replace(
        source.sweeps[0],
        view=replace(source.sweeps[0].view, shape=(2304, 4096)),
        frame_count=10,
        signed_step_um=1.4,
        speed_um_s=13.75,
        focus_um=None,
        slow_um=0,
        height_um=0,
        fast_start_um=0,
        fast_end_um=12.6,
        valid_frame_stop=10,
    )
    plan = replace(source, calibration=calibration, sweeps=(sweep,))
    positions = {"X": 0.0, "Y": 0.0, "Z": 0.0}
    tiger = MagicMock()
    tiger.default_axes_sequence = ["X", "Y", "Z"]
    tiger._scan_sessions = {}
    tiger._physical_sweep_owner = None
    tiger.get_axis_position_um.side_effect = lambda axis: positions[axis]
    tiger.move_axis.side_effect = lambda axis, value: positions.__setitem__(
        axis, value / 10
    )
    speeds = {axis: 1.34 for axis in "XYZ"}
    corrections = {
        (command, axis): 0.0 for command in ("BACKLASH", "OS") for axis in "XYZ"
    }
    manual_inputs = {axis: 0 for axis in "XYZ"}

    retrace = 67.0

    def acknowledge(command):
        nonlocal retrace
        if command.startswith("1SCANR R="):
            retrace = float(command.split("=")[1])
        if command.startswith("J "):
            manual_inputs[command[2]] = int(command.split("=")[1])
        elif command.startswith("S "):
            speeds[command[2]] = float(command.split("=")[1])
        elif command.startswith(("BACKLASH ", "OS ")):
            name, assignment = command.split()
            corrections[name, assignment[0]] = float(assignment.split("=")[1])

    tiger._scan_ack.side_effect = acknowledge

    def exchange(command, **kwargs):
        if command.startswith("S "):
            axis = command[2]
            return f":A {axis}={speeds[axis]}"
        if command.startswith(("BACKLASH ", "OS ")):
            name, assignment = command.split()
            axis = assignment[0]
            return f":A {axis}={corrections[name, axis]}"
        if command.startswith("J "):
            return f":A {command[2]}={manual_inputs[command[2]]}"
        if command.startswith("RS "):
            return ":A N"
        if command.startswith("INFO "):
            return "enc_backlash: 0\nenc_overshoot: 0"
        if command == "1SCANR R?":
            return f":A R={retrace}"
        if command == "1SCANV T?":
            return ":A T=0"
        return ":A X=0"

    tiger._scan_exchange.side_effect = exchange
    caps = SimpleNamespace(
        card_address="1", encoder_counts_per_mm=100000, firmware_version="v3.60"
    )
    tiger.discover_scan_capabilities.return_value = caps
    scan = MagicMock(closed=False, capabilities=caps, travel_envelope_mm=(-0.1, 0.1))
    scan.restore.side_effect = lambda: setattr(scan, "closed", True)
    tiger.prepare_scan.return_value = scan
    tiger.scan_state.return_value = "I"
    stage = SimpleNamespace(
        asi_controller=tiger,
        axes_mapping={"z": "X", "x": "Y", "y": "Z"},
        z_min=-10000,
        z_max=10000,
    )
    properties = {
        "sensor_mode": 1,
        "image_width": 4096,
        "image_height": 2304,
        "bits_per_channel": 16,
        "image_pixel_type": 2,
        "image_row_bytes": 8192,
        "readout_time": 0.056,
        "exposure_time": 0.01,
        "trigger_source": 3,
        "trigger_active": 1,
        "trigger_mode": 1,
        "trigger_polarity": 2,
    }
    dcam = MagicMock(_serial_number="000473")
    dcam.get_property_value.side_effect = lambda name: properties[name]
    dcam.set_property_value.side_effect = (
        lambda name, value, **kw: properties.__setitem__(name, value) or True
    )
    dcam.start_acquisition.return_value = True
    dcam.stop_acquisition.return_value = True
    camera = MagicMock(camera_controller=dcam, is_acquiring=False)
    camera.get_frame_receipt_capabilities.return_value = SimpleNamespace(
        supported=True, stable_copy=True
    )
    camera.get_frame_receipts.return_value = FrameBatch(camera_count=0)
    ni = MagicMock()
    ni.state = "new"
    ni.prepare.side_effect = lambda: setattr(ni, "state", "prepared")
    ni.arm.side_effect = lambda: setattr(ni, "state", "armed")
    ni.enable_outputs.side_effect = lambda: setattr(ni, "state", "running")
    ni.poll.side_effect = lambda: NIEncoderStatus(
        ni.state, 10, 10, 10, 1000, 1000, True
    )
    ni.finish.side_effect = lambda: NIEncoderStatus(
        "finished", 10, 10, 10, 1000, 1000, True
    )
    ni.close.return_value = True
    daq = MagicMock()
    daq.create_encoder_sweep.return_value = ni
    outputs = MagicMock()
    monkeypatch.setattr(camera_module, "HamamatsuOutputTriggers", lambda dcam: outputs)
    tick = iter(i / 10 for i in range(10000))
    monkeypatch.setattr(module.time, "monotonic", lambda: next(tick))
    monkeypatch.setattr(module.time, "sleep", lambda value: None)
    profile = instrument().to_dict()
    profile["stage"]["axes"] = {"fast": "z", "slow": "x", "height": "y"}
    daq.get_slab_device_inventory.return_value = inventory()
    backend = PhysicalEncoderBackend(
        instrument=profile,
        operating_point=profile["timing"]["operating_points"][0],
        settling_time_ms=getattr(request, "param", 0.0),
        camera=camera,
        stage=stage,
        daq=daq,
        scope_only=True,
        controller_exclusive=True,
    )
    backend.preflight(plan)
    spec = SweepSpec(
        sweep,
        FrameStream("acq", "0", 0, "000473"),
        "encoder",
        101818182,
        0,
        0,
        (1, 1, 1, 10),
    )
    session = backend.create_session(spec, 8)
    return SimpleNamespace(
        backend=backend,
        session=session,
        plan=plan,
        tiger=tiger,
        scan=scan,
        camera=camera,
        dcam=dcam,
        ni=ni,
        positions=positions,
        exchange=exchange,
        properties=properties,
        manual_inputs=manual_inputs,
    )


def armed(env):
    session = env.session
    session.prepare()
    session.arm_camera()
    session.arm_daq()
    session.arm_receiver()
    assert session.is_ready()
    session.start_scan()
    env.camera.get_frame_receipts.return_value = FrameBatch(camera_count=10)
    session.collect_status(8)
    return session


def cleanup(session):
    for method in (
        "inhibit_outputs",
        "stop_stage",
        "stop_camera",
        "restore_camera",
        "restore_daq",
        "restore_stage",
        "restore_polling",
    ):
        getattr(session, method)()


def test_installed_waveform_is_finite_and_has_three_independent_counters():
    program = scope_encoder_program(600)
    assert program.expected_frames == 600
    assert program.samples_per_frame == 100
    assert {counter.role for counter in program.counters} == {
        "position",
        "frame_launch",
        "camera_exposure",
    }
    assert all(value == 0 for value in program.ao_channels[0].samples)


def test_preflight_does_not_change_hardware_or_claim_devices(setup):
    setup.tiger._scan_ack.assert_not_called()
    setup.tiger.move_axis.assert_not_called()
    setup.dcam.set_property_value.assert_not_called()
    setup.backend.daq.create_encoder_sweep.assert_not_called()
    assert setup.backend.describe(setup.plan.sweeps[0]).exposure_feedback_required


@pytest.mark.parametrize("setup", [100.0], indirect=True)
def test_additional_settling_reaches_scan_and_evidence(setup) -> None:
    setup.session.prepare()
    program = setup.tiger.prepare_scan.call_args.args[1]
    assert program.settling_ms == 100.0
    assert program.expected_encoder_pulses == 10
    assert setup.backend.confirmed_context()["settling_time_ms"] == 100.0
    cleanup(setup.session)


@pytest.mark.parametrize("setup", [2000.0], indirect=True)
@pytest.mark.parametrize("direction", (1, -1))
def test_encoder_approach_preserves_first_plane_and_count(
    setup, direction: int
) -> None:
    session = setup.session
    sweep = replace(
        session.spec.sweep,
        fast_start_um=12.0,
        fast_end_um=12.0 + direction * 12.6,
        speed_um_s=52.5,
        signed_step_um=direction * 1.4,
    )
    session.motion.spec = session.spec = replace(session.spec, sweep=sweep)
    session.motion.motion["acceleration_ms"] = 84
    setup.positions["X"] = 12.0
    session.prepare()
    target = 12.0 - direction * 109.41
    setup.tiger.move_axis.assert_called_once_with("X", target * 10)
    assert session.motion.origin_um == 12.0
    assert session.evidence["fast_approach"]["readback_um"] == target
    program = setup.tiger.prepare_scan.call_args.args[1]
    assert program.start_mm == 0.012
    assert program.stop_mm == pytest.approx((12 + direction * 13.3) / 1000)
    assert program.expected_encoder_pulses == 10
    assert program.settling_ms == 2000
    session.arm_camera()
    session.arm_daq()
    session.arm_receiver()
    setup.positions["X"] = sweep.fast_start_um
    with pytest.raises(RuntimeError, match="approach tolerance"):
        session.start_scan()
    setup.scan.start.assert_not_called()
    cleanup(session)


@pytest.mark.parametrize("setup", [2000.0], indirect=True)
def test_already_at_approach_rechecks_before_camera_arm(setup) -> None:
    setup.positions["X"] = -27.8025
    setup.session.prepare()
    setup.tiger.move_axis.assert_not_called()
    setup.positions["X"] += 0.4
    with pytest.raises(RuntimeError, match="approach tolerance"):
        setup.session.arm_camera()
    setup.dcam.start_acquisition.assert_not_called()
    cleanup(setup.session)


def test_settling_travel_is_checked_before_motion(setup) -> None:
    adapter = setup.backend.motion_adapter
    sweep = setup.plan.sweeps[0]
    margin = sweep.speed_um_s / 1000 * adapter.motion["acceleration_ms"]
    margin += adapter.motion["extra_margin_um"]
    setup.backend.stage.z_min = sweep.fast_start_um - margin - 0.5
    adapter._validate_targets(setup.plan, sweep)
    adapter.set_settling_time(100)
    with pytest.raises(ValueError, match="envelope exceeds"):
        adapter.preflight(setup.plan, native=False)
    setup.tiger.prepare_scan.assert_not_called()
    setup.tiger.move_axis.assert_not_called()


@pytest.mark.parametrize(
    "field,value", [("scope_only", False), ("controller_exclusive", False)]
)
def test_unconfirmed_profile_is_rejected(setup, field, value):
    setattr(setup.backend, field, value)
    with pytest.raises(ValueError):
        setup.backend.preflight(setup.plan)


@pytest.mark.parametrize("reply", [":A B", ":A", "", "noise"])
def test_busy_or_malformed_motor_state_prevents_motion(setup, reply):
    setup.tiger._scan_exchange.side_effect = lambda command, **kw: (
        reply if command == "RS Y?" else setup.exchange(command, **kw)
    )
    with pytest.raises(RuntimeError):
        setup.session.prepare()
    setup.tiger.move_axis.assert_not_called()


def test_natural_completion_waits_quiet_tail_and_cleanup_does_not_stop(setup):
    session = armed(setup)
    statuses = [session.collect_status(8) for _ in range(12)]
    assert not statuses[0].motion_done
    assert statuses[-1].motion_done and statuses[-1].exposure_events == 10
    setup.ni.finish.assert_called_once()
    cleanup(session)
    setup.scan.stop.assert_not_called()
    assert session.restored and session.evidence["host_stop_issued"] is False
    assert setup.properties["trigger_source"] == 3
    assert setup.backend.confirmed_context()["sessions"][0]["natural_completion"]


def test_abort_stops_outputs_before_motor_and_never_returns(setup):
    session = armed(setup)
    calls = []
    setup.ni.close.side_effect = lambda: calls.append("outputs") or True
    setup.scan.stop.side_effect = lambda **kw: calls.append("motor")
    setup.positions["X"] = 5
    cleanup(session)
    assert calls == ["outputs", "motor"]
    setup.scan.stop.assert_called_once_with(allow_controller_halt=True)
    setup.tiger.move_axis.assert_not_called()
    assert session.restored


def test_unconfirmed_stop_prevents_restoration_and_retains_owner(setup):
    session = armed(setup)
    session.inhibit_outputs()
    setup.scan.stop.side_effect = TimeoutError("still moving")
    with pytest.raises(TimeoutError):
        session.stop_stage()
    session.stop_camera()
    session.restore_camera()
    with pytest.raises(RuntimeError, match="Confirm stage"):
        session.restore_stage()
    with pytest.raises(RuntimeError):
        session.restore_polling()
    setup.scan.restore.assert_not_called()
    assert setup.tiger._physical_sweep_owner is session.motion
    setup.scan.stop.side_effect = None
    assert setup.backend.recover()
    assert session.restored


def test_failed_camera_stop_keeps_capture_owned(setup):
    session = armed(setup)
    setup.dcam.stop_acquisition.return_value = False
    with pytest.raises(RuntimeError):
        session.stop_camera()
    with pytest.raises(RuntimeError):
        session.restore_camera()
    assert setup.camera.is_acquiring and not session.restored


def test_return_excursion_is_measured_from_precommand_position(setup):
    with pytest.raises(RuntimeError, match="exceeded"):
        setup.positions["X"] = 4
        setup.session.motion._wait_position(3, start=0)


def test_recovery_can_stop_after_scan_handle_was_already_closed(setup):
    session = armed(setup)
    setup.scan.closed = True
    setup.positions["X"] = 2
    assert setup.backend.recover()
    setup.scan.stop.assert_not_called()
    setup.scan.wait_until_stopped.assert_not_called()
    setup.tiger.move_axis.assert_not_called()


def test_partial_prepare_adopts_only_its_own_retained_scan(setup):
    def failed_prepare(caps, program):
        setup.scan.program = program
        setup.tiger._scan_sessions["1"] = setup.scan
        raise RuntimeError("configuration failed and restore pending")

    setup.tiger.prepare_scan.side_effect = failed_prepare
    with pytest.raises(RuntimeError):
        setup.session.prepare()
    assert setup.session.motion.scan is setup.scan
    assert setup.backend.recover()
    setup.scan.restore.assert_called_once()


def test_camera_activity_before_scan_fails_without_starting_motion(setup):
    session = setup.session
    session.prepare()
    session.arm_camera()
    session.arm_daq()
    setup.camera.get_frame_receipts.return_value = FrameBatch(camera_count=1)
    with pytest.raises(RuntimeError):
        session.arm_receiver()
    setup.scan.start.assert_not_called()


def drained_natural_session(env):
    session = armed(env)
    for _ in range(12):
        session.collect_status(8)
    for method in (
        "inhibit_outputs",
        "stop_stage",
        "stop_camera",
        "restore_camera",
        "restore_daq",
        "restore_stage",
    ):
        getattr(session, method)()
    return session


def test_failed_writer_outcome_never_returns_even_after_natural_completion(setup):
    session = drained_natural_session(setup)
    setup.positions["X"] = 3
    session.finalize_position(success=False)
    session.restore_polling()
    setup.tiger.move_axis.assert_not_called()
    assert session.restored


def test_successful_writer_outcome_allows_bounded_return_before_release(setup):
    session = drained_natural_session(setup)
    setup.positions["X"] = 3
    assert setup.tiger._physical_sweep_owner is session.motion
    session.finalize_position(success=True)
    assert session.evidence["return_start_um"] == 3
    assert session.evidence["return_final_error_um"] == 0
    assert session.evidence["return_outside_segment_um"] == 0
    assert session.evidence["return_samples"]
    assert session.evidence["position_moves"][-1]["speed_mm_s"] == 0.1
    assert session.motion._position_speed_saved is None
    setup.tiger._scan_ack.assert_any_call("S X=1.340000")
    session.restore_polling()
    assert session.restored


def test_failed_return_retains_owner_and_recovery_does_not_retry_move(setup):
    session = drained_natural_session(setup)
    setup.positions["X"] = 3
    setup.tiger.move_axis.side_effect = lambda axis, value: setup.positions.__setitem__(
        axis, 100
    )
    with pytest.raises(RuntimeError, match="exceeded"):
        session.finalize_position(success=True)
    with pytest.raises(RuntimeError):
        session.restore_polling()
    assert setup.tiger._physical_sweep_owner is session.motion
    assert setup.scan.closed
    assert session.motion._position_speed_saved == 1.34
    assert setup.backend.recover()
    assert session.motion._position_speed_saved is None
    assert setup.tiger.move_axis.call_count == 1
    assert setup.positions["X"] == 100


def test_approach_move_precedes_prepared_scan_reservation(setup):
    session = setup.session
    session.spec = replace(
        session.spec, sweep=replace(session.spec.sweep, fast_start_um=5)
    )
    session.motion.spec = session.spec
    original = setup.tiger.prepare_scan.return_value

    def prepare(caps, program):
        assert setup.positions["X"] == 5
        return original

    setup.tiger.prepare_scan.side_effect = prepare
    session.prepare()
    assert session.motion.origin_um == 0
    setup.tiger.move_axis.assert_called_once_with("X", 50)


def test_invalid_camera_snapshot_never_restores_unread_values(setup):
    session = setup.session
    session.prepare()
    setup.properties["trigger_source"] = False
    with pytest.raises(RuntimeError, match="snapshot"):
        session.arm_camera()
    setup.dcam.set_property_value.assert_not_called()
    assert not session.capture.camera_saved


def test_copy_checksums_follow_successful_copy_and_are_sequence_bounded(setup):
    pixels = np.arange(12, dtype=np.uint16).reshape(3, 4)
    target = np.empty_like(pixels)
    setup.camera.copy_frame.side_effect = lambda receipt, destination: np.copyto(
        destination, pixels
    )
    setup.session.copy_frame(SimpleNamespace(camera_sequence=0), target)
    assert setup.session.evidence["frame_sha256"] == [
        {
            "camera_sequence": 0,
            "sha256": hashlib.sha256(pixels.tobytes()).hexdigest(),
        }
    ]
    with pytest.raises(RuntimeError, match="sequence"):
        setup.session.copy_frame(SimpleNamespace(camera_sequence=0), target)
    setup.camera.copy_frame.side_effect = RuntimeError("SDK copy failed")
    with pytest.raises(RuntimeError, match="SDK copy"):
        setup.session.copy_frame(SimpleNamespace(camera_sequence=1), target)
    assert len(setup.session.evidence["frame_sha256"]) == 1
    setup.session.evidence["frame_sha256"] = [{}] * setup.session.spec.sweep.frame_count
    with pytest.raises(RuntimeError, match="budget"):
        setup.session.copy_frame(SimpleNamespace(camera_sequence=10), target)


def test_foreign_prepared_owner_rejects_claim_and_cleanup_without_mutation(setup):
    foreign = object()
    setup.tiger._scan_sessions["1"] = foreign
    with pytest.raises(RuntimeError, match="another prepared scan owner"):
        setup.session.prepare()
    assert not setup.session.motion._claimed
    assert setup.tiger._physical_sweep_owner is None
    cleanup(setup.session)
    setup.tiger._scan_ack.assert_not_called()
    setup.tiger.move_axis.assert_not_called()
    setup.tiger.resynchronize_scan_replies.assert_not_called()
    setup.backend.daq.create_encoder_sweep.assert_not_called()
    assert setup.tiger._scan_sessions == {"1": foreign}


@pytest.mark.parametrize("closed_scan", [False, True])
def test_no_scan_halt_cannot_interfere_with_a_new_foreign_owner(setup, closed_scan):
    session = setup.session
    session.prepare()
    if closed_scan:
        session.motion.scan.closed = True
    else:
        session.motion.scan = None
    foreign = object()
    setup.tiger._scan_sessions["2"] = foreign
    setup.tiger._scan_ack.reset_mock()
    setup.tiger._scan_exchange.side_effect = lambda command, **kwargs: (
        ":A B" if command == "RS X?" else setup.exchange(command, **kwargs)
    )
    with pytest.raises(RuntimeError, match="another prepared scan owner"):
        session.stop_stage()
    setup.tiger._scan_ack.assert_not_called()
    setup.tiger.resynchronize_scan_replies.assert_not_called()
    assert not session._stage_stopped
    assert setup.tiger._physical_sweep_owner is session.motion
    assert setup.tiger._scan_sessions["2"] is foreign


@pytest.mark.parametrize("natural", [False, True])
@pytest.mark.parametrize("camera_count", [0, 3])
def test_abort_drains_partial_camera_count_without_requiring_expected_total(
    setup, monkeypatch, natural, camera_count
):
    session = armed(setup)
    session._natural = natural
    session.inhibit_outputs()
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    setup.camera.get_frame_receipts.return_value = FrameBatch(camera_count=camera_count)
    assert not session.collect_status(8).camera_done
    clock[0] = 0.49
    assert not session.collect_status(8).camera_done
    clock[0] = 0.5
    observation = session.collect_status(8)
    assert observation.camera_done
    assert observation.camera_frames == camera_count
    assert observation.camera_frames != session.spec.sweep.frame_count
    assert not session._camera_stopped
    setup.dcam.stop_acquisition.assert_not_called()


def test_late_abort_frames_and_pending_receipts_restart_camera_quiet_tail(
    setup, monkeypatch
):
    session = armed(setup)
    session.inhibit_outputs()
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    setup.camera.get_frame_receipts.return_value = FrameBatch(camera_count=3)
    session.collect_status(8)
    clock[0] = 0.49
    receipt = FrameReceipt(session.spec.stream, 3, 3, 0)
    setup.camera.get_frame_receipts.return_value = FrameBatch(
        (receipt,), camera_count=4
    )
    assert not session.collect_status(8).camera_done
    clock[0] = 0.6
    setup.camera.get_frame_receipts.return_value = FrameBatch(camera_count=4)
    assert not session.collect_status(8).camera_done
    clock[0] = 1.0
    assert not session.collect_status(8).camera_done
    clock[0] = 1.11
    assert session.collect_status(8).camera_done


def test_unconfirmed_output_closure_never_establishes_abort_camera_completion(
    setup, monkeypatch
):
    session = armed(setup)
    session._inhibited = True
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    setup.camera.get_frame_receipts.return_value = FrameBatch(camera_count=3)
    assert not session.collect_status(8).camera_done
    clock[0] = 10.0
    assert not session.collect_status(8).camera_done


def test_quest_repeat_reinitializes_before_configuring_and_arming_receipts(setup):
    first = armed(setup)
    cleanup(first)
    assert setup.camera._capture_started_before is True
    setup.camera.camera_parameters = {"reinitialize_on_restart": True}
    setup.dcam.reinitialize.return_value = True
    sequence = []
    setup.dcam.reinitialize.side_effect = lambda: sequence.append("restart") or True
    setup.camera.enable_slab_frame_copy.side_effect = lambda: sequence.append("copy")
    setup.camera.arm_frame_receipts.side_effect = lambda stream: sequence.append("arm")
    spec = replace(first.spec, stream=FrameStream("second", "0", 0, "000473"))
    session = setup.backend.create_session(spec, 8)
    session.prepare()
    session.arm_camera()
    assert sequence == ["restart", "copy", "arm"]
    assert session.evidence["camera_reinitialized_before_arming"]
    assert session.evidence["camera_confirmed"]["trigger_source"] == 2


def test_failed_quest_restart_retains_recovery_and_never_arms_receipts(setup):
    setup.camera.camera_parameters = {"reinitialize_on_restart": True}
    setup.camera._capture_started_before = True
    setup.dcam.reinitialize.return_value = False
    session = setup.session
    session.prepare()
    with pytest.raises(RuntimeError, match="restart"):
        session.arm_camera()
    setup.camera.arm_frame_receipts.assert_not_called()
    session.stop_camera()
    with pytest.raises(RuntimeError, match="reconnection required"):
        session.restore_camera()
    assert not session._camera_restored
    assert setup.tiger._physical_sweep_owner is session.motion


@pytest.mark.parametrize("kind", ["query_failure", "late_count", "late_receipt"])
def test_final_camera_stop_validation_failure_retains_confirmed_stop(setup, kind):
    session = armed(setup)
    final = FrameBatch(camera_count=10)
    if kind == "query_failure":
        final = FrameBatch(
            issues=(FrameIssue("sdk_transfer_error", "final query failed"),),
            camera_count=10,
            status="error",
        )
    elif kind == "late_count":
        final = FrameBatch(camera_count=11, status="stopped")
    else:
        final = FrameBatch(
            (FrameReceipt(session.spec.stream, 9, 9, 0),),
            camera_count=10,
            status="stopped",
        )
    setup.camera.get_frame_receipts.return_value = final
    with pytest.raises(RuntimeError, match="Final camera stop observation"):
        session.stop_camera()
    assert session._camera_stopped
    assert not setup.camera.is_acquiring
    # Already confirmed stop must not be reissued during cleanup/recovery.
    session.stop_camera()
    setup.dcam.stop_acquisition.assert_called_once()
    session.restore_camera()
    assert session._camera_restored


def test_final_camera_stop_accepts_a_drained_cancelled_partial_capture(setup):
    session = armed(setup)
    session.inhibit_outputs()
    setup.camera.get_frame_receipts.return_value = FrameBatch(camera_count=3)
    session.collect_status(8)
    session.stop_camera()
    assert session._camera_stopped
    assert session.evidence["camera_final_stop_count"] == 3
    assert session._camera_count == 3


@pytest.mark.parametrize("blocked_call", ["stop", "final_receipts"])
def test_pending_camera_stop_is_bounded_retained_and_reused_by_recovery(
    setup, blocked_call
):
    session = armed(setup)
    session._CAMERA_STOP_TIMEOUT_S = 0.01
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        assert release.wait(2), "test must release the retained SDK operation"

    if blocked_call == "stop":
        setup.dcam.stop_acquisition.side_effect = lambda: blocked() or True
    else:
        setup.camera.get_frame_receipts.side_effect = (
            lambda **kwargs: blocked() or FrameBatch(camera_count=10)
        )
    setup.dcam.set_property_value.reset_mock()
    setup.camera.disarm_frame_receipts.reset_mock()
    setup.camera.get_frame_receipts.reset_mock()
    try:
        with pytest.raises(TimeoutError, match="same operation"):
            session.stop_camera()
        assert entered.is_set()
        operation = session._camera_stop_operation
        assert operation.thread.daemon and not operation.done.is_set()
        assert not session._camera_stopped
        assert setup.camera.is_acquiring
        assert session.evidence["camera_stop_pending"]
        assert session.evidence["camera_stop_wait_timed_out"]

        for call in (
            session.restore_camera,
            session.arm_camera,
            session.arm_receiver,
            lambda: session.collect_status(8),
            lambda: session.copy_frame(None, None),
        ):
            with pytest.raises(RuntimeError, match="pending"):
                call()
        with pytest.raises(RuntimeError, match="recovery"):
            setup.backend.preflight(setup.plan)
        with pytest.raises(RuntimeError, match="pending"):
            setup.backend.recover()
        assert session._camera_stop_operation is operation
        setup.dcam.stop_acquisition.assert_called_once()
        setup.camera.disarm_frame_receipts.assert_not_called()
        setup.dcam.set_property_value.assert_not_called()
        assert setup.camera.get_frame_receipts.call_count == (
            1 if blocked_call == "final_receipts" else 0
        )
        assert not session.restored
        assert setup.tiger._physical_sweep_owner is session.motion
    finally:
        release.set()
        assert session._camera_stop_operation.done.wait(2)

    # Native completion alone neither releases ownership nor resumes SDK use.
    assert not session._camera_stopped
    assert not session.restored
    setup.camera.disarm_frame_receipts.assert_not_called()
    with pytest.raises(RuntimeError, match="pending"):
        session.restore_camera()
    assert setup.backend.recover()
    assert session.restored and session._camera_stopped
    assert session._camera_stop_operation is operation
    setup.dcam.stop_acquisition.assert_called_once()
    setup.camera.disarm_frame_receipts.assert_called_once()
    assert not session.evidence["camera_stop_pending"]
    assert session.evidence["camera_stop_capture_confirmed"]
    assert session.evidence["camera_stop_attempts"] == 1


def test_failed_camera_stop_retries_only_during_explicit_recovery(setup):
    session = armed(setup)
    setup.dcam.stop_acquisition.return_value = False
    for _ in range(2):
        with pytest.raises(RuntimeError, match="stop unconfirmed"):
            session.stop_camera()
    first = session._camera_stop_operation
    assert first.done.is_set() and first.applied
    setup.dcam.stop_acquisition.assert_called_once()
    assert not session._camera_stopped
    with pytest.raises(RuntimeError, match="Stop camera"):
        session.restore_camera()
    setup.dcam.stop_acquisition.return_value = True
    assert setup.backend.recover()
    assert session._camera_stop_operation is not first
    assert setup.dcam.stop_acquisition.call_count == 2
    assert session.evidence["camera_stop_attempts"] == 2
    assert session.restored


def test_final_receipt_exception_retains_confirmed_stop_for_cleanup(setup):
    session = armed(setup)
    setup.camera.get_frame_receipts.side_effect = RuntimeError("final query failed")
    with pytest.raises(RuntimeError, match="final query failed"):
        session.stop_camera()
    assert session._camera_stopped
    assert not setup.camera.is_acquiring
    session.stop_camera()
    setup.dcam.stop_acquisition.assert_called_once()
    session.restore_camera()
    assert session._camera_restored


def test_camera_stop_thread_start_failure_can_be_retried_by_recovery(
    setup, monkeypatch
):
    session = armed(setup)
    original_start = threading.Thread.start
    attempts = []

    def start(thread):
        attempts.append(thread)
        if len(attempts) == 1:
            raise RuntimeError("could not start stop worker")
        original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    with pytest.raises(RuntimeError, match="could not start stop worker"):
        session.stop_camera()
    operation = session._camera_stop_operation
    assert operation.done.is_set() and operation.applied
    assert not session._camera_stopped and not session.restored
    assert setup.tiger._physical_sweep_owner is session.motion
    setup.dcam.stop_acquisition.assert_not_called()
    assert setup.backend.recover()
    assert len(attempts) == 2
    setup.dcam.stop_acquisition.assert_called_once()
    assert session.restored


def test_camera_delivery_watchdog_preserves_observed_counts(setup, monkeypatch):
    session = armed(setup)
    session._natural = True
    setup.camera.get_frame_receipts.return_value = FrameBatch(camera_count=0)
    now = [10.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    session.collect_status(8)
    now[0] = 10.1
    session.collect_status(8)
    now[0] = 12.2
    with pytest.raises(RuntimeError, match="image delivery stalled"):
        session.collect_status(8)
    assert session.evidence["camera_delivery_stall"]["camera_frames"] == 0
    assert session.evidence["camera_delivery_stall"]["exposure_events"] == 10


def test_camera_delivery_watchdog_resets_on_progress_and_abort(setup, monkeypatch):
    session = armed(setup)
    session._natural = True
    now = [10.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    for count in (0, 1, 2, 3):
        setup.camera.get_frame_receipts.return_value = FrameBatch(camera_count=count)
        session.collect_status(8)
        now[0] += 3
    session._inhibited = True
    session.collect_status(8)
    assert "camera_delivery_stall" not in session.evidence


@pytest.mark.parametrize("offset,moved", [(0.3, False), (-0.3, False), (0.31, True)])
def test_row_position_deadband_accepts_decimal_boundary(setup, offset, moved):
    setup.positions["Y"] = offset
    setup.session.prepare()
    assert (
        any(call.args[0] == "Y" for call in setup.tiger.move_axis.call_args_list)
        == moved
    )


def test_position_speed_mismatch_blocks_motion_and_retains_restore(setup):
    session = drained_natural_session(setup)
    setup.positions["X"] = 3
    original = setup.tiger._scan_exchange.side_effect
    setup.tiger._scan_exchange.side_effect = lambda command, **kw: (
        ":A X=1.34" if command == "S X?" else original(command, **kw)
    )
    with pytest.raises(RuntimeError, match="Position speed readback mismatch"):
        session.finalize_position(success=True)
    setup.tiger.move_axis.assert_not_called()
    assert session.motion._position_speed_saved == 1.34
    assert setup.backend.recover()
    assert session.motion._position_speed_saved is None


def test_position_move_deadline_includes_slow_travel_time(setup, monkeypatch):
    session = drained_natural_session(setup)
    setup.positions["X"] = 840
    wait = MagicMock()
    monkeypatch.setattr(session.motion, "_wait_position", wait)
    session.finalize_position(success=True)
    wait.assert_called_once_with(0, start=840, timeout=pytest.approx(13.4))


def multi_plan(env, **changes):
    """Return two rows at two physical heights with distinct sweep identities."""
    sweeps = tuple(
        replace(
            env.plan.sweeps[0],
            sweep_id=i,
            row_index=i % 2,
            height_index=i // 2,
            slow_um=(i % 2) * 20,
            height_um=(i // 2) * 30,
            **changes,
        )
        for i in range(4)
    )
    env.backend.sessions.clear()
    return replace(env.plan, sweeps=sweeps)


def test_all_sweeps_checked_before_motion(setup):
    plan = multi_plan(setup)
    plan = replace(
        plan, sweeps=(*plan.sweeps[:-1], replace(plan.sweeps[-1], fast_start_um=9990))
    )
    with pytest.raises(ValueError, match="envelope"):
        setup.backend.preflight(plan)
    setup.tiger.move_axis.assert_not_called()
    setup.tiger._scan_ack.assert_not_called()


@pytest.mark.parametrize("height", [2000, -2000, float("nan")])
def test_entire_height_span_rejected_before_motion(setup, height):
    plan = multi_plan(setup)
    plan = replace(
        plan, sweeps=(*plan.sweeps[:-1], replace(plan.sweeps[-1], height_um=height))
    )
    with pytest.raises(ValueError):
        setup.backend.preflight(plan)
    setup.tiger.move_axis.assert_not_called()


@pytest.mark.parametrize("directions", [(1, 1, 1, 1), (-1, -1, -1, -1), (1, -1, 1, -1)])
@pytest.mark.parametrize("descending", [False, True])
def test_physical_rows_heights_prepare_in_order_and_restore(
    setup, directions, descending
):
    plan = multi_plan(setup)
    plan = replace(
        plan,
        sweeps=tuple(
            replace(
                sweep,
                signed_step_um=direction * 1.4,
                fast_end_um=direction * 12.6,
                height_um=30 - sweep.height_um if descending else sweep.height_um,
            )
            for sweep, direction in zip(plan.sweeps, directions)
        ),
    )
    setup.backend.motion_adapter.height_window_um = None
    setup.backend.motion_adapter.axis_windows_um = {}
    setup.backend.preflight(plan)
    for i, sweep in enumerate(plan.sweeps):
        spec = replace(
            setup.session.spec,
            sweep=sweep,
            position_index=i,
            stream=replace(setup.session.spec.stream, sweep_id=str(i)),
            destination_bounds=(4, 1, 1, 10),
        )
        session = setup.backend.create_session(spec, 8)
        setup.scan.closed = False
        session.prepare()
        program = setup.tiger.prepare_scan.call_args.args[1]
        assert program.expected_encoder_pulses == 10
        assert program.stop_mm == pytest.approx(directions[i] * 0.0133)
        assert setup.positions["Y"] == sweep.slow_um
        assert setup.positions["Z"] == sweep.height_um
        assert session.evidence["ni_program"]["expected_frames"] == 10
        assert session.evidence["position_index"] == i
        assert session.motion._transition_saved == {}
        setup.dcam.start_acquisition.assert_not_called()
        cleanup(session)
    assert setup.backend.confirmed_context()["ni_program"]["expected_frames"] == 10
    assert len(setup.backend.sessions) == 4


@pytest.mark.parametrize("axis,index", [("Y", 1), ("Z", 2)])
def test_cancel_during_transition_stops_and_restores_before_next_sweep(
    setup, axis, index
):
    plan = multi_plan(setup)
    setup.backend.motion_adapter.height_window_um = None
    setup.backend.motion_adapter.axis_windows_um = {}
    setup.backend.preflight(plan)
    session = setup.backend.create_session(
        replace(setup.session.spec, sweep=plan.sweeps[index]), 8
    )
    moving = [False]

    def move(moved_axis, value):
        assert moved_axis == axis
        moving[0] = True

    setup.tiger.move_axis.side_effect = move
    original = setup.tiger._scan_ack.side_effect

    def ack(command):
        if command == "HALT":
            moving[0] = False
        else:
            original(command)

    setup.tiger._scan_ack.side_effect = ack
    setup.tiger._scan_exchange.side_effect = lambda command, **kwargs: (
        ":A B"
        if command == f"RS {axis}?" and moving[0]
        else setup.exchange(command, **kwargs)
    )

    def cancel():
        if moving[0]:
            raise RuntimeError("cancelled during height transition")

    session.set_cancel_check(cancel)
    with pytest.raises(RuntimeError, match="cancelled"):
        session.prepare()
    assert axis in session.motion._transition_saved
    setup.tiger.prepare_scan.assert_not_called()
    setup.backend.daq.create_encoder_sweep.assert_not_called()
    with pytest.raises(RuntimeError, match="owns"):
        setup.backend.create_session(
            replace(setup.session.spec, sweep=plan.sweeps[3]), 8
        )
    assert setup.backend.recover()
    assert not session.motion._transition_saved
    setup.tiger._scan_ack.assert_any_call("HALT")
    assert len(setup.tiger.move_axis.call_args_list) == 1


def test_height_window_cannot_be_reset_by_second_preflight(setup):
    setup.backend.sessions.clear()
    setup.positions["Z"] = 1
    with pytest.raises(ValueError, match="preflight height window"):
        setup.backend.preflight(setup.plan)


@pytest.mark.parametrize("current", [-0.5, -0.1, 1500.1, 1500.5])
def test_height_readback_tolerance_passes_both_preflight_span_checks(setup, current):
    adapter = setup.backend.motion_adapter
    adapter.height_window_um = None
    adapter.axis_windows_um = {}
    adapter.motion["max_height_span_um"] = 1501
    adapter.motion["axis_max_span_um"] = {"Z": 1501}
    setup.positions["Z"] = current
    plan = multi_plan(setup)
    plan = replace(
        plan,
        sweeps=tuple(replace(s, height_um=s.height_index * 1500) for s in plan.sweeps),
    )
    setup.backend.preflight(plan)
    assert adapter.height_window_um == (-0.5, 1500.5)
    assert adapter.axis_windows_um["Z"] == (-0.5, 1500.5)
    # Rechecking never grows the frozen window or permits unplanned movement.
    setup.backend.preflight(plan)
    setup.positions["Z"] = 1500.6
    with pytest.raises(ValueError, match="span including current readback 1500.6"):
        setup.backend.preflight(plan)
    assert adapter.height_window_um == (-0.5, 1500.5)
    setup.tiger.move_axis.assert_not_called()


def test_stricter_physical_height_policy_still_rejects_preflight(setup):
    adapter = setup.backend.motion_adapter
    adapter.height_window_um = None
    adapter.axis_windows_um = {}
    adapter.motion["max_height_span_um"] = 1501
    adapter.motion["axis_max_span_um"] = {"Z": 30}
    plan = multi_plan(setup)
    with pytest.raises(
        ValueError,
        match="Physical Z travel.*planned span 30.*configured travel allowance 29",
    ):
        setup.backend.preflight(plan)
    setup.tiger.move_axis.assert_not_called()


def test_unknown_axis_mapping_rejects_rows(setup):
    setup.backend.sessions.clear()
    setup.backend.stage.axes_mapping["x"] = "Z"
    with pytest.raises(ValueError, match="Mapped"):
        setup.backend.preflight(setup.plan)


def test_xy_not_subject_to_height_cap(setup):
    setup.backend.sessions.clear()
    sweep = replace(
        setup.plan.sweeps[0], fast_start_um=8000, fast_end_um=8012.6, slow_um=-8000
    )
    setup.backend.preflight(replace(setup.plan, sweeps=(sweep,)))
    setup.tiger.move_axis.assert_not_called()


def test_transition_restore_failure_retains_owner_and_settings(setup):
    setup.positions["Y"] = 10
    setup.session.prepare()
    setup.session.motion._transition_saved = {"Z": {"BACKLASH": 0.01}}
    setup.session._stage_stopped = False
    setup.session.motion._stage_stopped = False
    with pytest.raises(RuntimeError, match="motor stop"):
        setup.session.motion._restore_transition_settings()
    original = setup.tiger._scan_ack.side_effect

    def fail_restore(command):
        if command == "BACKLASH Z=0.010000":
            raise RuntimeError("restore rejected")
        original(command)

    setup.tiger._scan_ack.side_effect = fail_restore
    with pytest.raises(RuntimeError, match="restore rejected"):
        setup.backend.recover()
    assert setup.tiger._physical_sweep_owner is setup.session.motion
    assert setup.session.motion._transition_saved
    setup.tiger._scan_ack.side_effect = original
    assert setup.backend.recover()
    assert setup.session.motion._transition_saved == {}


@pytest.mark.parametrize("phase", ["transition", "armed"])
def test_nonfinite_row_readback_never_arms_hardware(setup, monkeypatch, phase):
    # Inject a read failure after the initial all-axis stationary check.
    monkeypatch.setattr(setup.session.motion, "_verify_stationary", lambda: None)
    values = iter([float("nan")] if phase == "transition" else [0.0, float("nan")])
    setup.tiger.get_axis_position_um.side_effect = lambda axis: (
        next(values) if axis == "Y" else setup.positions[axis]
    )
    with pytest.raises(RuntimeError, match="Nonfinite|not confirmed"):
        setup.session.prepare()
    setup.backend.daq.create_encoder_sweep.assert_not_called()
    setup.tiger.prepare_scan.assert_not_called()


@pytest.mark.parametrize("axis", list("XYZ"))
@pytest.mark.parametrize("phase", ["prepare", "arm_camera"])
def test_manual_inputs_must_remain_disabled(setup, axis, phase):
    if phase == "arm_camera":
        setup.session.prepare()
    original = setup.tiger._scan_exchange.side_effect
    setup.tiger._scan_exchange.side_effect = lambda command, **kw: (
        f":A {axis}=2" if command == f"J {axis}?" else original(command, **kw)
    )
    with pytest.raises(RuntimeError, match="joystick"):
        getattr(setup.session, phase)()
    setup.dcam.start_acquisition.assert_not_called()
    if phase != "arm_camera":
        setup.tiger.move_axis.assert_not_called()


def test_manual_input_preflight_reads_assignments_without_changing_them(setup):
    setup.manual_inputs.update(X=2, Y=3, Z=22)
    setup.backend.sessions.clear()
    setup.backend.preflight(setup.plan)
    assert setup.manual_inputs == {"X": 2, "Y": 3, "Z": 22}
    setup.tiger._scan_ack.assert_not_called()
    setup.tiger.move_axis.assert_not_called()


@pytest.mark.parametrize("value", ["nan", "invalid", "2.5"])
def test_unrestorable_manual_input_snapshot_never_changes_any_assignments(setup, value):
    setup.manual_inputs.update(X=2, Y=3, Z=22)
    exchange = setup.tiger._scan_exchange.side_effect
    setup.tiger._scan_exchange.side_effect = lambda command, **kwargs: (
        f":A Z={value}" if command == "J Z?" else exchange(command, **kwargs)
    )
    with pytest.raises(RuntimeError):
        setup.session.prepare()
    assert setup.manual_inputs == {"X": 2, "Y": 3, "Z": 22}
    setup.tiger._scan_ack.assert_not_called()
    setup.tiger.move_axis.assert_not_called()
    setup.dcam.start_acquisition.assert_not_called()


@pytest.mark.parametrize(
    "original", [{"X": 2, "Y": 3, "Z": 22}, {"X": 0, "Y": 3, "Z": 0}]
)
@pytest.mark.parametrize("success", [False, True])
def test_manual_inputs_restore_exact_assignments_only_after_cleanup_and_return(
    setup, original, success
):
    setup.manual_inputs.update(original)
    session = setup.session
    session.prepare()
    assert setup.manual_inputs == dict.fromkeys("XYZ", 0)
    session.arm_camera()
    session.inhibit_outputs()
    session.stop_stage()
    session.stop_camera()
    session.restore_camera()
    session.restore_daq()
    session.restore_stage()
    assert setup.manual_inputs == dict.fromkeys("XYZ", 0)
    if success:
        setup.positions["X"] = 5
        session._natural = session.motion._natural = True
        move = setup.tiger.move_axis.side_effect

        def return_move(axis, value):
            assert setup.manual_inputs == dict.fromkeys("XYZ", 0)
            move(axis, value)

        setup.tiger.move_axis.side_effect = return_move
    session.finalize_position(success=success)
    assert setup.manual_inputs == dict.fromkeys("XYZ", 0)
    session.restore_polling()
    assert setup.manual_inputs == original
    assert session.evidence["manual_inputs"] == {
        "saved_assignments": original,
        "disabled_verified": True,
        "restored_assignments": original,
    }
    writes = setup.tiger._scan_ack.call_count
    session.restore_polling()
    assert setup.tiger._scan_ack.call_count == writes
    assert not any(
        "SS" in call.args[0] for call in setup.tiger._scan_ack.call_args_list
    )


def test_partial_manual_input_disable_failure_retains_snapshot_for_cleanup(setup):
    original = {"X": 2, "Y": 3, "Z": 22}
    setup.manual_inputs.update(original)
    acknowledge = setup.tiger._scan_ack.side_effect

    def lost_ack(command):
        acknowledge(command)
        if command == "J Y=0":
            raise RuntimeError("acknowledgement lost after write")

    setup.tiger._scan_ack.side_effect = lost_ack
    with pytest.raises(RuntimeError, match="acknowledgement lost"):
        setup.session.prepare()
    assert setup.session.motion._manual_inputs_saved == original
    setup.tiger.move_axis.assert_not_called()
    setup.dcam.start_acquisition.assert_not_called()
    setup.tiger._scan_ack.side_effect = acknowledge
    assert setup.backend.recover()
    assert setup.manual_inputs == original


@pytest.mark.parametrize("failure", ["write", "readback"])
def test_manual_input_restore_failure_disables_inputs_and_retains_owner_for_recovery(
    setup, failure
):
    original = {"X": 2, "Y": 3, "Z": 22}
    setup.manual_inputs.update(original)
    setup.session.prepare()
    acknowledge = setup.tiger._scan_ack.side_effect

    def reject_restore(command):
        if command == "J Y=3":
            if failure == "write":
                raise RuntimeError("restore rejected")
            return  # ACK received but controller did not apply the assignment.
        acknowledge(command)

    setup.tiger._scan_ack.side_effect = reject_restore
    with pytest.raises(RuntimeError, match="joystick restoration"):
        cleanup(setup.session)
    assert setup.manual_inputs == dict.fromkeys("XYZ", 0)
    assert setup.session.motion._manual_inputs_saved == original
    assert setup.tiger._physical_sweep_owner is setup.session.motion
    assert not setup.session.restored
    setup.tiger._scan_ack.side_effect = acknowledge
    assert setup.backend.recover()
    assert setup.manual_inputs == original
    assert not setup.session.motion._manual_inputs_saved


def test_manual_inputs_stay_disabled_when_camera_cleanup_is_unconfirmed(setup):
    setup.manual_inputs.update(X=2, Y=3, Z=22)
    setup.session.prepare()
    setup.session.arm_camera()
    setup.session.inhibit_outputs()
    setup.session.stop_stage()
    with pytest.raises(RuntimeError):
        setup.session.restore_stage()
    with pytest.raises(RuntimeError):
        setup.session.restore_polling()
    assert setup.manual_inputs == dict.fromkeys("XYZ", 0)
    assert setup.tiger._physical_sweep_owner is setup.session.motion


def test_changed_height_blocks_even_the_first_row_move(setup):
    setup.positions.update(Y=10, Z=1)
    with pytest.raises(RuntimeError, match="travel window"):
        setup.session.prepare()
    setup.tiger.move_axis.assert_not_called()
    setup.backend.daq.create_encoder_sweep.assert_not_called()


def test_cancel_before_fast_approach_does_not_start_motion(setup):
    setup.session._stage_stopped = True
    setup.session.motion._stage_stopped = True

    def cancel():
        raise RuntimeError("cancelled before approach")

    setup.session.set_cancel_check(cancel)
    with pytest.raises(RuntimeError, match="cancelled"):
        setup.session.motion._move_position(5, start=0)
    setup.tiger.move_axis.assert_not_called()
    assert setup.session.motion._position_speed_saved == 1.34
    setup.session.motion._restore_position_speed()
    assert setup.session.motion._position_speed_saved is None


def test_cancel_before_ni_creation_drains_without_fabricating_counts(setup):
    session = setup.session
    assert session.ni is None and not session._capture_started
    session.inhibit_outputs()
    observations = [session.collect_status(8) for _ in range(10)]
    assert observations[-1].camera_done
    assert observations[-1].camera_frames == 0
    assert observations[-1].position_events is None
    assert observations[-1].frame_launches is None
    assert observations[-1].exposure_events is None
    setup.camera.get_frame_receipts.assert_not_called()
    setup.backend.daq.create_encoder_sweep.assert_not_called()


def test_cancel_during_successful_return_finishes_guarded_cleanup(setup):
    session = drained_natural_session(setup)
    setup.positions["X"] = 3
    check = MagicMock(side_effect=RuntimeError("cancel requested"))
    session.set_cancel_check(check)
    session.finalize_position(success=True)
    check.assert_not_called()
    assert session._check_cancel is check
    assert session.motion._position_speed_saved is None
    assert session.evidence["return_final_error_um"] == 0
    session.restore_polling()
    assert session.restored


def test_physical_z_limit_survives_remapping_z_to_fast_scan(setup):
    """An operator motor limit follows Tiger Z, rather than the height role."""
    setup.backend.stage.axes_mapping = {"z": "Z", "x": "Y", "y": "X"}
    backend = PhysicalEncoderBackend(
        camera=setup.camera,
        stage=setup.backend.stage,
        daq=setup.backend.daq,
        instrument=setup.backend.requested_instrument.to_dict(),
        operating_point=setup.backend.point,
        scope_only=True,
        controller_exclusive=True,
    )
    first = setup.plan.sweeps[0]
    plan = replace(
        setup.plan,
        sweeps=(
            first,
            replace(first, sweep_id=1, fast_start_um=2500, fast_end_um=2512.6),
        ),
    )
    with pytest.raises(ValueError, match="Physical Z travel"):
        backend.preflight(plan)
    setup.tiger.move_axis.assert_not_called()


def test_transition_allows_finite_slow_axis_settling(setup, monkeypatch):
    """Slow-axis servo settling gets a finite allowance beyond travel time."""
    motion = setup.session.motion
    waiter = MagicMock()
    monkeypatch.setattr(motion, "_wait_position", waiter)
    motion._move_transition("Y", 300, start=0)
    waiter.assert_called_once_with(300, start=0, timeout=pytest.approx(13), axis="Y")
    assert motion._transition_saved == {}


@pytest.mark.parametrize("setup", [2000.0], indirect=True)
@pytest.mark.parametrize("direction", [-1, 1])
def test_pair_run_in_readback_and_encoder_boundary(setup, direction: int) -> None:
    """Keep the planned boundary and align only the transmitted encoder line."""
    from navigate.model.physical_pair import PAIR_APPROACH_LEAD_UM

    motion = setup.session.motion
    motion.fixed_axes = True
    motion.approach_lead_um = PAIR_APPROACH_LEAD_UM
    motion.motion.update(extra_margin_um=10, acceleration_ms=84)
    sweep = replace(
        motion.spec.sweep,
        fast_start_um=0.037,
        fast_end_um=0.037 + direction * 12.6,
        speed_um_s=52.5,
        signed_step_um=direction * 1.4,
    )
    motion.spec = replace(motion.spec, sweep=sweep)
    motion.prepare()
    program = setup.tiger.prepare_scan.call_args.args[1]
    assert motion.spec.sweep.fast_start_um == 0.037
    assert motion.evidence["fast_axis_command_quantization"][
        "shift_um"
    ] == pytest.approx(0.003)
    assert program.start_mm == pytest.approx(0.000040)
    assert program.stop_mm == pytest.approx((0.040 + direction * 13.3) / 1000)
    events = setup.tiger.mock_calls
    resets = [
        i
        for i, (name, args, _) in enumerate(events)
        if name == "_scan_ack" and args == ("ES X-",)
    ]
    first_move = next(i for i, (name, _, _) in enumerate(events) if name == "move_axis")
    assert len(resets) == 1 and resets[0] < first_move
    assert motion.evidence["fast_sync_reset_before_approach"]
    assert program.expected_encoder_pulses == 10
    assert program.settling_ms == 2000
    approach = motion.evidence["fast_approach"]
    assert approach["run_in_um"] == pytest.approx(109.41)
    assert approach["requested_lead_um"] == 8
    assert 8 <= approach["measured_lead_um"] < 8.1
    assert (sweep.fast_start_um - setup.positions["X"]) * direction > 117.4
    setup.positions["X"] += direction * 0.3
    motion.verify_ready()
    assert 7.7 <= approach["measured_lead_um"] < 7.8
    motion.motion["extra_margin_um"] = 7.5
    with pytest.raises(RuntimeError, match="reserved approach margin"):
        motion.start()
    setup.scan.start.assert_not_called()


@pytest.mark.parametrize("failure", ["version", "busy", "ack"])
def test_pair_sync_reset_failure_blocks_preposition(setup, failure: str) -> None:
    motion = setup.session.motion
    motion.fixed_axes = True
    tiger = setup.tiger
    if failure == "version":
        tiger.discover_scan_capabilities.return_value.firmware_version = "v3.45"
    elif failure == "busy":
        tiger.scan_state.return_value = "b"
    else:
        original = tiger._scan_ack.side_effect

        def reject_reset(command: str) -> None:
            if command == "ES X-":
                raise RuntimeError("SYNC reset not acknowledged")
            original(command)

        tiger._scan_ack.side_effect = reject_reset
    with pytest.raises(RuntimeError, match="SYNC reset"):
        motion.prepare()
    tiger.move_axis.assert_not_called()
    tiger.prepare_scan.assert_not_called()
    assert "fast_sync_reset_before_approach" not in motion.evidence


@pytest.mark.parametrize("setup", [2000.0], indirect=True)
def test_pair_records_only_first_position_polled_after_sync(setup) -> None:
    motion = setup.session.motion
    motion.fixed_axes = True
    motion.approach_lead_um = 2.0
    motion.motion["extra_margin_um"] = 10
    setup.session.prepare()
    sweep = setup.session.spec.sweep
    assert motion.poll_idle()
    assert "first_sync_poll_fast_um" not in motion.evidence
    first = setup.positions["X"]
    assert motion.poll_idle(sync_observed=True)
    setup.positions["X"] = sweep.fast_start_um
    assert motion.poll_idle(sync_observed=True)
    assert motion.evidence["first_sync_poll_fast_um"] == first


@pytest.mark.parametrize("setup", [2000.0], indirect=True)
def test_pair_approach_lead_is_bounded_and_preserves_imaging_start(setup):
    motion = setup.session.motion
    motion.approach_lead_um = 2.0
    motion.fixed_axes = True
    motion.motion["extra_margin_um"] = 10
    setup.session.prepare()
    program = setup.tiger.prepare_scan.call_args.args[1]
    sweep = setup.session.spec.sweep
    assert program.start_mm == pytest.approx(sweep.fast_start_um / 1000)
    lead = abs(setup.positions["X"] - sweep.fast_start_um) - motion.backend._run_in_um(
        sweep
    )
    assert 2 <= lead < 2.1
    assert round(setup.positions["X"], 1) == setup.positions["X"]
    motion.approach_lead_um = 11
    with pytest.raises(ValueError, match="reserved margin"):
        motion._position_for_scan()
    setup.positions["Y"] = sweep.slow_um + 0.8
    assert motion.poll_idle()
    assert motion.evidence["fixed_axis_readback_um"]["Y"] == [setup.positions["Y"]] * 2
    setup.positions["Y"] = sweep.slow_um + 1.2
    with pytest.raises(RuntimeError, match="Fixed Y"):
        motion.poll_idle()
    with pytest.raises(RuntimeError, match="Fixed Y"):
        motion.poll_idle(imaging=True)
    assert motion.poll_idle(retracing=True)
    with patch.object(
        motion.backend, "_limits", return_value=(sweep.slow_um - 1, sweep.slow_um + 1)
    ):
        with pytest.raises(RuntimeError, match="calibrated stage limits"):
            motion.poll_idle(retracing=True)
    setup.positions["Y"] = sweep.slow_um + 1.6
    with pytest.raises(RuntimeError, match="Fixed Y"):
        motion.poll_idle(retracing=True)
    setup.positions["Y"] = sweep.slow_um
    cleanup(setup.session)


def test_refused_shared_dcam_restart_leaves_recovery_possible(setup) -> None:
    from navigate.model.devices.camera.quest_slab import DCAMRestartRefused

    setup.camera.camera_parameters = {"reinitialize_on_restart": True}
    setup.camera._capture_started_before = True
    setup.dcam.reinitialize.side_effect = DCAMRestartRefused("other camera open")
    session = setup.session
    session.prepare()
    with pytest.raises(DCAMRestartRefused):
        session.arm_camera()
    setup.camera.arm_frame_receipts.assert_not_called()
    session.stop_camera()
    session.restore_camera()
    assert session._camera_restored


@pytest.mark.parametrize("setup", [2000.0], indirect=True)
def test_pair_retrace_verified_and_restored_on_start_failure(setup):
    motion = setup.session.motion
    motion.retrace_percent = 10.0
    setup.session.prepare()
    assert setup.exchange("1SCANR R?") == ":A R=10.0"
    setup.tiger._scan_ack("1SCANR R=55")
    with pytest.raises(RuntimeError, match="retrace changed"):
        motion.start()
    setup.scan.start.assert_not_called()
    cleanup(setup.session)
    assert setup.exchange("1SCANR R?") == ":A R=67.0"
    assert motion.evidence["retrace_percent"]["restored"] == 67


def test_retrace_restore_retry_after_lost_ack(setup):
    motion = setup.session.motion
    motion.retrace_percent = 10.0
    setup.session.prepare()
    motion.stop(natural=False)
    ack = setup.tiger._scan_ack.side_effect

    def fail_restore(command):
        if command.startswith("1SCANR R=67"):
            raise TimeoutError("lost ack")
        ack(command)

    setup.tiger._scan_ack.side_effect = fail_restore
    with pytest.raises(TimeoutError, match="lost ack"):
        motion.restore()
    assert not motion._stage_restored
    setup.tiger._scan_ack.side_effect = ack
    motion.restore()
    assert setup.exchange("1SCANR R?") == ":A R=67.0"


@pytest.mark.parametrize("delta", [0.3, 0.6])
def test_pair_drift_only_corrected_before_preparation(setup, delta):
    motion = setup.session.motion
    motion.evidence["fast_approach"] = {}
    setup.positions["X"] = delta
    if delta > 0.5:
        with pytest.raises(RuntimeError, match="correction window"):
            motion._settle_pair_approach(0.0)
        setup.tiger.move_axis.assert_not_called()
    else:
        motion._settle_pair_approach(0.0)
        setup.tiger.move_axis.assert_called_once_with("X", 0.0)
        assert motion.evidence["fast_approach"]["corrections"] == 1
        motion.evidence["fast_approach"]["target_um"] = 0.0
        setup.positions["X"] = 0.4
        with pytest.raises(RuntimeError, match="approach tolerance"):
            motion._verify_approach()
        assert setup.tiger.move_axis.call_count == 1


@pytest.mark.parametrize(
    "drift,samples,allow",
    [
        (0.4, [0.0, 0.1], True),
        (-0.5, [-0.2, 0.0], True),
        (0.6, [0.0, 0.0], False),
        (0.4, None, False),
        (0.4, [-0.4, 0.2], False),
    ],
)
def test_retrace_correction_only_after_clean_stationary_row(
    setup, drift, samples, allow
):
    motion = setup.session.motion
    motion.fixed_axes = True
    motion._claimed = motion._natural = True
    motion._stage_stopped = motion._stage_restored = True
    target = motion.spec.sweep.slow_um
    setup.positions["Y"] = target + drift
    setup.positions["Z"] = motion.spec.sweep.height_um
    if samples:
        motion.evidence["imaging_row_range_um"] = [
            target + offset for offset in samples
        ]
    if allow:
        motion.restore_pair_row()
        setup.tiger.move_axis.assert_called_once_with("Y", target * 10)
        assert motion.evidence["transitions"][-1]["speed_mm_s"] == 0.010
        assert not motion._transition_saved
        assert motion._stage_restored
    else:
        with pytest.raises(RuntimeError, match="drift"):
            motion.restore_pair_row()
        setup.tiger.move_axis.assert_not_called()


def test_retrace_correction_refuses_unstopped_or_changed_height(setup):
    motion = setup.session.motion
    motion.fixed_axes = True
    with pytest.raises(RuntimeError, match="stopped"):
        motion.restore_pair_row()
    motion._claimed = motion._natural = True
    motion._stage_stopped = motion._stage_restored = True
    setup.positions["Z"] = motion.spec.sweep.height_um + 0.4
    with pytest.raises(ValueError, match="Height changed"):
        motion.restore_pair_row()
    setup.tiger.move_axis.assert_not_called()


def test_approach_cancels_before_micro_correction(setup):
    motion = setup.session.motion
    motion.evidence["fast_approach"] = {}
    setup.positions["X"] = 0.3
    check = MagicMock(side_effect=[None, RuntimeError("cancelled")])
    motion.set_cancel_check(check)
    with pytest.raises(RuntimeError, match="cancelled"):
        motion._settle_pair_approach(0.0)
    setup.tiger.move_axis.assert_not_called()


def test_approach_does_not_chase_a_persistent_offset(setup):
    motion = setup.session.motion
    motion.evidence["fast_approach"] = {}
    setup.positions["X"] = 0.3
    motion._move_position = MagicMock()
    with pytest.raises(RuntimeError, match="did not settle"):
        motion._settle_pair_approach(0.0)
    motion._move_position.assert_called_once_with(0.0, start=0.3)


def test_interrupted_pair_row_stops_before_restoring_settings(setup) -> None:
    """Exercise the ASI correction path with an interrupted, busy Y motor."""
    from navigate.model.physical_pair import PairSession

    motion = setup.session.motion
    motion.fixed_axes = True
    motion._claimed = motion._natural = True
    motion._stage_stopped = motion._stage_restored = True
    motion.evidence["imaging_row_range_um"] = [0.0, 0.0]
    setup.positions["Y"] = 0.4
    setup.tiger._physical_sweep_owner = motion
    pair = object.__new__(PairSession)
    pair.motion = motion
    pair.evidence = motion.evidence
    pair.inhibited = pair.natural = pair.stopped = pair.stage_restored = True
    pair.members = {}
    pair.backend = MagicMock()
    pair.specs = [setup.session.spec]
    original = setup.tiger._scan_ack.side_effect
    busy = False

    def interrupt(axis: str, target: float) -> None:
        nonlocal busy
        assert axis == "Y" and target == 0
        busy = True
        raise TimeoutError("interrupted while correcting Y")

    def ack(command: str) -> None:
        nonlocal busy
        if command == "HALT":
            busy = False
        assert not busy
        original(command)

    setup.tiger.move_axis.side_effect = interrupt
    setup.tiger._scan_ack.side_effect = ack
    setup.tiger._scan_exchange.side_effect = lambda cmd, **kw: (
        ":A B" if busy and cmd == "RS Y?" else setup.exchange(cmd, **kw)
    )
    with pytest.raises(TimeoutError, match="correcting Y"):
        pair.finalize_position(success=True)
    assert not busy and pair.stopped and pair.stage_restored
    assert not motion._transition_saved
    assert motion.evidence["host_stop_issued"]
    assert setup.exchange("S Y?") == ":A Y=1.34"
    setup.tiger.move_axis.assert_called_once_with("Y", 0)


@pytest.mark.parametrize("move_axes", [False, True])
def test_paired_motion_only_moves_explicit_volume_axes(setup, move_axes: bool) -> None:
    """A live stage readback alone must never grant transition permission."""
    plan = multi_plan(setup)
    adapter = setup.backend.motion_adapter
    adapter.height_window_um = None
    adapter.axis_windows_um = {}
    setup.backend.preflight(plan)
    motion = setup.session.motion
    motion.spec = replace(motion.spec, sweep=plan.sweeps[-1])
    motion.fixed_axes = True
    if move_axes:
        motion.transition_axes = frozenset(("Y", "Z"))
        motion.prepare()
        assert setup.positions["Y"] == 20
        assert setup.positions["Z"] == 30
        assert not motion._transition_saved
        assert [value["axis"] for value in motion.evidence["transitions"]] == ["Y", "Z"]
    else:
        with pytest.raises(ValueError, match="Fixed Y"):
            motion.prepare()
        setup.tiger.move_axis.assert_not_called()
    motion.stop(natural=False)
    motion.restore()
    motion.release()


@pytest.mark.parametrize("sign", [-1, 1])
def test_pair_scanr_aligns_fractional_count_without_changing_pulse_budget(
    setup, sign: int
) -> None:
    from navigate.model.devices.APIs.asi.scan_protocol import ScanProgram

    motion = setup.session.motion
    p = ScanProgram(
        sign * 21.343871713,
        sign * 21.410371713,
        0.0525,
        (-30, 30),
        encoder_divider=140,
        expected_encoder_pulses=48,
    )
    assert motion._encoder_aligned_program(p) is p
    motion.fixed_axes = True
    q = motion._encoder_aligned_program(p)
    assert q.start_mm == sign * 21.34387
    assert q.stop_mm == pytest.approx(sign * 21.41037, abs=1e-12)
    assert q.stop_mm - q.start_mm == pytest.approx(p.stop_mm - p.start_mm, abs=1e-12)
    assert q.expected_encoder_pulses == 48
    assert motion.evidence["fast_axis_command_quantization"][
        "shift_um"
    ] == pytest.approx(-sign * 0.001713)


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("mode", ["interleaved", "path_a", "path_b"])
def test_paired_native_staging_preserves_groups_and_retrace(
    setup, monkeypatch, tmp_path, direction: int, mode: str
) -> None:
    """Compile paired raster commands with an emulated Tiger at both signs."""
    from navigate.model.devices.stage import slab_asi
    from navigate.model.slab_acquisition import _normalize
    from navigate.tools.simulate_dual_slab import example_settings
    from navigate.tools.slab_geometry import plan_sweep_groups

    settings = example_settings(tmp_path, mode=mode, direction=direction)
    for axis in settings["calibration"]["axes"]:
        axis["limits_um"] = [-5000, 5000]
    _, plan = _normalize(settings)
    groups = plan_sweep_groups(plan)[:2]
    specs = tuple(
        replace(
            setup.session.spec,
            sweep=plan.sweeps[index],
            destination_bounds=(4, 1, 1, 1000),
        )
        for group in groups
        for index in group
    )
    adapter = setup.backend.motion_adapter
    adapter.plan = plan
    adapter.logical = dict(fast="x", slow="y", height="z")
    adapter.motion.update(extra_margin_um=10, acceleration_ms=84)
    adapter.native = True
    adapter.set_settling_time(2000)
    adapter.height_window_um = (-50, 50)
    adapter.axis_windows_um = {"Z": (-50, 50)}
    setup.scan.travel_envelope_mm = (-1, 1)
    seen = []

    def stage(tiger, fast, slow, program, *, terminal_margin_mm):
        seen.append(program)
        setup.scan.program = program.fast
        return setup.scan

    monkeypatch.setattr(slab_asi, "stage_native_raster", stage)
    motion = adapter.create_session(specs, {"return_samples": []})
    motion.fixed_axes = True
    motion.approach_lead_um = 8
    motion.retrace_percent = 10
    motion.transition_axes = frozenset(("Y", "Z"))
    motion.prepare()
    motion.verify_ready()
    assert seen[0].line_sweep_ids == tuple(
        tuple(str(plan.sweeps[i].sweep_id) for i in g) for g in groups
    )
    assert seen[0].fast.settling_ms == 2000
    assert motion.evidence["fast_sync_reset_before_approach"]
    motion.start()
    setup.scan.start.assert_called_once_with(receivers_ready=True)
    assert motion.evidence["retrace_percent"]["armed"] == 10
    setup.positions.update(Y=specs[-1].sweep.slow_um, X=0)
    motion.poll_idle(imaging=True)
    setup.positions["Z"] += 1
    with pytest.raises(RuntimeError, match="Fixed Z"):
        motion.poll_idle(imaging=True)
    motion.stop(natural=False)
    motion.restore()
    motion.release()
    assert motion.evidence["retrace_percent"]["restored"] == 67


@pytest.mark.parametrize(
    "response", ["transient", "persistent", "foreign", "malformed", "drift"]
)
def test_pair_approach_only_waits_for_owned_row_servo(setup, response: str) -> None:
    motion = setup.session.motion
    motion.evidence.update(fast_approach={}, transitions=[{"axis": "Y"}])
    setup.positions.update(
        X=0.0, Y=motion.spec.sweep.slow_um, Z=motion.spec.sweep.height_um
    )
    if response == "drift":
        setup.positions["Y"] += 0.4
    exchange = setup.tiger._scan_exchange.side_effect
    calls = 0

    def status(cmd: str, **kwargs) -> str:
        nonlocal calls
        if cmd == "RS Z?" and response == "foreign":
            return ":A B"
        if cmd == "RS Y?":
            calls += 1
            if response == "malformed":
                return "?"
            if calls == 1 or response == "persistent":
                return ":A B"
        return exchange(cmd, **kwargs)

    setup.tiger._scan_exchange.side_effect = status
    if response == "transient":
        motion._settle_pair_approach(0.0)
        assert motion.evidence["fast_approach"]["row_busy_polls"] == 1 and calls > 1
    else:
        with pytest.raises(
            RuntimeError, match="drift|busy or unreadable|did not settle"
        ):
            motion._settle_pair_approach(0.0)
    setup.tiger.move_axis.assert_not_called()
