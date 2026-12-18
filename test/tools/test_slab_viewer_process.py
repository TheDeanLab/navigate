"""Viewer ownership uses a portable pipe and confirms readiness explicitly."""

import json
import subprocess
from unittest.mock import MagicMock

import pytest

from navigate.tools.slab_viewer_process import (
    READY_PREFIX,
    stop_viewer_process,
    wait_for_viewer_ready,
)


def test_shutdown_timeout_keeps_process_alive_for_later_recovery():
    process = MagicMock()
    process.poll.return_value = None
    process.wait.side_effect = subprocess.TimeoutExpired("viewer", 10)
    with pytest.raises(subprocess.TimeoutExpired):
        stop_viewer_process(process)
    process.stdin.close.assert_called_once()
    process.terminate.assert_not_called()
    process.kill.assert_not_called()


def test_nonzero_exit_never_claims_dataset_release():
    process = MagicMock()
    process.poll.return_value = 1
    process.wait.return_value = 1
    with pytest.raises(RuntimeError, match="release is not confirmed"):
        stop_viewer_process(process)


def test_ready_ignores_stale_log_lines_and_waits_for_this_launch(tmp_path):
    path = tmp_path / "viewer-launch.log"
    path.write_text(READY_PREFIX + json.dumps({"url": "old"}) + "\n")
    offset = path.stat().st_size
    with path.open("a") as stream:
        stream.write("slow imports and verification\n")
        stream.write(READY_PREFIX + json.dumps({"url": "new"}) + "\n")
    process = MagicMock()
    process.poll.return_value = None
    assert wait_for_viewer_ready(process, path, offset) == "new"


def test_delayed_launch_error_is_reported_instead_of_false_ready(tmp_path, monkeypatch):
    path = tmp_path / "viewer-launch.log"
    path.write_text("loading...\n")
    process = MagicMock()
    process.poll.side_effect = [None, None, 1]
    sleeps = []
    monkeypatch.setattr(
        "navigate.tools.slab_viewer_process.time.sleep",
        lambda delay: sleeps.append(delay),
    )
    with pytest.raises(RuntimeError, match="exited before readiness"):
        wait_for_viewer_ready(process, path, 0)
    assert len(sleeps) == 2


def test_ready_timeout_is_bounded(tmp_path):
    path = tmp_path / "viewer-launch.log"
    path.write_text("")
    process = MagicMock()
    process.poll.return_value = None
    with pytest.raises(TimeoutError, match="startup timed out"):
        wait_for_viewer_ready(process, path, 0, timeout=0)
