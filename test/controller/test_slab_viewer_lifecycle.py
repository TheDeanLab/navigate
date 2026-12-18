"""Application exit releases only its own viewer before stopping worker threads."""

import subprocess
import threading
from unittest.mock import MagicMock

from navigate.controller.controller import Controller


def make_controller():
    controller = Controller.__new__(Controller)
    controller.threads_pool = MagicMock()
    controller._run_on_main_thread = MagicMock()
    controller.execute = MagicMock()
    return controller


def run_shutdown_worker(controller):
    resource, worker = controller.threads_pool.createThread.call_args.args
    assert resource == "slab_files"
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive()
    callback, *args = controller._run_on_main_thread.call_args.args
    callback(*args)


def test_exit_waits_for_owned_viewer_and_does_not_block_tk():
    controller = make_controller()
    process = MagicMock()
    process.poll.return_value = None
    process.wait.return_value = 0
    controller._slab_viewer_process = process

    assert controller._close_slab_viewer_before_exit()
    assert controller._close_slab_viewer_before_exit()
    controller.threads_pool.createThread.assert_called_once()
    process.terminate.assert_not_called()
    controller.execute.assert_not_called()

    run_shutdown_worker(controller)
    process.stdin.close.assert_called_once_with()
    process.terminate.assert_not_called()
    process.wait.assert_called_once_with(timeout=10)
    assert controller._slab_viewer_process is None
    assert not controller._slab_viewer_closing
    controller.execute.assert_called_once_with("exit")


def test_exit_queues_after_inflight_viewer_startup():
    controller = make_controller()
    controller._slab_viewer_launching = True
    assert controller._close_slab_viewer_before_exit()
    process = MagicMock()
    process.poll.return_value = None
    process.wait.return_value = 0
    controller._slab_viewer_process = process
    controller._slab_viewer_launching = False
    run_shutdown_worker(controller)
    process.stdin.close.assert_called_once_with()
    process.terminate.assert_not_called()
    controller.execute.assert_called_once_with("exit")


def test_exit_retains_viewer_on_shutdown_timeout(monkeypatch):
    warning = MagicMock()
    monkeypatch.setattr(
        "navigate.controller.controller.messagebox.showwarning", warning
    )
    controller = make_controller()
    process = MagicMock()
    process.poll.return_value = None
    process.wait.return_value = 0
    process.wait.side_effect = subprocess.TimeoutExpired("viewer", 10)
    controller._slab_viewer_process = process
    assert controller._close_slab_viewer_before_exit()
    run_shutdown_worker(controller)
    controller.execute.assert_not_called()
    assert controller._slab_viewer_process is process
    assert not controller._slab_viewer_closing
    assert "Could not confirm" in warning.call_args.args[1]


def test_exit_without_owned_viewer_does_not_schedule_work():
    controller = make_controller()
    assert not controller._close_slab_viewer_before_exit()
    controller.threads_pool.createThread.assert_not_called()
