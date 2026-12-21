"""Real Tk controls with detached, asynchronous model replies."""

from multiprocessing import Manager
import os
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from navigate.controller.sub_controllers.stage_motion import StageMotionController
from navigate.controller.sub_controllers.stage_servo import StageServoController
from navigate.controller.sub_controllers.stages_advanced import (
    AdvancedStageParametersController,
)
from navigate.model.devices.stage.synthetic import SyntheticStage
from navigate.model.stage_motion_settings import stage_motion_settings
from navigate.view.popups.stages_advanced_popup import AdvancedStageParametersPopup


@pytest.fixture
def popup(tk_root):
    view = AdvancedStageParametersPopup(tk_root)
    view.populate_view(["x", "y", "z"], {}, {}, {}, {}, {})
    owner = AdvancedStageParametersController.__new__(AdvancedStageParametersController)
    owner.view = view
    owner.current_microscope = "other"
    owner.stage_dict = {}
    owner.parent_controller = Mock()
    owner.servo_controller = StageServoController(owner)
    owner.motion_controller = StageMotionController(owner)
    owner.motion_controller.populate()
    tk_root.update()
    try:
        yield owner
    finally:
        view.popup.destroy()


def show(popup):
    view = popup.view
    view.notebook.select(view.velocity_tab)
    view.popup.update()
    command, request, callback = popup.parent_controller.execute.call_args.args
    assert command == "stage_motion_settings"
    assert request["microscope"] == "other" and request["operation"] == "read"
    assert view.motion_entries["x"]["velocity"].instate(["disabled"])
    velocity = dict(
        value=2.3,
        unit="mm/s",
        note="",
        warning="",
        device=dict(
            minimum=0.01, maximum=10.0, integer=False, simulated=False, warning=""
        ),
    )
    acceleration = dict(value=75, unit="ms ramp", note="Longer is gentler", warning="")
    result = dict(
        request,
        axes={
            "x": dict(velocity=velocity, acceleration=acceleration),
            "y": dict(velocity=dict(velocity), acceleration={"error": "no ramp"}),
            "z": {},
        },
    )
    callback(result)
    return result


def test_velocity_tab_is_lazy_and_unsupported_fields_are_disabled(popup):
    view = popup.view
    popup.parent_controller.execute.assert_not_called()
    assert view.notebook.grid_info()["row"] > view.microscope.grid_info()["row"]
    assert [view.notebook.tab(t, "text") for t in view.notebook.tabs()] == [
        "Stage Limits",
        "Stage Velocity",
    ]
    result = show(popup)
    assert view.motion_entries["x"]["velocity"].get() == "2.3"
    assert view.motion_units["x"]["acceleration"].cget("text") == "ms ramp"
    assert view.motion_entries["y"]["velocity"].instate(["!disabled"])
    assert view.motion_entries["y"]["acceleration"].instate(["disabled"])
    assert view.motion_buttons["z"].instate(["disabled"])
    assert all(e.instate(["disabled"]) for e in view.velocity_limits["z"].values())
    for entry in view.motion_entries["z"].values():
        assert entry.instate(["disabled"]) and not entry.get()
    view.motion_refresh.invoke()
    popup.motion_controller.receive(result)
    assert popup.motion_controller.busy
    _, request, callback = popup.parent_controller.execute.call_args.args
    callback(dict(request, error="device unavailable"))
    assert "device unavailable" in view.motion_status.get()
    assert view.motion_entries["x"]["velocity"].instate(["disabled"])
    assert not view.motion_entries["x"]["velocity"].get()
    assert view.save_velocity_limits.instate(["disabled"])


