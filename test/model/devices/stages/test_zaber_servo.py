"""Preset persistence and commissioned motion guards, with no physical I/O."""

from copy import deepcopy
from enum import IntEnum
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.model.device_startup_functions import start_device
from navigate.model.devices.stage.zaber import ZaberStage
from test.model.devices.stages.test_zaber import configuration, sdk  # noqa: F401


class Paramset(IntEnum):
    LIVE = 0
    P_1 = 1
    P_2 = 2
    P_3 = 3
    P_4 = 4
    P_5 = 5
    P_6 = 6
    P_7 = 7
    P_8 = 8
    P_9 = 9
    DEFAULT = 11


@pytest.fixture
def servo(sdk, monkeypatch, tmp_path):
    sdk.device.firmware_version = SimpleNamespace(major=7, minor=62, build=123)
    startup = [1, 1]
    sets = [
        {
            i: {
                "type": "ffpid",
                "parameters": {"gain": 0.686670848 + index, "kp": 6.166425088},
            }
            for i in range(10)
        }
        for index in range(2)
    ]
    writes = []

    class Rejected(Exception):
        def __init__(self, reason):
            self.details = SimpleNamespace(response_data=reason)

    class Tuner:
        def __init__(self, index):
            self.index = index

        def get_tuning(self, preset):
            value = deepcopy(sets[self.index][int(preset)])
            return SimpleNamespace(
                to_dict=lambda: {
                    "type": value["type"],
                    "version": 1,
                    "params": [
                        {"name": name, "value": number}
                        for name, number in value["parameters"].items()
                    ],
                }
            )

        def get_startup_paramset(self):
            return Paramset(startup[self.index])

        def load_paramset(self, target, source):
            writes.append((self.index, "load", int(target), int(source)))
            sets[self.index][int(target)] = deepcopy(sets[self.index][int(source)])

        def set_startup_paramset(self, preset):
            writes.append((self.index, "startup", int(preset)))
            startup[self.index] = int(preset)

    tuners = [Tuner(i) for i in range(2)]
    for i, axis in enumerate(sdk.axes):
        axis.peripheral_serial_number = 157460 - i
        axis.settings.get.side_effect = lambda name: {
            "accel": 486769,
            "motion.accelonly": 486769,
            "motion.decelonly": 486769,
            "motion.accel.ramptime": 0.01,
        }[name]
    sys.modules["zaber_motion"].CommandFailedException = Rejected
    sys.modules["zaber_motion"].NotSupportedException = type(
        "NotSupported", (Exception,), {}
    )
    sys.modules["zaber_motion.ascii"].ServoTuningParamset = Paramset
    sys.modules["zaber_motion.ascii"].ServoTuner = lambda axis: tuners[
        sdk.axes.index(axis)
    ]
    config = configuration()
    stage = start_device("scope", config, "stage")
    yield SimpleNamespace(
        stage=stage,
        sdk=sdk,
        sets=sets,
        startup=startup,
        writes=writes,
        config=config,
        tuners=tuners,
        rejected=Rejected,
        path=tmp_path,
    )
    stage.controller.slab_owner = None
    stage.close()


def action(servo, operation, **kwargs):
    preset = kwargs.pop("preset", 1)
    before = servo.stage.servo_settings({"preset": preset})
    return servo.stage.servo_settings(
        {
            "operation": operation,
            "axis": "y",
            "preset": preset,
            "revision": before["revision"],
            **kwargs,
        }
    )


def approve(servo):
    return action(
        servo,
        "approve",
        path=str(servo.path / "approved.json"),
        load_description="Y carrying X",
    )


@pytest.mark.parametrize("operation", ["approve", "use_profile"])
def test_unrelated_profile_cannot_clear_failed_output(servo, monkeypatch, operation):
    other = ZaberStage(
        "scope", servo.stage.controller, configuration(axes=["x"], axes_mapping=[1])
    )
    path = str(servo.path / "x-only.json")

    def select(op, destination):
        snapshot = other.servo_settings({})
        return other.servo_settings(
            dict(
                operation=op,
                revision=snapshot["revision"],
                path=destination,
                load_description="X",
            )
        )

    try:
        if operation == "use_profile":
            select("approve", path)
        monkeypatch.setattr(
            servo.tuners[1],
            "set_startup_paramset",
            Mock(side_effect=TimeoutError("no reply")),
        )
        with pytest.raises(RuntimeError, match="unconfirmed"):
            action(servo, "save_preset", backup_path=str(servo.path / "partial.json"))
        select(operation, path)
        assert servo.stage.controller.servo_operation_error
        assert servo.stage.controller.servo_operation_axis == (2, 2)
        assert not servo.stage.move_absolute({"y_abs": 20})
        servo.stage.stop()
    finally:
        other.close()


