"""Servo I/O uses model workers and excludes acquisition until Tk completion."""

from queue import Queue
from threading import Thread, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.controller.controller import Controller


@pytest.fixture
def controller():
    c = Controller.__new__(Controller)
    c.model = Mock()
    c.model.stage_servo_settings.return_value = {"error": None}
    c.acquire_bar_controller = SimpleNamespace(is_acquiring=False, stop_acquire=Mock())
    c.threads_pool = Mock()
    c._run_on_main_thread = Mock()
    return c


@pytest.mark.parametrize("command", ["stage_servo_settings", "stage_motion_settings"])
def test_model_io_and_tk_callback_use_their_own_threads(controller, command):
    c = controller
    main = get_ident()
    completed = Queue()
    c._run_on_main_thread.side_effect = lambda fn, *args, **kwargs: completed.put(
        (fn, args)
    )

    def model_call(request):
        assert get_ident() != main
        return {**request, "error": None}

    def receive(result):
        assert get_ident() == main

    callback = Mock(side_effect=receive)
    endpoint = getattr(c.model, command)
    endpoint.side_effect = model_call
    c.execute(command, {"request_id": 1}, callback)
    assert c._stage_servo_pending == 1
    endpoint.assert_not_called()
    resource, worker = c.threads_pool.createThread.call_args.args
    assert resource == "model"
    thread = Thread(target=worker)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive()
    callback.assert_not_called()
    fn, args = completed.get_nowait()
    fn(*args)
    endpoint.assert_called_once()
    callback.assert_called_once()
    assert c._stage_servo_pending == 0


@pytest.mark.parametrize("busy", [True, False])
def test_error_completes_pending_request(controller, busy):
    c = controller
    c.acquire_bar_controller.is_acquiring = busy
    c.model.stage_servo_settings.side_effect = RuntimeError("disconnected")
    c._run_on_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args)
    callback = Mock()
    c.dispatch_stage_servo_settings({}, callback)
    c.acquire_bar_controller.is_acquiring = False
    c.threads_pool.createThread.call_args.args[1]()
    assert c._stage_servo_pending == 0
    assert callback.call_args.args[0]["error"]
    if busy:
        c.model.stage_servo_settings.assert_not_called()


@pytest.mark.parametrize(
    "command", ["acquire", "acquire_and_save", "autofocus", "tony_wilson"]
)
def test_acquisition_waits_for_pending_servo_operation(
    controller, monkeypatch, command
):
    controller._stage_servo_pending = 1
    message = Mock()
    monkeypatch.setattr("navigate.controller.controller.messagebox.showinfo", message)
    controller.execute(command)
    message.assert_called_once()
    controller.threads_pool.createThread.assert_not_called()


def test_worker_scheduling_failure_releases_pending(controller):
    controller.threads_pool.createThread.side_effect = RuntimeError("pool closed")
    with pytest.raises(RuntimeError, match="pool closed"):
        controller.dispatch_stage_servo_settings({}, Mock())
    assert controller._stage_servo_pending == 0


def test_active_slab_still_completes_a_rejected_settings_request(controller):
    controller.slab_command_bridge = SimpleNamespace(
        busy=True, block_legacy=Mock(return_value=True)
    )
    controller._run_on_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args)
    callback = Mock()
    controller.execute("stage_servo_settings", {}, callback)
    controller.threads_pool.createThread.call_args.args[1]()
    assert controller._stage_servo_pending == 0
    assert callback.call_args.args[0]["error"]
    controller.model.stage_servo_settings.assert_not_called()


def test_active_calibration_completes_rejected_servo_request(controller):
    controller.pixel_size_calibration_controller = SimpleNamespace(
        busy=True, block_command=Mock(return_value=True)
    )
    controller.acquire_bar_controller.is_acquiring = True
    controller._run_on_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args)
    callback = Mock()
    controller.execute("stage_servo_settings", {"operation": "read"}, callback)
    controller.threads_pool.createThread.call_args.args[1]()
    assert controller._stage_servo_pending == 0
    callback.assert_called_once()
    assert "Stop acquisition" in callback.call_args.args[0]["error"]
    controller.model.stage_servo_settings.assert_not_called()


def test_active_acquisition_allows_metadata_only_discovery(controller):
    controller.acquire_bar_controller.is_acquiring = True
    controller._run_on_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args)
    request = {"operation": "discover", "microscope": "scope"}
    controller.execute("stage_servo_settings", request, Mock())
    controller.threads_pool.createThread.call_args.args[1]()
    controller.model.stage_servo_settings.assert_called_once_with(request)
    assert controller._stage_servo_pending == 0


def test_home_latch_persists_between_polls_and_through_errors(controller, monkeypatch):
    controller._run_on_main_thread.side_effect = lambda fn, *a, **kw: fn(*a)
    message = Mock()
    monkeypatch.setattr("navigate.controller.controller.messagebox.showinfo", message)
    for response, expected in [
        ({"homing": {"active": True}}, True),
        ({"error": "read timeout"}, True),
        ({"homing": {"active": False}}, False),
    ]:
        controller.model.stage_servo_settings.return_value = response
        controller.dispatch_stage_servo_settings({"operation": "home_status"}, Mock())
        controller.threads_pool.createThread.call_args.args[1]()
        assert controller._stage_servo_pending == 0
        assert controller._stage_home_active is expected
        if expected:
            controller.execute("acquire")
    assert message.call_count == 2


@pytest.mark.parametrize("operation", ["home_status", "home_stop", "home_recover"])
def test_home_cleanup_remains_accessible_with_stale_acquisition_flag(
    controller, operation
):
    controller.acquire_bar_controller.is_acquiring = True
    controller._run_on_main_thread.side_effect = lambda fn, *a, **kw: fn(*a)
    request = {"operation": operation, "home_id": "known"}
    controller.dispatch_stage_servo_settings(request, Mock())
    controller.threads_pool.createThread.call_args.args[1]()
    controller.model.stage_servo_settings.assert_called_once_with(request)
