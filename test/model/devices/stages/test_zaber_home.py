"""Homing ownership, cancellation and settings preservation with an SDK emulator."""

from copy import deepcopy
import json
from threading import Event
from types import SimpleNamespace

import pytest

from test.model.devices.stages.test_zaber_servo import (  # noqa: F401
    approve,
    configuration,
    sdk,
    servo,
)


@pytest.fixture
def home(servo):
    """Emulate motion acknowledgements without opening a hardware connection."""
    state = SimpleNamespace(
        speed=100000,
        busy=False,
        homed=False,
        hold=False,
        flags=[],
        error=0.0,
        fail_restore=False,
        fail_stop=False,
        commands=[],
        issued=Event(),
    )
    axis = servo.sdk.axes[0]
    servo.stage.controller.units.VELOCITY_MICROMETRES_PER_SECOND = "um/s"
    original_get = axis.settings.get.side_effect

    def get(name, *units):
        values = {
            "maxspeed": state.speed,
            "limit.min": 0,
            "limit.max": 300000,
            "encoder.pos.error": state.error,
        }
        return values[name] if name in values else original_get(name)

    def command(text):
        state.commands.append(text)
        if text.startswith("set maxspeed"):
            speed = int(text.split()[-1])
            if speed == 100000 and state.fail_restore:
                raise TimeoutError("speed restore timeout")
            state.speed = speed
        elif text == "home":
            state.busy = state.hold
            state.homed = not state.hold
            state.issued.set()
        elif text == "stop":
            if state.fail_stop:
                raise TimeoutError("stop timeout")
            state.busy = False
        else:
            pytest.fail(f"Unexpected hardware write: {text}")
        return SimpleNamespace(reply_flag="OK")

    axis.settings.get.side_effect = get
    axis.settings.convert_to_native_units.side_effect = lambda name, value, units: value
    axis.settings.convert_from_native_units.side_effect = (
        lambda name, value, units: value
    )
    axis.is_busy.side_effect = lambda: state.busy
    axis.is_homed.side_effect = lambda: state.homed
    axis.warnings.get_flags.side_effect = lambda: list(state.flags)
    servo.sdk.axes[1].warnings.get_flags.return_value = []
    axis.generic_command.side_effect = command
    servo.sdk.device.get_state.side_effect = lambda: json.dumps(
        {"maxspeed": state.speed}
    )
    approve(servo)
    state.servo = servo

    def start(**overrides):
        snapshot = servo.stage.servo_settings({})
        return servo.stage.servo_settings(
            {
                "operation": "home",
                "axis": "x",
                "preset": 1,
                "revision": snapshot["revision"],
                "backup_path": str(servo.path / "home.json"),
                **overrides,
            }
        )

    state.start = start
    yield state
    session = servo.stage.controller.home_session
    if session is not None:
        state.fail_restore = state.fail_stop = False
        state.flags = []
        session.cancel.set()
        session.worker.join(10)
        if session.active:
            session.launch(recovery=True)
            session.worker.join(10)
        assert not session.active


def finish(home):
    session = home.servo.stage.controller.home_session
    session.worker.join(10)
    assert not session.worker.is_alive()
    return session.status()


def test_home_verifies_and_preserves_all_tuning_and_acceleration(home):
    stage = home.servo.stage
    before = deepcopy(stage._servo_profiles._read())
    result = home.start()
    assert result["homing"]["id"]
    status = finish(home)
    assert status["state"] == "completed" and status["homed"]
    assert status["settings_unchanged"] and not status["active"]
    assert home.commands == ["set maxspeed 1000", "home", "set maxspeed 100000"]
    assert stage._servo_profiles._read() == before
    assert home.servo.writes == []
    backup = json.loads((home.servo.path / "home.json").read_text())
    assert backup["settings"] == before
    home.servo.sdk.axes[1].generic_command.assert_not_called()


def test_another_unreferenced_output_does_not_prevent_homing_selected_axis(home):
    home.servo.sdk.axes[1].is_homed.return_value = False
    home.servo.sdk.axes[1].warnings.get_flags.return_value = ["WR"]
    home.start()
    assert finish(home)["state"] == "completed"
    home.servo.sdk.axes[1].generic_command.assert_not_called()


def test_home_never_increases_an_existing_lower_speed_limit(home):
    home.speed = 500
    home.start()
    status = finish(home)
    assert status["state"] == "completed" and status["speed_cap_um_s"] == 500
    assert home.commands == ["set maxspeed 500", "home", "set maxspeed 500"]


@pytest.mark.parametrize(
    "refusal", ["unapproved", "drift", "homed", "busy", "warning", "stale", "backup"]
)
def test_preflight_failure_never_writes_hardware(home, refusal):
    kwargs = {}
    if refusal == "unapproved":
        home.servo.stage._servo_profiles.hardware["servo_profile"] = ""
        home.servo.stage._servo_profiles.hardware["servo_profile_sha256"] = ""
    elif refusal == "drift":
        home.servo.sets[1][0]["parameters"]["gain"] += 1
    elif refusal == "homed":
        home.homed = True
    elif refusal == "busy":
        home.servo.sdk.axes[1].is_busy.return_value = True
    elif refusal == "warning":
        home.flags = ["FS"]
    elif refusal == "stale":
        kwargs["revision"] = "old"
    else:
        (home.servo.path / "home.json").write_text("existing backup")
    with pytest.raises((RuntimeError, ValueError, FileExistsError)):
        home.start(**kwargs)
    assert home.commands == []
    assert home.servo.stage.controller.home_session is None