@pytest.mark.parametrize("operation", ["save_preset", "restore"])
def test_peer_profile_protects_output_from_uncommissioned_wrapper(servo, operation):
    approve(servo)
    other = ZaberStage("scope", servo.stage.controller, configuration())
    try:
        servo.sets[1][0]["parameters"]["gain"] += 1
        snapshot = other.servo_settings({})
        with pytest.raises(RuntimeError, match="Another microscope"):
            other.servo_settings(
                dict(
                    operation=operation,
                    axis="y",
                    revision=snapshot["revision"],
                    backup_path=str(servo.path / "blocked.json"),
                )
            )
        assert not servo.writes
        assert not (servo.path / "blocked.json").exists()
    finally:
        other.close()


def test_non_numbered_startup_can_be_inspected_and_saved(servo):
    servo.startup[1] = 11
    readback = servo.stage.servo_settings({})
    assert readback["axes"]["y"]["status"] == "Startup preset not numbered"
    assert readback["axes"]["y"]["startup_tuning"] is None
    action(servo, "export", path=str(servo.path / "default.json"))
    with pytest.raises(ValueError, match="unsaved"):
        approve(servo)
    action(servo, "save_preset", backup_path=str(servo.path / "before-save.json"))
    assert servo.startup[1] == 1
    assert approve(servo)["axes"]["y"]["status"] == "Verified"


def test_read_export_and_approval_never_write_hardware(servo):
    before = servo.stage.servo_settings({})
    assert before["axes"]["y"]["status"] == "Not commissioned"
    action(servo, "export", path=str(servo.path / "backup.json"))
    result = approve(servo)
    assert result["axes"]["y"]["status"] == "Verified"
    assert result["binding_changed"]
    assert not servo.writes
    for axis in servo.sdk.axes:
        axis.settings.set.assert_not_called()
        axis.move_absolute.assert_not_called()
        axis.home.assert_not_called()


@pytest.mark.parametrize(
    "change", ["live", "startup_tuning", "startup", "accel", "peripheral", "firmware"]
)
def test_profile_rejects_preexisting_changes_before_move_but_allows_stop(servo, change):
    approve(servo)
    if change == "live":
        servo.sets[1][0]["parameters"]["gain"] = 99
    elif change == "startup_tuning":
        servo.sets[1][1]["parameters"]["gain"] = 99
    elif change == "startup":
        servo.startup[1] = 2
    elif change == "accel":
        servo.sdk.axes[1].settings.get.side_effect = None
        servo.sdk.axes[1].settings.get.return_value = 7
    elif change == "peripheral":
        servo.sdk.axes[1].peripheral_serial_number = 123
    else:
        servo.sdk.device.firmware_version.build += 1
    assert not servo.stage.move_absolute({"y_abs": 20})
    servo.sdk.axes[1].move_absolute.assert_not_called()
    servo.stage.stop()
    for axis in servo.sdk.axes:
        axis.stop.assert_called_once()
    assert not servo.writes


def test_power_cycle_old_preset_is_rejected_even_when_live_matches_startup(servo):
    approve(servo)
    for preset in (0, 1):
        servo.sets[1][preset]["parameters"]["gain"] = 0.099337744
    result = servo.stage.servo_settings({})
    assert result["axes"]["y"]["status"] == "Mismatch"
    with pytest.raises(RuntimeError, match="profile mismatch"):
        servo.stage.verify_servo_profile()


def test_save_copies_live_exactly_then_selects_startup_and_preserves_other_axis(servo):
    original = deepcopy(servo.sets)
    result = action(
        servo, "save_preset", preset=3, backup_path=str(servo.path / "backup.json")
    )
    assert servo.writes == [(1, "load", 3, 0), (1, "startup", 3)]
    assert servo.sets[0] == original[0]
    assert servo.sets[1][0] == servo.sets[1][3] == original[1][0]
    assert result["axes"]["y"]["startup"] == 3
    backup = json.loads((servo.path / "backup.json").read_text())
    assert backup["snapshot"]["axes"]["y"]["startup"] == 1
    for axis in servo.sdk.axes:
        axis.settings.set.assert_not_called()


