"""Software acceptance tests; these do not establish physical motion or timing."""

from copy import deepcopy
from dataclasses import replace
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.device_startup_functions import start_device
from navigate.model.devices.stage import slab_zaber as module
from navigate.model.frame_pipeline import FrameStream
from navigate.model.physical_sweep import PhysicalEncoderBackend, PhysicalEncoderSession
from navigate.model.slab_device_interfaces import (
    SlabStageAdapter,
    make_slab_adapters,
    register_slab_adapter,
    resolve_slab_stage,
)
from navigate.model.sweep_contract import SweepSpec
from navigate.tools.slab_calibration import AxisCalibration, AxisRoles
from test.model.devices.stages.test_zaber import configuration, sdk  # noqa: F401
from test.model.slab_instrument_helpers import instrument, inventory
from test.model.test_synthetic_slab_acquisition import make_slab


class Clock:
    """Advance deterministic settlement deadlines without wall-clock waits."""

    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def profile_data():
    """Describe motion commissioning only; NI identities are test fixtures."""
    data = instrument().to_dict()
    data["stage"] = {
        "adapter": "zaber",
        "axes": {"fast": "x", "slow": "y", "height": "z"},
        "fixed_height_um": 0.0,
        "encoder_output": "unqualified",
        "encoder_counts_per_mm": 1000000,
        "adapter_settings": {
            "controller_serial_number": "157208",
            "peripheral_serial_numbers": {"x": "157460", "y": "157459"},
            "run_in_s": 3.0,
            "settle_time_s": 0.2,
            "settle_timeout_s": 2.0,
            "position_tolerance_um": 0.3,
            "stationary_tolerance_um": 0.02,
            "following_error_limit_um": 120.0,
            "speed_tolerance_ppm": 25.0,
        },
    }
    data["motion"].update(
        extra_margin_um=5.0,
        return_speed_um_s=10000.0,
        row_speed_um_s=10000.0,
        height_speed_um_s=100.0,
        axis_max_span_um={"1": 300000.0, "2": 300000.0},
    )
    data["timing"]["operating_points"] = [
        dict(
            spacing_um=1.4, nominal_interval_ms=100.0, speed_um_s=14.0, exposure_ms=5.0
        )
    ]
    return data


def plan_for(*, speed=14.0, direction=1, fast="x"):
    source = make_slab()
    slow = "y" if fast == "x" else "x"
    calibration = replace(
        source.calibration,
        axes=(
            AxisCalibration("x", (1, 0, 0), (0, 300000)),
            AxisCalibration("y", (0, 1, 0), (0, 300000)),
            AxisCalibration("z", (0, 0, 1), (-1000, 1000)),
        ),
        roles=AxisRoles(fast, slow, "z"),
        encoder_step_um=0.001,
    )
    sweep = replace(
        source.sweeps[0],
        view=replace(source.sweeps[0].view, shape=(2304, 4096)),
        frame_count=10,
        valid_frame_start=0,
        valid_frame_stop=10,
        fast_start_um=150000.0,
        fast_end_um=150000.0 + direction * 12.6,
        signed_step_um=direction * 1.4,
        speed_um_s=speed,
        slow_um=200000.0 if slow == "y" else 100000.0,
        height_um=0,
        focus_um=None,
    )
    return replace(source, calibration=calibration, sweeps=(sweep,))


def spec_for(plan):
    return SweepSpec(
        plan.sweeps[0],
        FrameStream("zaber-test", "0", 0, "000473"),
        "encoder",
        100000000,
        0,
        0,
        (1, 1, 1, 10),
    )


