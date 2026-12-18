"""The slab command bridge owns its lifecycle independently of legacy capture."""

import copy
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from navigate.controller.slab_acquisition import SlabCommandBridge


@pytest.fixture
def bridge():
    owner = threading.get_ident()
    jobs, ui_calls = [], []
    bar = SimpleNamespace(
        is_acquiring=False,
        set_mode=MagicMock(),
        get_mode=MagicMock(return_value="z-stack"),
        slab_progress=MagicMock(),
        view=SimpleNamespace(acquire_btn=MagicMock(), pull_down=MagicMock()),
    )
    bar.stop_acquire = MagicMock(
        side_effect=lambda: setattr(bar, "is_acquiring", False)
    )

    def dispatch(callback, *args, wait=False):
        if threading.get_ident() == owner:
            return callback(*args)
        assert not wait
        ui_calls.append((callback, args))

    parent = SimpleNamespace(
        model=SimpleNamespace(run_command=MagicMock()),
        threads_pool=SimpleNamespace(
            createThread=lambda name, target: jobs.append((name, target))
        ),
        _run_on_main_thread=dispatch,
        register_event_listener=MagicMock(),
        acquire_bar_controller=bar,
        set_mode_of_sub=MagicMock(),
        execute=MagicMock(),
        continuous_slab_controller=SimpleNamespace(handle_status=MagicMock()),
    )
    result = SlabCommandBridge(parent)
    parent.slab_command_bridge = result
    return result, parent, jobs, ui_calls


def run_job(jobs, ui_calls):
    name, worker = jobs.pop(0)
    assert name == "model"
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    while ui_calls:
        callback, args = ui_calls.pop(0)
        callback(*args)


def test_reference_capture_routes_on_model_worker_without_acquisition_lock(bridge):
    value, parent, jobs, ui_calls = bridge
    setup = {"request_id": "reference", "calibration": {"axes": []}}
    value.dispatch("slab_reference", setup)
    setup["calibration"]["axes"].append("edited")
    assert not value.busy
    parent.model.run_command.assert_not_called()
    parent.model.run_command.return_value = dict(
        request_id="reference",
        sequence=1,
        operation="reference",
        status="calibration",
        calibration={"axes": []},
    )
    run_job(jobs, ui_calls)
    parent.model.run_command.assert_called_once_with(
        "slab_reference", {"request_id": "reference", "calibration": {"axes": []}}
    )
    parent.continuous_slab_controller.handle_status.assert_called_once()
    parent.set_mode_of_sub.assert_not_called()


@pytest.mark.parametrize(
    "pending", ["is_acquiring", "_camera_settings_pending", "_laser_settings_pending"]
)
def test_reference_capture_rejects_active_acquisition_or_pending_device_changes(
    bridge, pending
):
    value, parent, jobs, _ = bridge
    if pending == "is_acquiring":
        parent.acquire_bar_controller.is_acquiring = True
    else:
        setattr(parent, pending, 1)
    with pytest.raises(RuntimeError):
        value.dispatch("slab_reference", {"request_id": "reference"})
    assert not jobs


def status(sequence=1, state="running", **changes):
    return {
        "request_id": "request",
        "operation": "acquire",
        "sequence": sequence,
        "status": state,
        **changes,
    }


def test_acquire_reserves_before_rpc_and_copies_settings(bridge):
    value, parent, jobs, ui_calls = bridge
    settings = {"request_id": "request", "request": {"channels": ["green"]}}
    original = copy.deepcopy(settings)
    value.dispatch("slab_acquire", settings)
    assert value.busy and parent.acquire_bar_controller.is_acquiring
    parent.model.run_command.assert_not_called()
    settings["request"]["channels"].append("red")
    parent.model.run_command.return_value = status()
    run_job(jobs, ui_calls)
    parent.model.run_command.assert_called_once_with("slab_acquire", original)
    parent.acquire_bar_controller.slab_progress.assert_called_once()