def test_save_limits_updates_only_selected_scope_and_preserves_live_edits(
    popup, tmp_path
):
    view = popup.view
    parent = popup.parent_controller
    path = tmp_path / "scope.yaml"
    parent.configuration_path = str(path)
    popup.stage_dict.update(x_velocity_min=0.1, x_min=-100)
    scopes = {
        "other": {"stage": popup.stage_dict},
        "first": {"stage": {"x_velocity_max": 8}},
    }
    parent.configuration = {"configuration": {"microscopes": scopes}}
    show(popup)
    parent.execute.reset_mock()
    limits = view.velocity_limits["x"]
    assert limits["min"].get() == "0.1"
    assert not limits["max"].get()
    limits["max"].insert(0, "2")
    speed = view.motion_entries["x"]["velocity"]
    speed.delete(0, "end")
    speed.insert(0, "1.75")
    view.motion_buttons["x"].invoke()
    assert "Save" in view.motion_status.get()
    view.save_velocity_limits.invoke()
    parent.execute.assert_not_called()
    saved = yaml.safe_load(path.read_text())["microscopes"]
    assert saved == scopes
    assert saved["other"]["stage"] == {
        "x_velocity_min": 0.1,
        "x_velocity_max": 2,
        "x_min": -100,
    }
    assert saved["first"]["stage"] == {"x_velocity_max": 8}
    assert "outside" in view.motion_notes["x"].cget("text")
    assert speed.get() == "1.75"
    speed.delete(0, "end")
    speed.insert(0, "2.5")
    view.motion_buttons["x"].invoke()
    parent.execute.assert_not_called()
    limits["max"].delete(0, "end")
    view.save_velocity_limits.invoke()
    assert (
        "x_velocity_max"
        not in yaml.safe_load(path.read_text())["microscopes"]["other"]["stage"]
    )
    assert popup.motion_controller.snapshot["x"]["velocity"]["maximum"] == 10.0
    parent.execute.assert_not_called()


def test_saved_range_is_live_in_model_without_applying_a_speed(popup, tmp_path):
    """Use the real shared stage mapping and model validation with a virtual axis."""
    with Manager() as manager:
        stage = manager.dict(hardware=dict(axes=["x"], axes_mapping=["X"]))
        config = {"configuration": {"microscopes": {"other": {"stage": stage}}}}
        device = SyntheticStage("other", None, config)
        model = SimpleNamespace(
            microscopes={"other": SimpleNamespace(stages={"x": device})},
            is_acquiring=False,
            _require_slab_idle=Mock(),
        )
        parent = popup.parent_controller
        parent.configuration = config
        parent.configuration_path = tmp_path / "config.yaml"
        popup.stage_dict = stage
        parent.execute.side_effect = lambda command, request, receive: receive(
            stage_motion_settings(model, request)
        )
        view = popup.view
        view.notebook.select(view.velocity_tab)
        view.popup.update()
        view.velocity_limits["x"]["min"].insert(0, "0.5")
        view.velocity_limits["x"]["max"].insert(0, "3")
        view.save_velocity_limits.invoke()
        assert device.get_speed("x") == device.default_speed
        assert parent.execute.call_count == 1
        entry = view.motion_entries["x"]["velocity"]
        entry.delete(0, "end")
        entry.insert(0, "2.5")
        view.motion_buttons["x"].invoke()
        assert device.get_speed("x") == 2.5
        assert "verified" in view.motion_status.get()
        view.motion_refresh.invoke()
        assert view.velocity_limits["x"]["max"].get() == "3.0"
        assert popup.motion_controller.snapshot["x"]["velocity"]["maximum"] == 3


@pytest.mark.parametrize(
    "low,high",
    [("3", "1"), ("0", ""), ("nan", "2"), ("", "inf"), ("abc", "2"), ("11", "")],
)
def test_invalid_range_blocks_entire_save(popup, low, high):
    popup.save_velocity_limits = Mock()
    show(popup)
    view = popup.view
    view.velocity_limits["x"]["max"].insert(0, "3")
    view.velocity_limits["y"]["min"].insert(0, low)
    view.velocity_limits["y"]["max"].insert(0, high)
    view.save_velocity_limits.invoke()
    popup.save_velocity_limits.assert_not_called()
    assert popup.stage_dict == {}