@pytest.fixture
def bench(sdk, monkeypatch):
    """Real driver/factory/adapter, emulated vendor I/O and separate encoders."""
    clock = Clock()
    monkeypatch.setattr(module, "time", clock)
    units = sys.modules["zaber_motion"].Units
    units.VELOCITY_MICROMETRES_PER_SECOND = "um/s"
    units.ACCELERATION_MICROMETRES_PER_SECOND_SQUARED = "um/s2"
    units.TIME_SECONDS = "s"
    settings = [
        dict(
            maxspeed=100000.0,
            **{
                "motion.accelonly": 1000000.0,
                "motion.decelonly": 1000000.0,
                "motion.accel.ramptime": 0.0,
                "limit.min": 0.0,
                "limit.max": 300000.0,
                "knob.enable": 0,
            },
        )
        for _ in range(2)
    ]
    tuning = {"gain": 23}
    saved = deepcopy(settings)
    positions = [100000.0, 200000.0]
    offsets = [0.0, 0.0]
    busy = [False, False]
    for index, axis in enumerate(sdk.axes):
        axis.peripheral_serial_number = (157460, 157459)[index]
        axis.get_position.side_effect = lambda unit="um", i=index: positions[i]
        axis.is_busy.side_effect = lambda i=index: busy[i]
        axis.warnings.get_flags.return_value = set()
        axis.settings.get.side_effect = lambda key, unit=None, i=index: (
            positions[i] + (offsets[i]() if callable(offsets[i]) else offsets[i])
            if key == "encoder.pos"
            else settings[i][key]
        )
        axis.settings.convert_to_native_units.side_effect = (
            lambda key, value, unit: value * (1000 if key == "pos" else 1638.4)
        )
        axis.settings.convert_from_native_units.side_effect = (
            lambda key, value, unit: value / (1000 if key == "pos" else 1638.4)
        )

        def command(text, i=index):
            words = text.split()
            assert len(words) == 4 and words[:2] == ["move", "abs"]
            positions[i] = int(words[2]) / 1000

        axis.generic_command.side_effect = command
        axis.stop.side_effect = lambda *, wait_until_idle, i=index: busy.__setitem__(
            i, False
        )
    sdk.device.firmware_version = SimpleNamespace(major=7, minor=62)
    sdk.device.triggers.get_enabled_states.return_value = []
    sdk.device.get_state.side_effect = lambda: json.dumps({"settings": settings})
    tuner = SimpleNamespace(
        get_tuning=lambda paramset: SimpleNamespace(to_dict=lambda: dict(tuning)),
        get_startup_paramset=lambda: "A",
    )
    sys.modules["zaber_motion.ascii"].ServoTuner = lambda axis: tuner
    sys.modules["zaber_motion.ascii"].ServoTuningParamset = SimpleNamespace(LIVE="live")
    stage = start_device("scope", configuration(), "stage")

    def adapter(data=None):
        return module.ZaberSlabStageAdapter(
            stage=stage,
            profile=SlabInstrument.from_dict(data or profile_data()),
            controller_exclusive=True,
        )

    result = SimpleNamespace(
        sdk=sdk,
        clock=clock,
        settings=settings,
        tuning=tuning,
        stage=stage,
        positions=positions,
        offsets=offsets,
        busy=busy,
        adapter=adapter,
    )
    yield result
    # Simulated recovery only, so tests of retained ownership can fail safely.
    settings[:] = saved
    tuning["gain"] = 23
    offsets[:] = [0.0, 0.0]
    busy[:] = [False, False]
    for axis in sdk.axes:
        axis.warnings.get_flags.return_value = set()
        axis.stop.side_effect = None
    owner = stage.controller.slab_owner
    if owner is not None:
        owner.stop(natural=False)
        owner.restore()
        owner.release()
    stage.close()


def prepared(bench, plan=None):
    plan = plan or plan_for()
    adapter = bench.adapter()
    adapter.preflight(plan, native=False)
    session = adapter.create_session((spec_for(plan),), {})
    session.prepare()
    return adapter, session


def assert_no_settings_writes(bench):
    for axis in bench.sdk.axes:
        axis.settings.set.assert_not_called()
        axis.set_state.assert_not_called()
        axis.move_absolute.assert_not_called()
    bench.sdk.device.set_state.assert_not_called()