def test_image_feedback_failure_cannot_interrupt_status_or_release(bridge):
    value, parent, jobs, ui_calls = bridge
    parent.slab_image_feedback = MagicMock()
    parent.slab_image_feedback.start.side_effect = RuntimeError("display unavailable")
    parent.slab_image_feedback.handle_status.side_effect = RuntimeError("display gone")
    value.dispatch("slab_acquire", {"request_id": "request"})
    parent.model.run_command.return_value = status(
        state="complete", cleanup_safe=True, recovery_required=False
    )
    run_job(jobs, ui_calls)
    assert not value.busy and not parent.acquire_bar_controller.is_acquiring
    assert (
        parent.continuous_slab_controller.handle_status.call_args.args[0]["status"]
        == "complete"
    )


@pytest.mark.parametrize(
    "command",
    [
        "stage",
        "autofocus",
        "acquire",
        "acquire_and_save",
        "update_setting",
        "camera_advanced_settings",
        "laser_advanced_settings",
        "stage_servo_settings",
        "load_feature",
    ],
)
def test_active_slab_blocks_conflicting_legacy_actions(bridge, command):
    value, parent, jobs, _ = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    assert value.block_legacy(command)
    assert len(jobs) == 1
    parent.model.run_command.assert_not_called()


@pytest.mark.parametrize("command", ["stop_acquire", "stop_stage"])
def test_stop_commands_route_only_to_slab_cancel(bridge, command):
    value, parent, jobs, ui_calls = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    parent.model.run_command.return_value = status()
    run_job(jobs, ui_calls)
    assert value.block_legacy(command)
    parent.model.run_command.return_value = status(2, "cancelling", operation="cancel")
    run_job(jobs, ui_calls)
    assert parent.model.run_command.call_args.args == ("slab_cancel",)
    assert value.busy and not value.recovery_required


@pytest.mark.parametrize(
    "pending",
    ["_camera_settings_pending", "_laser_settings_pending", "_stage_servo_pending"],
)
def test_legacy_acquisition_or_pending_settings_rejects_new_slab(bridge, pending):
    value, parent, jobs, _ = bridge
    parent.acquire_bar_controller.is_acquiring = True
    with pytest.raises(RuntimeError, match="current acquisition"):
        value.dispatch("slab_acquire", {"request_id": "request"})
    parent.acquire_bar_controller.is_acquiring = False
    setattr(parent, pending, 1)
    with pytest.raises(RuntimeError, match="pending device"):
        value.dispatch("slab_acquire", {"request_id": "request"})
    assert not value.busy and jobs == []


def test_terminal_event_before_rpc_return_cannot_be_overwritten(bridge):
    value, parent, jobs, ui_calls = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    value.handle_status(status(4, "complete", cleanup_safe=True))
    assert not value.busy and not parent.acquire_bar_controller.is_acquiring
    count = parent.continuous_slab_controller.handle_status.call_count
    parent.model.run_command.return_value = status(1)
    run_job(jobs, ui_calls)
    value.handle_status(status(5, "progress"))
    assert parent.continuous_slab_controller.handle_status.call_count == count
    assert not value.busy


def test_sequence_regression_and_foreign_request_are_ignored(bridge):
    value, parent, _, _ = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    value.handle_status(status(3, "progress"))
    parent.continuous_slab_controller.handle_status.reset_mock()
    value.handle_status(status(2, "progress"))
    value.handle_status(status(4, "complete", request_id="old", cleanup_safe=True))
    parent.continuous_slab_controller.handle_status.assert_not_called()
    assert value.busy


def test_worker_status_waits_for_main_thread_before_controls(bridge):
    value, _parent, _, ui_calls = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    thread = threading.Thread(
        target=value.handle_status, args=(status(2, "complete", cleanup_safe=True),)
    )
    thread.start()
    thread.join()
    assert value.busy and len(ui_calls) == 1
    callback, args = ui_calls.pop()
    callback(*args)
    assert not value.busy


def test_unresolved_cleanup_retains_global_lock_and_suppresses_exit(bridge):
    value, parent, _, _ = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    value.block_legacy("exit")
    value.handle_status(status(2, "failed", cleanup_safe=False, recovery_required=True))
    assert value.busy and value.recovery_required
    parent.execute.assert_not_called()
    assert (
        "Exit was not performed"
        in parent.continuous_slab_controller.handle_status.call_args.args[0]["error"]
    )


def test_exit_waits_for_safe_terminal_cleanup(bridge):
    value, parent, _, _ = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    value.block_legacy("exit")
    parent.execute.assert_not_called()
    value.handle_status(status(2, "cancelled", cleanup_safe=True))
    parent.execute.assert_called_once_with("exit")


