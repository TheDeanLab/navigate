"""Bounded Kinesis cache refreshes for stage motion settings."""

from contextlib import contextmanager
import ctypes
import time
from typing import Any, Callable, Iterator


@contextmanager
def _explicit_requests(dll: Any, prefix: str, serial: bytes) -> Iterator[None]:
    """Prevent background status packets from satisfying a parameter request."""
    interval = getattr(dll, f"{prefix}_PollingDuration")(serial)
    if not interval:
        yield
        return
    restart = getattr(dll, f"{prefix}_StartPolling")
    restart.restype = ctypes.c_bool
    getattr(dll, f"{prefix}_StopPolling")(serial)
    try:
        yield
    finally:
        if not restart(serial, interval):
            raise RuntimeError("Could not restore Kinesis polling")


def request_update(
    dll: Any, prefix: str, request: Callable, serial: bytes, *args: int
) -> None:
    """Wait for device traffic after requesting an update to the DLL cache.

    Kinesis getters return cached data. Its last-message clock covers the
    entire controller, so callers serialize requests under the motion lock.
    Leave existing monitoring in place and never drain the event queue.
    """
    age = ctypes.c_int64()
    received = getattr(dll, f"{prefix}_TimeSinceLastMsgReceived")
    received.restype = ctypes.c_bool
    timer = getattr(dll, f"{prefix}_EnableLastMsgTimer")
    timer.restype = None
    with _explicit_requests(dll, prefix, serial):
        monitored = received(serial, ctypes.byref(age))
        if not monitored:
            timer(serial, True, 2000)
        try:
            # Separate the preceding message from this request even when the
            # timer was just enabled or the previous reply arrived this instant.
            time.sleep(0.05)
            start = time.monotonic()
            request(serial, *args)
            time.sleep(0.1)
            while time.monotonic() - start < 1.0:
                if not received(serial, ctypes.byref(age)):
                    raise RuntimeError("Kinesis message monitoring unavailable")
                if 0 <= age.value <= (time.monotonic() - start) * 1000 + 1:
                    return
                time.sleep(0.01)
            raise TimeoutError("No Kinesis reply received. Refresh stage settings.")
        finally:
            if not monitored:
                timer(serial, False, 0)