def test_passive_preflight_and_truthful_fixed_height_context(bench):
    adapter = bench.adapter()
    adapter.preflight(plan_for(), native=False)
    context = adapter.confirmed_context()
    assert context["axis_bindings"] == {"fast": 1, "slow": 2}
    assert context["fixed_height_um"] == 0
    assert not context["height_readback_available"]
    assert not context["encoder_frame_events_supported"]
    assert len(context["settings_sha256"]) == 64
    for axis in bench.sdk.axes:
        axis.generic_command.assert_not_called()
        axis.stop.assert_not_called()
    assert_no_settings_writes(bench)


def test_slab_preflight_rejects_unapproved_initial_tuning_before_motion(
    bench, monkeypatch
):
    def mismatch():
        raise RuntimeError("Zaber servo profile mismatch: y.live.parameters.gain")

    monkeypatch.setattr(bench.stage._servo_profiles, "verify", mismatch)
    adapter = bench.adapter()
    with pytest.raises(RuntimeError, match="servo profile mismatch"):
        adapter.preflight(plan_for(), native=False)
    assert adapter.snapshot is None
    for axis in bench.sdk.axes:
        axis.generic_command.assert_not_called()
    assert_no_settings_writes(bench)


def test_changed_profile_after_preflight_rejects_prepare_without_claim(
    bench, monkeypatch
):
    adapter, plan = bench.adapter(), plan_for()
    adapter.preflight(plan, native=False)

    def mismatch():
        raise RuntimeError("Zaber servo profile mismatch")

    monkeypatch.setattr(bench.stage._servo_profiles, "verify", mismatch)
    session = adapter.create_session((spec_for(plan),), {})
    with pytest.raises(RuntimeError, match="profile mismatch"):
        session.prepare()
    assert bench.stage.controller.slab_owner is None
    for axis in bench.sdk.axes:
        axis.generic_command.assert_not_called()


@pytest.mark.parametrize("phase", ["sweep", "success_return"])
def test_unavailable_profile_blocks_new_motion_but_allows_stopped_cleanup(
    bench, monkeypatch, phase
):
    _, session = prepared(bench)
    if phase == "success_return":
        session.start()
        session.stop(natural=True)
        session.restore()
    for axis in bench.sdk.axes:
        axis.generic_command.reset_mock()

    def missing():
        raise FileNotFoundError("Approved profile is unavailable")

    monkeypatch.setattr(bench.stage._servo_profiles, "verify", missing)
    with pytest.raises(FileNotFoundError, match="profile is unavailable"):
        if phase == "sweep":
            session.start()
        else:
            session.finalize_position(success=True)
    session.stop(natural=False)
    session.restore()
    session.release()
    assert bench.stage.controller.slab_owner is None
    for axis in bench.sdk.axes:
        axis.generic_command.assert_not_called()
    assert_no_settings_writes(bench)


def test_repeated_preflight_cannot_walk_the_frozen_travel_window(bench):
    adapter, plan = bench.adapter(), plan_for()
    adapter.preflight(plan, native=False)
    approved = dict(adapter.windows)
    bench.positions[0] -= 100  # Still inside the originally approved window.
    adapter.preflight(plan, native=False)
    assert adapter.windows == approved
    bench.positions[0] -= 100
    with pytest.raises(RuntimeError, match="frozen travel window"):
        adapter.preflight(plan, native=False)


def test_refresh_identity_detects_a_replaced_peripheral_before_claim(bench):
    adapter, plan = bench.adapter(), plan_for()
    adapter.preflight(plan, native=False)
    bench.sdk.device.identify.side_effect = lambda: setattr(
        bench.sdk.axes[0], "peripheral_serial_number", 999
    )
    session = adapter.create_session((spec_for(plan),), {})
    with pytest.raises(ValueError, match="peripheral identity"):
        session.prepare()
    assert bench.stage.controller.slab_owner is None
    for axis in bench.sdk.axes:
        axis.generic_command.assert_not_called()