def test_restore_uses_matching_stored_profile_without_parameter_roundtrip(servo):
    approve(servo)
    servo.sets[1][0]["parameters"]["gain"] = 100
    result = action(servo, "restore", backup_path=str(servo.path / "restore.json"))
    assert servo.writes == [(1, "load", 0, 1)]
    assert result["axes"]["y"]["status"] == "Verified"
    servo.stage.verify_servo_profile()


def test_restore_refuses_changed_approved_preset(servo):
    approve(servo)
    servo.sets[1][1]["parameters"]["gain"] = 100
    with pytest.raises(RuntimeError, match="preset contents changed"):
        action(servo, "restore", backup_path=str(servo.path / "restore.json"))
    assert not servo.writes


def test_save_rejects_live_different_from_approved_profile(servo):
    approve(servo)
    servo.sets[1][0]["parameters"]["gain"] = 100
    with pytest.raises(RuntimeError, match="refusing to persist"):
        action(servo, "save_preset", backup_path=str(servo.path / "backup.json"))
    assert not servo.writes


def test_cannot_approve_unsaved_tuning(servo):
    servo.sets[1][0]["parameters"]["gain"] = 100
    assert (
        servo.stage.servo_settings({})["axes"]["y"]["status"] == "Unsaved live changes"
    )
    with pytest.raises(ValueError, match="unsaved"):
        approve(servo)
    assert not servo.writes


@pytest.mark.parametrize(
    "failure", ["busy", "owner", "stale", "backup", "invalid_preset"]
)
def test_writes_require_idle_fresh_revision_and_durable_backup(servo, failure):
    before = servo.stage.servo_settings({})
    path = servo.path / "backup.json"
    preset = 1
    if failure == "busy":
        servo.sdk.axes[0].is_busy.return_value = True
    elif failure == "owner":
        servo.stage.controller.slab_owner = object()
    elif failure == "stale":
        servo.sets[1][0]["parameters"]["gain"] += 1
    elif failure == "backup":
        path.write_text("existing evidence")
    else:
        preset = True
    with pytest.raises((ValueError, RuntimeError, FileExistsError)):
        servo.stage.servo_settings(
            {
                "operation": "save_preset",
                "axis": "y",
                "preset": preset,
                "revision": before["revision"],
                "backup_path": str(path),
            }
        )
    assert not servo.writes


def test_partial_write_is_not_retried_or_reported_verified_and_blocks_motion(
    servo, monkeypatch
):
    def timeout(preset):
        raise TimeoutError("no reply")

    monkeypatch.setattr(servo.tuners[1], "set_startup_paramset", timeout)
    with pytest.raises(RuntimeError, match="unconfirmed"):
        action(
            servo, "save_preset", preset=3, backup_path=str(servo.path / "partial.json")
        )
    assert servo.writes == [(1, "load", 3, 0)]
    assert servo.stage.servo_settings({})["operation_error"]
    assert not servo.stage.move_absolute({"y_abs": 20})
    servo.stage.stop()
    approve(servo)  # Explicitly approve the fully read-back, unchanged startup/live.
    assert servo.stage.controller.servo_operation_error is None


def test_failed_write_must_be_reconciled_on_its_axis_and_returns_fresh_status(
    servo, monkeypatch
):
    approve(servo)
    with monkeypatch.context() as patch:
        patch.setattr(
            servo.tuners[1],
            "set_startup_paramset",
            Mock(side_effect=TimeoutError("no reply")),
        )
        with pytest.raises(RuntimeError, match="unconfirmed"):
            action(
                servo,
                "save_preset",
                preset=3,
                backup_path=str(servo.path / "partial.json"),
            )
    with pytest.raises(RuntimeError, match="affected axis"):
        action(
            servo,
            "save_preset",
            axis="x",
            backup_path=str(servo.path / "wrong-axis.json"),
        )
    assert not (servo.path / "wrong-axis.json").exists()
    result = action(servo, "restore", backup_path=str(servo.path / "reconciled.json"))
    assert result["operation_error"] is None
    assert all(record["status"] == "Verified" for record in result["axes"].values())
    assert servo.stage.controller.servo_operation_axis is None
    assert servo.writes == [(1, "load", 3, 0), (1, "load", 0, 1)]
    servo.stage.verify_servo_profile()