def test_acquire_rpc_failure_cannot_claim_cleanup_or_release_controls(bridge):
    value, parent, jobs, ui_calls = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    parent.model.run_command.side_effect = OSError("connection lost")
    run_job(jobs, ui_calls)
    assert value.busy and value.recovery_required
    payload = parent.continuous_slab_controller.handle_status.call_args.args[0]
    assert payload["cleanup_safe"] is False and "unknown" in payload["error"]


def test_safe_preflight_rejection_restores_controls(bridge):
    value, parent, jobs, ui_calls = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    parent.model.run_command.return_value = status(
        2, "failed", cleanup_safe=True, error="Choose a new folder"
    )
    run_job(jobs, ui_calls)
    assert not value.busy and not parent.acquire_bar_controller.is_acquiring
    assert not value.block_legacy("stage")


def test_queue_failure_releases_local_pending_state_without_rpc(bridge):
    value, parent, _, _ = bridge
    parent.threads_pool.createThread = MagicMock(
        side_effect=RuntimeError("queue failed")
    )
    with pytest.raises(RuntimeError, match="queue failed"):
        value.dispatch("slab_acquire", {"request_id": "request"})
    assert not value.busy and not parent.acquire_bar_controller.is_acquiring
    parent.model.run_command.assert_not_called()


def test_acquire_bar_mode_opens_setup_before_legacy_save_dialog():
    from navigate.controller.sub_controllers.acquire_bar import AcquireBarController

    bar = object.__new__(AcquireBarController)
    bar.mode = "continuous-slab"
    bar.is_save = True
    bar.is_acquiring = False
    bar.parent_controller = SimpleNamespace(
        menu_controller=SimpleNamespace(popup_continuous_slab=MagicMock()),
        execute=MagicMock(),
    )
    bar.launch_popup_window()
    bar.parent_controller.menu_controller.popup_continuous_slab.assert_called_once()
    bar.parent_controller.execute.assert_not_called()


def test_main_execute_blocks_legacy_pipeline_before_capture_helpers(bridge):
    from navigate.controller.controller import Controller

    value, _parent, _, _ = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    controller = object.__new__(Controller)
    controller.slab_command_bridge = value
    controller.prepare_acquire_data = MagicMock(
        side_effect=AssertionError("legacy capture reached")
    )
    Controller.execute(controller, "acquire")
    controller.prepare_acquire_data.assert_not_called()


def test_fresh_explicit_idle_response_recovers_unknown_acquire_outcome(bridge):
    value, parent, jobs, ui_calls = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    parent.model.run_command.side_effect = RuntimeError(
        "Transport failed before dispatch"
    )
    run_job(jobs, ui_calls)
    assert value.busy and value.recovery_required
    idle = status(5, "idle", cleanup_safe=True, recovery_required=False)
    value.handle_status(idle)  # An unsolicited old event is not recovery proof.
    assert value.busy
    parent.model.run_command.side_effect = None
    parent.model.run_command.return_value = idle
    value.dispatch("slab_status")
    run_job(jobs, ui_calls)
    assert not value.busy and not value.recovery_required
    assert not parent.acquire_bar_controller.is_acquiring


@pytest.mark.parametrize(
    "method,args",
    [
        ("populate_experiment_setting", ("new.yml",)),
        ("change_microscope", ("Other microscope",)),
        ("update_experiment_setting", ()),
    ],
)
def test_direct_configuration_entry_points_cannot_bypass_slab_lock(
    bridge, method, args
):
    from navigate.controller.controller import Controller

    value, _, _, _ = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    controller = object.__new__(Controller)
    controller.slab_command_bridge = value
    # No configuration/buffer attributes exist: access would prove the guard was late.
    getattr(Controller, method)(controller, *args)
    assert value.busy