@pytest.mark.parametrize("fast", ["x", "y"])
@pytest.mark.parametrize("speed", [14.0, 1400.0])
@pytest.mark.parametrize("direction", [-1, 1])
def test_finite_bidirectional_velocity_preserves_tuning_and_returns_after_success(
    bench, fast, speed, direction
):
    data = profile_data()
    slow = "y" if fast == "x" else "x"
    data["stage"]["axes"].update(fast=fast, slow=slow)
    adapter = bench.adapter(data)
    plan = plan_for(fast=fast, speed=speed, direction=direction)
    before = deepcopy(bench.settings)
    origin = list(bench.positions)
    adapter.preflight(plan, native=False)
    evidence = {}
    session = adapter.create_session((spec_for(plan),), evidence)
    session.prepare()
    session.verify_ready()
    session.start()
    assert not session.poll_idle()  # IDLE is insufficient: observation interval.
    bench.clock.sleep(0.25)
    assert session.poll_idle()
    session.wait_until_stopped()
    session.stop(natural=True)
    for axis in bench.sdk.axes:
        axis.stop.assert_not_called()
    endpoint = list(bench.positions)
    session.restore()
    assert bench.positions == endpoint  # No return before durable-close callback.
    session.finalize_position(success=False)
    assert bench.positions == endpoint
    session.finalize_position(success=True)
    session.finalize_position(success=True)
    assert bench.positions == origin
    session.release()
    session.release()
    session.restore()
    session.stop(natural=True)
    session.wait_until_stopped()
    assert bench.stage.controller.slab_owner is None
    assert bench.settings == before and bench.tuning == {"gain": 23}
    command = next(r for r in evidence["motion_commands"] if r["phase"] == "sweep")
    assert command["speed_um_s"] == pytest.approx(speed, rel=25e-6)
    assert command["command"].split()[-1] == str(round(speed * 1638.4))
    assert len(command["command"].split()) == 4
    assert (
        len([r for r in evidence["motion_commands"] if r["phase"] == "success_return"])
        == 1
    )
    assert_no_settings_writes(bench)


@pytest.mark.parametrize(
    "fault,match",
    [
        ("identity", "identity"),
        ("unhomed", "referenced"),
        ("knob", "knob"),
        ("trigger", "triggers"),
        ("busy", "idle"),
        ("warning", "warnings"),
        ("limits", "non-finite"),
        ("firmware", "7.25"),
        ("mapping", "mapping"),
    ],
)
def test_preflight_rejects_unsafe_state_without_motion(bench, fault, match):
    adapter = bench.adapter()
    if fault == "identity":
        bench.sdk.device.serial_number = 999
    elif fault == "unhomed":
        bench.sdk.axes[0].is_homed.return_value = False
    elif fault == "knob":
        bench.settings[0]["knob.enable"] = 1
    elif fault == "trigger":
        bench.sdk.device.triggers.get_enabled_states.return_value = [
            SimpleNamespace(enabled=True)
        ]
    elif fault == "busy":
        bench.busy[0] = True
    elif fault == "warning":
        bench.sdk.axes[0].warnings.get_flags.return_value = {"FS"}
    elif fault == "limits":
        bench.settings[0]["limit.max"] = float("nan")
    elif fault == "firmware":
        bench.sdk.device.firmware_version.minor = 24
    elif fault == "mapping":
        bench.stage.axes_mapping = {"x": 2, "y": 1}
    with pytest.raises((ValueError, RuntimeError), match=match):
        adapter.preflight(plan_for(), native=False)
    for axis in bench.sdk.axes:
        axis.generic_command.assert_not_called()
        axis.stop.assert_not_called()
    assert bench.stage.controller.slab_owner is None