@pytest.mark.parametrize("corruption", ["preset", "other_axis", "acceleration"])
def test_acknowledged_write_with_incorrect_readback_still_blocks_motion(
    servo, monkeypatch, corruption
):
    original = servo.tuners[1].load_paramset

    def corrupt(target, source):
        original(target, source)
        if corruption == "preset":
            servo.sets[1][int(target)]["parameters"]["gain"] += 1
        elif corruption == "other_axis":
            servo.sets[0][0]["parameters"]["gain"] += 1
        else:
            servo.sdk.axes[1].settings.get.side_effect = None
            servo.sdk.axes[1].settings.get.return_value = 1

    monkeypatch.setattr(servo.tuners[1], "load_paramset", corrupt)
    with pytest.raises(RuntimeError, match="unconfirmed"):
        action(
            servo,
            "save_preset",
            preset=3,
            backup_path=str(servo.path / "failed-readback.json"),
        )
    assert not servo.stage.move_absolute({"y_abs": 20})
    assert (
        servo.stage.servo_settings({})["axes"]["y"]["status"] == "Unconfirmed operation"
    )


@pytest.mark.parametrize("damage", ["missing", "edited"])
def test_profile_file_damage_cannot_silently_disable_guard(servo, damage):
    approve(servo)
    path = servo.path / "approved.json"
    if damage == "missing":
        path.unlink()
    else:
        path.write_text("{}")
    assert not servo.stage.move_absolute({"y_abs": 20})
    assert (
        servo.stage.servo_settings({})["axes"]["y"]["status"] == "Profile unavailable"
    )


def test_shared_wrapper_without_profile_cannot_bypass_guard(servo):
    approve(servo)
    other = ZaberStage("scope", servo.stage.controller, configuration())
    try:
        servo.sets[1][0]["parameters"]["gain"] += 1
        assert not other.move_absolute({"y_abs": 20})
        servo.sdk.axes[1].move_absolute.assert_not_called()
    finally:
        other.close()


def test_profile_survives_reconnect_and_old_revision_does_not(servo):
    approved = approve(servo)
    other = ZaberStage("scope", servo.stage.controller, servo.config)
    try:
        other.verify_servo_profile()
        with pytest.raises(RuntimeError, match="refresh"):
            other.servo_settings(
                {
                    "operation": "save_preset",
                    "axis": "y",
                    "revision": approved["revision"],
                    "backup_path": str(servo.path / "stale.json"),
                }
            )
    finally:
        other.close()


def test_unsupported_axis_is_distinct_from_communication_failure(servo, monkeypatch):
    monkeypatch.setattr(
        servo.tuners[1], "get_tuning", Mock(side_effect=servo.rejected("BADCOMMAND"))
    )
    assert not servo.stage.servo_settings({})["axes"]["y"]["supported"]
    monkeypatch.setattr(
        servo.tuners[1], "get_tuning", Mock(side_effect=TimeoutError("serial timeout"))
    )
    with pytest.raises(TimeoutError):
        servo.stage.servo_settings({})


def test_profile_import_checks_identity_and_pins_contents(servo):
    approve(servo)
    profile = json.loads((servo.path / "approved.json").read_text())
    profile["axes"]["y"]["identity"]["peripheral_serial"] = "999"
    path = servo.path / "foreign.json"
    path.write_text(json.dumps(profile))
    with pytest.raises(ValueError, match="different hardware"):
        action(servo, "use_profile", path=str(path))
    assert servo.stage._servo_profiles.hardware["servo_profile"].endswith(
        "approved.json"
    )


def test_successful_write_invalidates_even_an_identical_old_readback(servo):
    before = servo.stage.servo_settings({})
    action(servo, "save_preset", backup_path=str(servo.path / "saved.json"))
    with pytest.raises(RuntimeError, match="refresh"):
        servo.stage.servo_settings(
            {
                "operation": "save_preset",
                "axis": "y",
                "revision": before["revision"],
                "backup_path": str(servo.path / "replayed.json"),
            }
        )
    assert servo.writes == [(1, "load", 1, 0), (1, "startup", 1)]


def test_verification_ignores_only_parameter_order_not_numeric_changes(
    servo, monkeypatch
):
    approve(servo)
    original = servo.tuners[1].get_tuning

    def reordered(preset):
        value = original(preset).to_dict()
        value["params"].reverse()
        return SimpleNamespace(to_dict=lambda: value)

    monkeypatch.setattr(servo.tuners[1], "get_tuning", reordered)
    servo.stage.verify_servo_profile()
    servo.sets[1][0]["parameters"]["gain"] += 1e-12
    with pytest.raises(RuntimeError, match="gain"):
        servo.stage.verify_servo_profile()
