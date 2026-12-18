# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Cross-platform lifecycle helpers for the separately owned slab viewer.

Call these blocking helpers only on a controller worker. Closing the launcher's
stdin requests normal Python cleanup on Windows as well as POSIX; forcibly
terminating it can strand the acquisition's read lease.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import time
from typing import Any

READY_PREFIX = "NAVIGATE_VIEWER_READY "


def stop_viewer_process(process: subprocess.Popen[Any], timeout: float = 10) -> None:
    """Request graceful shutdown and confirm cleanup without killing the owner."""
    if process.poll() is None:
        if process.stdin is None:
            raise RuntimeError("Viewer has no graceful shutdown channel")
        process.stdin.close()
    code = process.wait(timeout=timeout)
    if code != 0:
        raise RuntimeError(
            f"Viewer exited with status {code}; dataset release is not confirmed. "
            "Inspect viewer-launch.log before recovering its lease."
        )


def wait_for_viewer_ready(
    process: subprocess.Popen[Any],
    log_path: Path,
    offset: int,
    timeout: float = 300,
) -> str:
    """Wait for explicit readiness, allowing large inventories time to verify.

    The five-minute default covers source verification and cold imports. Polling
    stays on the file worker and never blocks Tk. A failed child is reported
    immediately rather than waiting for the full budget.
    """
    deadline = time.monotonic() + timeout
    pending = b""
    with log_path.open("rb") as log:
        log.seek(offset)
        while True:
            pending += log.read()
            lines = pending.split(b"\n")
            pending = lines.pop()
            for line in lines:
                text = line.decode("utf-8", errors="replace")
                if text.startswith(READY_PREFIX):
                    url = json.loads(text[len(READY_PREFIX) :])["url"]
                    if process.poll() is not None:
                        break
                    return str(url)
            code = process.poll()
            if code is not None:
                raise RuntimeError(
                    f"Viewer exited before readiness (status {code}); see {log_path}"
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Viewer startup timed out; see {log_path}")
            time.sleep(0.05)