@pytest.mark.parametrize(
    "fault,match",
    [
        ("height", "height motion"),
        ("focus", "focus"),
        ("native", "native"),
        ("padding", "padded"),
        ("span", "excursion"),
        ("run_in", "run-in"),
        ("tiny_speed", "representable"),
        ("too_fast", "saved maximum"),
    ],
)
def test_plan_validation_covers_full_motion_envelope(bench, fault, match):
    data, plan = profile_data(), plan_for()
    sweep = plan.sweeps[0]
    if fault == "height":
        sweep = replace(sweep, height_um=1)
    elif fault == "focus":
        sweep = replace(sweep, focus_um=0)
    elif fault == "padding":
        sweep = replace(sweep, fast_start_um=1.0, fast_end_um=13.6)
    elif fault == "span":
        data["motion"]["axis_max_span_um"]["1"] = 10
    elif fault == "run_in":
        data["stage"]["adapter_settings"]["run_in_s"] = 1e-9
    elif fault == "tiny_speed":
        sweep = replace(sweep, speed_um_s=0.0001)
    elif fault == "too_fast":
        data["motion"]["return_speed_um_s"] = 200000
    plan = replace(plan, sweeps=(sweep,))
    with pytest.raises(ValueError, match=match):
        bench.adapter(data).preflight(plan, native=fault == "native")
    assert_no_settings_writes(bench)


def test_shared_controller_excludes_peer_moves_stop_close_and_monitor(bench):
    adapter, session = prepared(bench)
    peer = start_device("scope", configuration(), "stage")
    try:
        assert not peer.move_axis_absolute("x", 100001)
        for action in (
            peer.stop,
            peer.close,
            bench.stage.close,
            bench.stage.controller.close,
        ):
            with pytest.raises(RuntimeError, match="owns the controller"):
                action()
        assert peer.read_position_for_monitor() is None
        assert not peer._closed and not peer._lease._closed
        other = adapter.create_session((session.spec,), {})
        with pytest.raises(RuntimeError, match="owns the controller"):
            other.prepare()
        other.stop(natural=False)
        other.restore()
        other.release()
        for axis in bench.sdk.axes:
            axis.stop.assert_not_called()
        session.stop(natural=False)
        session.restore()
        session.release()
        assert peer.move_axis_absolute("x", 100001)
    finally:
        peer.close()


@pytest.mark.parametrize("change", ["acceleration", "tuning"])
def test_settings_drift_retains_owner_without_rewriting_settings(bench, change):
    _, session = prepared(bench)
    session.stop(natural=False)
    if change == "acceleration":
        bench.settings[0]["motion.accelonly"] /= 2
    else:
        bench.tuning["gain"] += 1
    with pytest.raises(RuntimeError, match="settings or tuning changed"):
        session.restore()
    with pytest.raises(RuntimeError, match="recovery"):
        session.release()
    assert bench.stage.controller.slab_owner is session
    assert_no_settings_writes(bench)


def test_idle_encoder_transient_does_not_complete_a_sweep(bench):
    _, session = prepared(bench)
    session.start()
    bench.offsets[0] = 1.5  # Observed class of transient; IDLE but unsettled.
    assert not session.poll_idle()
    bench.clock.sleep(0.5)
    assert not session.poll_idle()
    bench.offsets[0] = 0
    assert not session.poll_idle()
    bench.clock.sleep(0.1)
    bench.offsets[0] = 0.05
    assert not session.poll_idle()  # Still in endpoint tolerance, but not stable.
    bench.clock.sleep(0.21)
    assert session.poll_idle()


def test_timeout_and_following_error_require_owned_cleanup(bench):
    _, session = prepared(bench)
    session.start()
    bench.offsets[0] = 121
    with pytest.raises(RuntimeError, match="following-error"):
        session.poll_idle()
    bench.offsets[0] = 0
    bench.busy[0] = True
    bench.clock.sleep(100)
    with pytest.raises(TimeoutError):
        session.poll_idle()
    assert bench.stage.controller.slab_owner is session
    session.stop(natural=False)
    session.restore()
    endpoint = list(bench.positions)
    session.finalize_position(success=True)
    assert bench.positions == endpoint  # Aborted motion never returns as success.
    session.release()