def test_save_velocity_limits_preserves_shared_file_access(popup, tmp_path) -> None:
    path = tmp_path / "scope.yaml"
    path.write_text("previous: true\n")
    path.chmod(0o664)
    original = path.stat()
    popup.parent_controller.configuration_path = path
    popup.parent_controller.configuration = {
        "configuration": {"microscopes": {"other": {"stage": popup.stage_dict}}}
    }
    popup.save_velocity_limits({"x_velocity_max": 1.5})
    saved = path.stat()
    assert S_IMODE(saved.st_mode) == S_IMODE(original.st_mode)
    assert (saved.st_uid, saved.st_gid) == (original.st_uid, original.st_gid)


def test_save_velocity_limits_follows_relative_symlink(popup, tmp_path) -> None:
    folder = tmp_path / "shared"
    folder.mkdir()
    target = folder / "scope.yaml"
    target.write_text("previous: true\n")
    link = tmp_path / "config.yaml"
    try:
        link.symlink_to(target.relative_to(tmp_path))
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("This Windows account cannot create symbolic links")
        raise
    popup.parent_controller.configuration_path = link
    popup.parent_controller.configuration = {
        "configuration": {"microscopes": {"other": {"stage": popup.stage_dict}}}
    }
    popup.save_velocity_limits({"x_velocity_max": 1.5})
    assert link.is_symlink()
    assert yaml.safe_load(target.read_text())["microscopes"]["other"]["stage"] == {
        "x_velocity_max": 1.5
    }


def test_group_member_save_keeps_resolved_target_and_group(
    popup, tmp_path, monkeypatch
) -> None:
    """Exercise the unprivileged POSIX save path even on Windows."""
    target = tmp_path / "shared.yaml"
    target.write_text("previous: true\n")
    original = target.stat()
    alias = tmp_path / "linked.yaml"
    resolve = Path.resolve
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda path, *a, **kw: target if path == alias else resolve(path, *a, **kw),
    )
    chown = Mock(side_effect=[PermissionError(), None])
    monkeypatch.setattr(os, "chown", chown, raising=False)
    popup.parent_controller.configuration_path = alias
    popup.parent_controller.configuration = {
        "configuration": {"microscopes": {"other": {"stage": popup.stage_dict}}}
    }
    popup.save_velocity_limits({"x_velocity_max": 1.5})
    assert not alias.exists()
    assert (
        yaml.safe_load(target.read_text())["microscopes"]["other"]["stage"]
        == popup.stage_dict
    )
    assert [call.args[1:] for call in chown.call_args_list] == [
        (original.st_uid, original.st_gid),
        (-1, original.st_gid),
    ]


def test_failed_save_keeps_previous_limits_and_pending_edits(
    popup, tmp_path, monkeypatch
):
    path = tmp_path / "config.yaml"
    path.write_text("previous: true\n")
    popup.parent_controller.configuration_path = path
    popup.parent_controller.configuration = {
        "configuration": {"microscopes": {"other": {"stage": popup.stage_dict}}}
    }
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stages_advanced.write_to_yaml",
        Mock(side_effect=OSError("disk full")),
    )
    show(popup)
    view = popup.view
    view.velocity_limits["x"]["max"].insert(0, "3")
    view.save_velocity_limits.invoke()
    assert "disk full" in view.motion_status.get()
    assert popup.stage_dict == {}
    assert view.velocity_limits["x"]["max"].get() == "3"
    assert path.read_text() == "previous: true\n"
    assert list(tmp_path.iterdir()) == [path]