@pytest.mark.parametrize("stop", ["ordinary", "popup", "shutdown"])
def test_background_home_keeps_stop_available_and_excludes_other_owners(home, stop):
    home.hold = True
    home.start()
    assert home.issued.wait(5)
    stage = home.servo.stage
    session = stage.controller.home_session
    with pytest.raises(RuntimeError, match="homing"):
        stage.verify_servo_profile()
    with pytest.raises(RuntimeError, match="homing"):
        stage.controller.require_motion_owner(object())
    with pytest.raises(RuntimeError, match="homing"):
        stage.close()
    assert not stage.move_absolute({"y_abs": 500})
    with pytest.raises(RuntimeError, match="session changed"):
        stage.servo_settings({"operation": "home_stop", "home_id": "stale"})
    if stop == "ordinary":
        stage.stop()
    elif stop == "shutdown":
        stage.finish_hardware_home()
    else:
        stage.servo_settings({"operation": "home_stop", "home_id": session.id})
    status = finish(home)
    assert status["state"] == "stopped" and not status["active"]
    assert home.commands == ["set maxspeed 1000", "home", "stop", "set maxspeed 100000"]


@pytest.mark.parametrize("fault", ["warning", "following", "nonfinite", "deadline"])
def test_motion_fault_stops_without_faults_preventing_cleanup(home, fault):
    home.hold = True
    home.start()
    assert home.issued.wait(5)
    session = home.servo.stage.controller.home_session
    if fault == "warning":
        home.flags = ["FS"]
    elif fault == "following":
        home.error = 301
    elif fault == "nonfinite":
        home.error = float("nan")
    else:
        session.timeout = -1
    status = finish(home)
    assert status["state"] == "stopped" and status["error"]
    assert status["settings_unchanged"]
    assert "stop" in home.commands and home.speed == 100000


@pytest.mark.parametrize("failure", ["stop", "restore"])
def test_failed_cleanup_retains_ownership_until_explicit_cleanup_only_recovery(
    home, failure
):
    home.hold = True
    home.start()
    assert home.issued.wait(5)
    stage = home.servo.stage
    session = stage.controller.home_session
    setattr(home, "fail_" + failure, True)
    stage.stop()
    status = finish(home)
    assert status["state"] == "recovery_required" and status["active"]
    with pytest.raises(RuntimeError, match="homing"):
        stage.verify_servo_profile()
    # Recovery neither rehomes nor needs access to the approved profile file.
    (home.servo.path / "approved.json").unlink()
    home.flags = ["FS"]
    setattr(home, "fail_" + failure, False)
    stage.servo_settings({"operation": "home_recover", "home_id": session.id})
    status = finish(home)
    assert status["state"] == "stopped" and not status["active"]
    assert home.commands.count("home") == 1
    assert home.speed == 100000 and home.servo.writes == []


@pytest.mark.parametrize("failed_command", ["set maxspeed 1000", "home"])
def test_uncertain_acknowledgement_restores_speed_and_stops_possible_motion(
    home, failed_command
):
    handle = home.servo.sdk.axes[0]
    original = handle.generic_command.side_effect

    def uncertain(command):
        reply = original(command)
        if command == failed_command:
            raise TimeoutError("acknowledgement lost after write")
        return reply

    handle.generic_command.side_effect = uncertain
    home.start()
    status = finish(home)
    assert status["state"] == "stopped" and status["settings_unchanged"]
    assert "acknowledgement lost" in status["error"]
    assert home.speed == 100000
    assert ("stop" in home.commands) == (failed_command == "home")


def test_other_output_motion_retains_ownership_until_all_outputs_are_idle(home):
    home.hold = True
    home.start()
    assert home.issued.wait(5)
    home.servo.sdk.axes[1].is_busy.return_value = True
    status = finish(home)
    assert status["active"] and status["state"] == "recovery_required"
    assert "stop" in home.commands
    home.servo.sdk.axes[1].is_busy.return_value = False
    home.servo.stage.servo_settings(
        {"operation": "home_recover", "home_id": status["id"]}
    )
    assert not finish(home)["active"]


def test_tuning_drift_is_reported_and_never_automatically_repaired(home):
    home.hold = True
    home.start()
    assert home.issued.wait(5)
    stage = home.servo.stage
    values = home.servo.sets[0][0]["parameters"]
    original = values["gain"]
    try:
        values["gain"] += 1
        stage.stop()
        status = finish(home)
        assert status["active"] and status["state"] == "recovery_required"
        assert "Settings changed" in status["error"]
        assert values["gain"] == original + 1
        assert home.servo.writes == []
    finally:
        # Emulate external, reviewed correction; the home worker cannot tune.
        values["gain"] = original
    stage.servo_settings({"operation": "home_recover", "home_id": status["id"]})
    assert not finish(home)["active"]