@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
def test_popup_bridge_runs_real_synthetic_service_with_frozen_plan(
    bridge, tmp_path, mode
):
    from navigate.model.slab_acquisition import SlabAcquisitionService
    from navigate.model.slab_manifest import load_slab_manifest
    from test.controller.sub_controllers.test_continuous_slab import make_controller
    from test.model.test_slab_acquisition import settings_for

    value, parent, jobs, ui_calls = bridge
    setup = settings_for(tmp_path, multi=True, mode=mode)
    popup, _, view, _ = make_controller(setup)
    popup.parent_controller = parent
    parent.configuration = {"experiment": {"ContinuousSlab": setup}}
    parent.continuous_slab_controller = popup
    parent.execute = value.dispatch
    service = SlabAcquisitionService(emit=value.handle_status)
    methods = {
        "slab_calibration": service.import_calibration,
        "slab_preview": service.preview,
        "slab_acquire": service.start,
        "slab_cancel": service.cancel,
        "slab_status": service.query_status,
    }
    parent.model.run_command.side_effect = lambda command, *args: methods[command](
        *args
    )
    assert popup.preview()
    run_job(jobs, ui_calls)
    assert popup._preview_settings is not None
    assert not (tmp_path / "slab").exists()
    frozen = copy.deepcopy(popup._preview_settings)
    assert popup.acquire()
    assert value.busy
    run_job(jobs, ui_calls)
    assert service.join(10)
    while ui_calls:
        callback, args = ui_calls.pop(0)
        callback(*args)
    assert not value.busy and not popup._busy
    assert service.status()["status"] == "complete"
    assert parent.model.run_command.call_args.args == ("slab_acquire", frozen)
    manifest = load_slab_manifest(tmp_path / "slab")
    assert sum(attempt.execution_complete for attempt in manifest.attempts) == 4
    assert "complete" in view.status.get().lower()


def test_menu_lock_skips_tearoffs_and_restores_cascades(bridge):
    value, parent, _, _ = bridge
    menubar = MagicMock()
    menubar.index.return_value = 2
    menubar.type.side_effect = lambda index: "tearoff" if index == 0 else "cascade"
    menubar.entrycget.side_effect = lambda index, key: (
        (_ for _ in ()).throw(AssertionError("tearoff option queried"))
        if index == 0
        else ("File" if index == 1 else "Window") if key == "label" else "normal"
    )
    parent.view = SimpleNamespace(menubar=menubar)
    value.dispatch("slab_acquire", {"request_id": "request"})
    menubar.entryconfigure.assert_called_once_with(1, state="disabled")
    value.handle_status(status(3, "complete", cleanup_safe=True))
    menubar.entryconfigure.assert_called_with(1, state="normal")


def test_control_reservation_failure_rolls_back_before_queueing(bridge):
    value, parent, jobs, _ = bridge
    parent.set_mode_of_sub.side_effect = [RuntimeError("widget unavailable"), None]
    with pytest.raises(RuntimeError, match="widget unavailable"):
        value.dispatch("slab_acquire", {"request_id": "request"})
    assert not value.busy and not parent.acquire_bar_controller.is_acquiring
    assert not jobs


def test_explicit_backend_recovery_releases_bridge_only_after_confirmation(bridge):
    value, parent, jobs, ui_calls = bridge
    value.dispatch("slab_acquire", {"request_id": "request"})
    value.handle_status(status(2, "failed", cleanup_safe=False, recovery_required=True))
    assert value.busy
    jobs.clear()
    value.dispatch("slab_recover")
    parent.model.run_command.return_value = status(
        3, "recovering", operation="recover", cleanup_safe=False
    )
    run_job(jobs, ui_calls)
    assert value.busy
    value.handle_status(
        status(
            4,
            "recovered",
            operation="recover",
            cleanup_safe=True,
            recovery_required=False,
        )
    )
    assert not value.busy and not value.recovery_required


def test_exit_during_retained_recovery_is_visible_and_not_deferred(bridge):
    value, parent, jobs, _ = bridge
    value.busy = value.recovery_required = True
    value.request_id = "request"
    assert value.block_legacy("exit")
    assert not value._exit_pending and not jobs
    assert (
        "Exit was not performed"
        in parent.continuous_slab_controller.handle_status.call_args.args[0]["error"]
    )
    value.handle_status(status(status="recovered", cleanup_safe=True, sequence=5))
    parent.execute.assert_not_called()


def test_prior_acquisition_mode_is_restored_after_slab(bridge):
    value, parent, _, _ = bridge
    value._set_controls(True)
    value._set_controls(False)
    assert [
        c.args[0] for c in parent.acquire_bar_controller.set_mode.call_args_list
    ] == ["continuous-slab", "z-stack"]