def test_stop_attempts_both_axes_and_retains_owner_after_missing_ack(bench):
    _, session = prepared(bench)
    bench.sdk.axes[0].stop.side_effect = TimeoutError("reply lost")
    with pytest.raises(RuntimeError, match="acknowledged"):
        session.stop(natural=False)
    bench.sdk.axes[1].stop.assert_called_once()
    with pytest.raises(RuntimeError, match="Confirm Zaber stop"):
        session.restore()
    assert bench.stage.controller.slab_owner is session
    bench.sdk.axes[0].stop.side_effect = None
    session.stop(natural=False)
    session.restore()
    session.release()


def test_cancel_during_positioning_keeps_recovery_and_cannot_return(bench):
    adapter = bench.adapter()
    plan = plan_for()
    adapter.preflight(plan, native=False)
    session = adapter.create_session((spec_for(plan),), {})

    def cancel():
        if session.evidence["motion_commands"]:
            raise InterruptedError("cancel")

    session.set_cancel_check(cancel)
    with pytest.raises(InterruptedError):
        session.prepare()
    with pytest.raises(RuntimeError, match="recovery"):
        session.release()
    session.stop(natural=False)
    session.restore()
    session.finalize_position(success=False)
    session.release()


def test_guarded_success_return_finishes_with_pending_cancellation(bench):
    _, session = prepared(bench)
    session.start()
    session.stop(natural=True)
    session.restore()
    session.set_cancel_check(lambda: (_ for _ in ()).throw(InterruptedError("cancel")))
    session.finalize_position(success=True)
    assert session.returned and bench.positions[0] == 100000
    session.release()


@pytest.mark.parametrize("cancelled", [False, True])
def test_natural_cleanup_ignores_late_cancel_and_expired_sweep_deadline(
    bench, cancelled
):
    """Saving may outlive the motion deadline and receive Stop concurrently."""
    _, session = prepared(bench)
    session.start()
    session.wait_until_stopped()
    bench.clock.sleep(100)
    bench.offsets[0] = 0.05  # Require a new stability interval after saving.
    if cancelled:
        session.set_cancel_check(
            lambda: (_ for _ in ()).throw(InterruptedError("cancel"))
        )
    session.stop(natural=True)
    session.restore()
    session.finalize_position(success=False)
    session.release()
    assert bench.stage.controller.slab_owner is None
    for axis in bench.sdk.axes:
        axis.stop.assert_not_called()


@pytest.mark.parametrize(
    "fault", ["warning", "interrupted", "following_error", "window", "unhomed"]
)
def test_abort_releases_stable_hardware_with_persistent_acquisition_fault(bench, fault):
    """A latched acquisition fault must not defeat confirmed physical stop."""
    adapter, session = prepared(bench)
    session.start()
    if fault == "warning":
        bench.sdk.axes[0].warnings.get_flags.return_value = {"FS"}
    elif fault == "interrupted":
        bench.sdk.axes[0].warnings.get_flags.return_value = {"NI"}
    elif fault == "following_error":
        bench.offsets[0] = 121
    elif fault == "window":
        bench.positions[0] = adapter.windows["x"][1] + 1
    else:
        bench.sdk.axes[0].is_homed.return_value = False
        bench.sdk.axes[0].warnings.get_flags.return_value = {"WR"}
    with pytest.raises(RuntimeError):
        session.poll_idle()
    session.stop(natural=False)
    session.restore()
    endpoint = list(bench.positions)
    session.finalize_position(success=True)
    session.release()
    assert bench.positions == endpoint
    assert bench.stage.controller.slab_owner is None
    assert session.evidence["last_positions"]["x"]["motion_faults"]
    with pytest.raises((RuntimeError, ValueError)):
        adapter.preflight(plan_for(), native=False)
    assert_no_settings_writes(bench)
    bench.sdk.axes[0].is_homed.return_value = True


