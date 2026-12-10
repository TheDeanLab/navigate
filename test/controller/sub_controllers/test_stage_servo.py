"""Preset controls require fresh selection, explicit actions and file backups."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.controller.sub_controllers.stage_servo import StageServoController
from navigate.view.popups.stages_advanced_popup import AdvancedStageParametersPopup


class Value(Mock):
    def __init__(self, value="", **kwargs):
        super().__init__(**kwargs)
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


@pytest.fixture
def popup():
    view = SimpleNamespace(
        servo_axis=Value("y"),
        servo_preset=Value("1"),
        microscope=SimpleNamespace(widget=Mock()),
        servo_status=Value(),
        servo_frame=Mock(),
        popup=Mock(),
        servo_details=Mock(),
        servo_buttons={
            name: Mock()
            for name in (
                "read",
                "export",
                "approve",
                "use_profile",
                "save_preset",
                "restore",
                "home",
                "home_stop",
                "home_recover",
            )
        },
    )
    owner = SimpleNamespace(
        view=view,
        parent_controller=Mock(),
        current_microscope="scope",
        stage_dict={"hardware": [{}]},
        save_stage_parameters=Mock(),
    )
    c = StageServoController(owner)
    c.snapshot = {"revision": "fresh", "axes": {"y": {"supported": True}}}
    return c


def test_read_is_dispatched_with_detached_selection_and_writes_disabled(popup):
    popup.request("read")
    command, request, callback = popup.owner.parent_controller.execute.call_args.args
    assert command == "stage_servo_settings"
    assert request["axis"] == "y" and request["preset"] == 1
    assert popup.busy
    for button in popup.view.servo_buttons.values():
        assert button.configure.call_args.kwargs["state"] == "disabled"


def test_stale_reply_cannot_replace_current_settings(popup):
    popup.request("read")
    current = popup.snapshot
    popup.receive({"request_id": "older", "microscope": "scope", "error": "old error"})
    assert popup.snapshot is current and popup.busy


def test_error_invalidates_snapshot_and_requires_refresh(popup):
    popup.request("read")
    popup.receive(
        {"request_id": popup.request_id, "microscope": "scope", "error": "timeout"}
    )
    assert popup.snapshot is None and not popup.busy
    assert (
        popup.view.servo_buttons["save_preset"].configure.call_args.kwargs["state"]
        == "disabled"
    )


@pytest.mark.parametrize("approve", [False, True])
def test_preset_write_requires_confirmation_and_backup_path(
    popup, monkeypatch, approve
):
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stage_servo.messagebox.askyesno",
        lambda *a, **k: approve,
    )
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stage_servo.filedialog.asksaveasfilename",
        lambda **k: "backup.json",
    )
    popup.action("save_preset")
    if not approve:
        popup.owner.parent_controller.execute.assert_not_called()
    else:
        request = popup.owner.parent_controller.execute.call_args.args[1]
        assert request["operation"] == "save_preset" and request["revision"] == "fresh"
        assert request["backup_path"] == "backup.json"


def test_cancelled_backup_dialog_never_dispatches_write(popup, monkeypatch):
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stage_servo.messagebox.askyesno",
        lambda *a, **k: True,
    )
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stage_servo.filedialog.asksaveasfilename",
        lambda **k: "",
    )
    popup.action("restore")
    popup.owner.parent_controller.execute.assert_not_called()


def test_successful_binding_is_saved_as_config_only(popup):
    popup.request("read")
    popup.receive(
        {
            "request_id": popup.request_id,
            "microscope": "scope",
            "error": None,
            "available_axes": ["y"],
            "axes": {
                "y": {
                    "status": "Verified",
                    "supported": True,
                    "startup": 1,
                    "identity": {
                        "controller_serial": "1",
                        "peripheral_serial": "2",
                        "output": 2,
                        "firmware": [7, 62, 1],
                    },
                    "acceleration": {"accel": 486769},
                    "live": {},
                    "startup_tuning": {},
                    "selected_tuning": {},
                    "selected_preset": 1,
                }
            },
            "profile_binding": {
                "servo_profile": "profile.json",
                "servo_profile_sha256": "hash",
            },
            "hardware_index": 0,
            "binding_changed": True,
        }
    )
    assert popup.owner.stage_dict["hardware"][0]["servo_profile"] == "profile.json"
    popup.owner.save_stage_parameters.assert_called_once()
    # The only dispatched command was the explicit read above.
    assert popup.owner.parent_controller.execute.call_count == 1


def test_long_travel_fields_and_explicit_servo_controls(tk_root):
    view = AdvancedStageParametersPopup(tk_root)
    try:
        view.populate_view(
            ["x", "y"], {"x": 0, "y": 0}, {"x": 300000, "y": 300000}, {}, {}, {}
        )
        assert float(view.spinboxes["y_max"].cget("to")) >= 300000
        assert set(view.servo_buttons) == {
            "read",
            "export",
            "approve",
            "use_profile",
            "save_preset",
            "restore",
            "home",
            "home_stop",
            "home_recover",
        }
        assert not view.servo_frame.winfo_ismapped()
        old_frame = view.servo_frame
        view.clear_view()
        assert not old_frame.winfo_exists()
        view.populate_view(["x"], {"x": 0}, {"x": 300000}, {}, {}, {})
        assert view.servo_frame is not old_frame
    finally:
        view.popup.destroy()


def test_mixed_unsupported_entry_disables_profile_binding(popup):
    popup.snapshot["axes"]["z"] = {"supported": False}
    popup._controls(False)
    for operation in ("approve", "use_profile"):
        assert (
            popup.view.servo_buttons[operation].configure.call_args.kwargs["state"]
            == "disabled"
        )
    assert (
        popup.view.servo_buttons["save_preset"].configure.call_args.kwargs["state"]
        == "normal"
    )


@pytest.mark.parametrize("verified", [False, True])
def test_home_enabled_only_for_verified_linear_axes(popup, verified):
    popup.snapshot["hardware_home_supported"] = True
    popup.snapshot["axes"]["y"]["status"] = "Verified" if verified else "Mismatch"
    popup._controls(False)
    assert popup.view.servo_buttons["home"].configure.call_args.kwargs["state"] == (
        "normal" if verified else "disabled"
    )


@pytest.mark.parametrize(
    "confirmed,backup", [(False, "home.json"), (True, ""), (True, "home.json")]
)
def test_home_requires_confirmation_and_new_backup(
    popup, monkeypatch, confirmed, backup
):
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stage_servo.messagebox.askyesno",
        lambda *a, **k: confirmed,
    )
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stage_servo.filedialog.asksaveasfilename",
        lambda **k: backup,
    )
    popup.action("home")
    if confirmed and backup:
        request = popup.owner.parent_controller.execute.call_args.args[1]
        assert request["axis"] == "y" and request["backup_path"] == backup
        assert request["operation"] == "home" and request["revision"] == "fresh"
    else:
        popup.owner.parent_controller.execute.assert_not_called()


def test_home_progress_polls_without_unlocking_selection_and_stop_cancels_timer(popup):
    popup.request("home")
    popup.receive(
        {
            "request_id": popup.request_id,
            "microscope": "scope",
            "homing": {
                "id": "session",
                "axis": "y",
                "active": True,
                "state": "homing",
            },
        }
    )
    assert not popup.busy and popup.homing
    assert popup.view.servo_axis.configure.call_args.kwargs["state"] == "disabled"
    assert (
        popup.view.servo_buttons["home_stop"].configure.call_args.kwargs["state"]
        == "normal"
    )
    popup.view.popup.after.assert_called_once()
    popup.action("home_stop")
    popup.view.popup.after_cancel.assert_called_once()
    request = popup.owner.parent_controller.execute.call_args.args[1]
    assert request["operation"] == "home_stop" and request["home_id"] == "session"


def test_failed_cleanup_requires_explicit_recovery_instead_of_polling(popup):
    popup.request("home")
    popup.receive(
        {
            "request_id": popup.request_id,
            "microscope": "scope",
            "homing": {
                "id": "session",
                "axis": "y",
                "active": True,
                "state": "recovery_required",
                "error": "stop timeout",
            },
        }
    )
    popup.view.popup.after.assert_not_called()
    assert (
        popup.view.servo_buttons["home_recover"].configure.call_args.kwargs["state"]
        == "normal"
    )
    assert (
        popup.view.servo_buttons["approve"].configure.call_args.kwargs["state"]
        == "disabled"
    )
    popup.action("home_recover")
    request = popup.owner.parent_controller.execute.call_args.args[1]
    assert request["operation"] == "home_recover" and request["home_id"] == "session"
