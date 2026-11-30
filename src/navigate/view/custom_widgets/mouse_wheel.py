"""Normalize Tk wheel events across X11, Windows, and macOS."""

import platform
import tkinter as tk

WHEEL_EVENTS = ("<MouseWheel>", "<Button-4>", "<Button-5>")


def wheel_steps(event: tk.Event) -> int:
    """Return signed wheel steps, positive upwards.

    Parameters
    ----------
    event : tk.Event
        X11 button event or a MouseWheel event with a delta.
    """
    number = getattr(event, "num", None)
    if number in (4, 5):
        return 1 if number == 4 else -1
    delta = getattr(event, "delta", 0)
    if not isinstance(delta, (int, float)) or not delta:
        return 0
    divisor = 1 if platform.system() == "Darwin" else 120
    return (1 if delta > 0 else -1) * max(1, int(abs(delta) / divisor))