def test_failed_natural_cleanup_can_recover_with_cancel_and_warning_still_set(bench):
    """Recover retries the abort path after a late natural-completion fault."""
    _, session = prepared(bench)
    session.start()
    session.wait_until_stopped()
    bench.sdk.axes[0].warnings.get_flags.return_value = {"FS"}
    session.set_cancel_check(lambda: (_ for _ in ()).throw(InterruptedError("cancel")))
    with pytest.raises(RuntimeError, match="warnings"):
        session.stop(natural=True)
    session.stop(natural=True)
    session.restore()
    session.finalize_position(success=True)
    session.release()
    assert not session.natural and not session.returned
    assert bench.stage.controller.slab_owner is None


def test_physical_backend_recovery_keeps_cancel_set_and_releases_zaber(bench):
    """Use PR #1278's actual recovery path with a retained Zaber session."""
    adapter, plan = bench.adapter(), plan_for()
    adapter.preflight(plan, native=False)
    backend = SimpleNamespace(
        clock=bench.clock,
        program=MagicMock(),
        motion_adapter=adapter,
        camera_adapter=MagicMock(),
        resume_polling=None,
    )
    physical = PhysicalEncoderSession(backend, spec_for(plan), 2)
    backend.sessions = [physical]
    physical.motion.prepare()
    physical.motion.start()
    physical.motion.wait_until_stopped()
    physical._natural = physical._camera_stopped = True
    physical.capture.receipts_armed = False
    physical.set_cancel_check(lambda: (_ for _ in ()).throw(InterruptedError("cancel")))
    bench.sdk.axes[0].warnings.get_flags.return_value = {"FS"}
    with pytest.raises(RuntimeError, match="warnings"):
        physical.stop_stage()
    assert PhysicalEncoderBackend.recover(backend)
    assert physical.restored and not physical.motion.returned
    assert bench.stage.controller.slab_owner is None
    with pytest.raises(InterruptedError):
        physical._check_cancel()


def test_motion_detected_at_release_requires_a_new_confirmed_stop(bench):
    _, session = prepared(bench)
    session.stop(natural=False)
    session.restore()
    bench.busy[0] = True
    with pytest.raises(RuntimeError, match="moving during release"):
        session.release()
    assert bench.stage.controller.slab_owner is session
    session.stop(natural=False)
    session.restore()
    session.release()
    assert bench.sdk.axes[0].stop.call_count == 2


@pytest.mark.parametrize("fault", ["busy", "drifting", "nonfinite", "disconnected"])
def test_abort_retains_owner_without_finite_stationary_readback(bench, fault):
    """Relaxing scan validity must never fabricate a stopped device."""
    _, session = prepared(bench)
    session.start()
    axis = bench.sdk.axes[0]
    stop = axis.stop.side_effect
    get_position = axis.get_position.side_effect
    if fault == "busy":
        axis.stop.side_effect = None
        bench.busy[0] = True
    elif fault == "drifting":
        bench.offsets[0] = lambda: bench.clock.now
    elif fault == "nonfinite":
        bench.offsets[0] = float("nan")
    else:
        axis.get_position.side_effect = TimeoutError("disconnected")
    with pytest.raises((RuntimeError, TimeoutError)):
        session.stop(natural=False)
    assert bench.stage.controller.slab_owner is session
    with pytest.raises(RuntimeError):
        session.release()
    axis.stop.side_effect = stop
    axis.get_position.side_effect = get_position
    bench.busy[0] = False
    bench.offsets[0] = 0
    session.stop(natural=False)
    session.restore()
    session.release()


@pytest.mark.parametrize("fast", ["x", "y"])
@pytest.mark.parametrize("position", [0.0, 0.1, 299999.9, 300000.0])
def test_nonreturning_slow_axis_may_start_at_a_travel_limit(bench, fast, position):
    data = profile_data()
    slow = "y" if fast == "x" else "x"
    data["stage"]["axes"].update(fast=fast, slow=slow)
    bench.positions[1 if slow == "y" else 0] = position
    adapter = bench.adapter(data)
    plan = plan_for(fast=fast)
    adapter.preflight(plan, native=False)
    session = adapter.create_session((spec_for(plan),), {})
    session.prepare()
    session.start()
    session.stop(natural=True)
    session.restore()
    session.finalize_position(success=True)
    session.release()
    assert bench.positions[1 if slow == "y" else 0] == plan.sweeps[0].slow_um