def test_apply_one_row_preserves_other_edits_and_rebuilds_on_scope_change(popup):
    view = popup.view
    before = show(popup)
    popup.parent_controller.execute.reset_mock()
    view.motion_buttons["x"].invoke()
    for axis, text in (("x", "nan"), ("y", "3.25")):
        entry = view.motion_entries[axis]["velocity"]
        entry.delete(0, "end")
        entry.insert(0, text)
    view.motion_buttons["x"].invoke()
    popup.parent_controller.execute.assert_not_called()
    view.motion_buttons["y"].invoke()
    _, request, callback = popup.parent_controller.execute.call_args.args
    assert request["axis"] == "y"
    assert request["changes"] == {"velocity": 3.25}
    assert request["expected"] == before["axes"]["y"]
    assert view.microscope.widget.instate(["disabled"])
    callback(
        dict(
            request,
            axes={
                "y": dict(velocity=dict(value=3.25, unit="mm/s", note="", warning=""))
            },
        )
    )
    assert view.motion_entries["x"]["velocity"].get() == "nan"
    assert view.microscope.widget.instate(["readonly"])
    view.clear_view()
    view.populate_view(["f"], {}, {}, {}, {}, {})
    popup.current_microscope = "new"
    popup.motion_controller.populate()
    assert list(view.motion_buttons) == ["f"]
    assert view.motion_buttons["f"].instate(["disabled"])
    assert popup.parent_controller.execute.call_args.args[1]["microscope"] == "new"
    callback(before)
    assert popup.motion_controller.busy


def test_range_display_and_out_of_range_edits_never_dispatch(popup):
    result = show(popup)
    result["axes"]["x"]["velocity"].update(minimum=0.25, maximum=3.5)
    popup.motion_controller.receive(result)
    assert "0.25–3.5 mm/s" in popup.view.motion_notes["x"].cget("text")
    popup.parent_controller.execute.reset_mock()
    entry = popup.view.motion_entries["x"]["velocity"]
    for value in ("0.249", "3.51"):
        entry.delete(0, "end")
        entry.insert(0, value)
        popup.view.motion_buttons["x"].invoke()
        assert "0.25–3.5 mm/s" in popup.view.motion_status.get()
        popup.parent_controller.execute.assert_not_called()


def test_warning_must_be_accepted_before_sending_change(popup, monkeypatch):
    result = show(popup)
    result["axes"]["x"]["acceleration"]["warning"] = "Requires approval"
    ask = Mock(return_value=False)
    monkeypatch.setattr(
        "navigate.controller.sub_controllers.stage_motion.messagebox.askyesno", ask
    )
    entry = popup.view.motion_entries["x"]["acceleration"]
    entry.delete(0, "end")
    entry.insert(0, "90")
    popup.parent_controller.execute.reset_mock()
    popup.view.motion_buttons["x"].invoke()
    ask.assert_called_once()
    popup.parent_controller.execute.assert_not_called()
    ask.return_value = True
    popup.view.motion_buttons["x"].invoke()
    assert popup.parent_controller.execute.call_args.args[1]["confirmed"]


def test_servo_tab_only_follows_discovery(popup):
    view = popup.view
    servo = popup.servo_controller
    servo.populate()
    servo.receive(
        dict(request_id=servo.request_id, microscope="other", available_axes=["x"])
    )
    assert view.notebook.tab(2, "text") == "Servo Profiles"
    view.clear_view()
    assert len(view.notebook.tabs()) == 2


def test_servo_reply_during_velocity_read_only_locks_shared_selector(popup):
    view = popup.view
    view.notebook.select(view.velocity_tab)
    view.popup.update()
    _, request, callback = popup.parent_controller.execute.call_args.args
    popup.servo_controller.populate()
    _, discover, discovered = popup.parent_controller.execute.call_args.args
    discovered(dict(discover, available_axes=["x"]))
    _, read, received = popup.parent_controller.execute.call_args.args
    received(dict(read, error="servo read failed"))
    assert view.microscope.widget.instate(["disabled"])
    callback(dict(request, axes={}))
    assert view.microscope.widget.instate(["readonly"])
    assert view.servo_axis.instate(["readonly"])
    assert view.servo_preset.instate(["readonly"])