def test_registry_fixed_plane_and_future_vendor_composition(bench, monkeypatch):
    profile = SlabInstrument.from_dict(profile_data())
    assert (
        resolve_slab_stage({"x": bench.stage, "y": bench.stage, "z": object()}, profile)
        is bench.stage
    )
    motion, _ = make_slab_adapters(
        stage=bench.stage,
        camera=MagicMock(),
        profile=profile,
        controller_exclusive=True,
    )
    assert isinstance(motion, module.ZaberSlabStageAdapter)
    assert not motion.supports_native_raster
    with pytest.raises(ValueError, match="shared stage"):
        resolve_slab_stage({"x": bench.stage, "y": object()}, profile)

    class Composite(module.ZaberSlabStageAdapter):
        @classmethod
        def resolve_stage(cls, stages, config):
            return tuple(
                stages[config["axes"][role]] for role in ("fast", "slow", "height")
            )

    import navigate.model.slab_device_interfaces as registry

    monkeypatch.setattr(registry, "_STAGE_ADAPTERS", dict(registry._STAGE_ADAPTERS))
    register_slab_adapter("test-composite", Composite, category="stage")
    data = profile_data()
    data["stage"].pop("fixed_height_um")
    data["stage"]["adapter"] = "test-composite"
    other_vendor = object()
    assert resolve_slab_stage(
        {"x": bench.stage, "y": bench.stage, "z": other_vendor},
        SlabInstrument.from_dict(data),
    ) == (bench.stage, bench.stage, other_vendor)


def test_physical_backend_fails_before_daq_preflight_or_camera_arming(bench):
    data = profile_data()
    daq, camera = MagicMock(), MagicMock()
    daq.get_slab_device_inventory.return_value = inventory()
    backend = PhysicalEncoderBackend(
        stage=bench.stage,
        camera=camera,
        daq=daq,
        instrument=data,
        operating_point=data["timing"]["operating_points"][0],
        scope_only=True,
        controller_exclusive=True,
    )
    with pytest.raises(ValueError, match="motion-only.*PXI qualification"):
        backend.preflight(plan_for())
    daq.preflight_slab_program.assert_not_called()
    daq.create_encoder_sweep.assert_not_called()
    camera.assert_not_called()
    for axis in bench.sdk.axes:
        axis.generic_command.assert_not_called()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, "0", None])
def test_fixed_height_requires_a_finite_explicit_coordinate(value):
    data = profile_data()
    data["stage"]["fixed_height_um"] = value
    with pytest.raises(ValueError, match="fixed_height_um"):
        SlabInstrument.from_dict(data)


def test_existing_asi_profile_and_resolver_still_require_three_motors():
    profile = instrument()
    roles = profile.to_dict()["stage"]["axes"]
    stage = object()
    assert (
        resolve_slab_stage({axis: stage for axis in roles.values()}, profile) is stage
    )
    data = profile.to_dict()
    data["stage"]["fixed_height_um"] = 0
    with pytest.raises(ValueError, match="fixed-height"):
        resolve_slab_stage(
            {axis: stage for axis in roles.values()}, SlabInstrument.from_dict(data)
        )


@pytest.mark.parametrize(
    "name,value",
    [
        ("run_in_s", 0),
        ("position_tolerance_um", float("nan")),
        ("settle_time_s", True),
        ("settle_time_s", 3),
        ("stationary_tolerance_um", 1),
        ("speed_tolerance_ppm", -1),
    ],
)
def test_motion_policies_reject_invalid_values_before_hardware(bench, name, value):
    data = profile_data()
    data["stage"]["adapter_settings"][name] = value
    with pytest.raises(ValueError):
        bench.adapter(data)
    bench.sdk.device.get_state.assert_not_called()
