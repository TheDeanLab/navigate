"""Real Tk event dispatch for image zoom and nested scrolling on X11."""

import tkinter as tk
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from navigate.controller.sub_controllers.camera_view import (
    CameraViewController,
    MIPViewController,
)
from navigate.controller.sub_controllers.keystrokes import KeystrokeController
from navigate.view.custom_widgets.mouse_wheel import wheel_steps
from navigate.view.custom_widgets.scrollbars import ScrolledFrame
from navigate.view.main_window_content.multiposition_tab import MultiPositionTable
from test.controller.sub_controllers.test_keystrokes import build_keystroke_test_context


def emit_wheel(widget, direction, **kwargs):
    """Generate the native X11 wheel event for the installed Tk version."""
    if int(widget.tk.call("package", "require", "Tk").split(".")[0]) >= 9:
        widget.event_generate("<MouseWheel>", delta=120 * direction, **kwargs)
    else:
        widget.event_generate("<Button-4>" if direction > 0 else "<Button-5>", **kwargs)


@pytest.fixture
def wheel_window(tk_root):
    if tk_root.tk.call("tk", "windowingsystem") != "x11":
        pytest.skip("X11 event integration")
    top = tk.Toplevel(tk_root)
    top.geometry("500x400")
    scrolled = ScrolledFrame(top)
    scrolled.pack(fill="both", expand=True)
    scrolled.unbind_autosize()
    scrolled.canvas.itemconfigure(scrolled.interior_window, width=600, height=1200)
    scrolled.canvas.configure(scrollregion=(0, 0, 2000, 2000))
    view, parent = build_keystroke_test_context()
    view.root = top
    view.scroll_frame = scrolled
    canvases = [tk.Canvas(scrolled.interior, width=120, height=100) for _ in range(2)]
    for canvas in canvases:
        canvas.pack()
    view.camera_waveform.camera_tab.canvas = canvases[0]
    view.camera_waveform.mip_tab.canvas = canvases[1]
    yield top, scrolled, view, parent
    top.destroy()


def zoom_controller(cls):
    c = cls.__new__(cls)
    c.canvas_width, c.canvas_height = 120, 100
    c.canvas_width_scale = c.canvas_height_scale = 1
    c.view = SimpleNamespace(canvas_width=120, canvas_height=100)
    c.zoom_width, c.zoom_height = 120, 100
    c.zoom_scale = c.zoom_value = 1
    c.zoom_rect = np.array([[0, 120], [0, 100]])
    c.zoom_offset = np.zeros((2, 1))
    c.image = np.arange(12000).reshape(100, 120)
    c._redraw_current_view = MagicMock(side_effect=lambda: c.digital_zoom())
    c.left_click = c.popup_menu = MagicMock()
    return c


@pytest.mark.parametrize(
    "cls,index", [(CameraViewController, 0), (MIPViewController, 1)]
)
def test_x11_wheel_zooms_image_without_scrolling_window(wheel_window, cls, index):
    top, scrolled, view, parent = wheel_window
    c = zoom_controller(cls)
    if index == 0:
        parent.camera_view_controller = c
    else:
        parent.mip_setting_controller = c
    KeystrokeController(view, parent)
    top.update()
    canvas = [
        view.camera_waveform.camera_tab.canvas,
        view.camera_waveform.mip_tab.canvas,
    ][index]
    before = scrolled.canvas.yview()
    emit_wheel(canvas, 1, x=60, y=50)
    top.update()
    assert c.zoom_scale > 1
    crop = c.digital_zoom()
    assert crop.shape[0] < 100 and crop.shape[1] < 120
    assert crop[0, 0] > c.image[0, 0]
    assert scrolled.canvas.yview() == before
    emit_wheel(canvas, -1, x=60, y=50)
    top.update()
    assert c.zoom_scale == pytest.approx(1)
    np.testing.assert_array_equal(c.digital_zoom(), c.image)
    assert scrolled.canvas.yview() == before


def test_x11_main_scroll_vertical_horizontal_and_numlock(wheel_window):
    top, scrolled, view, parent = wheel_window
    KeystrokeController(view, parent)
    top.update()
    scrolled.canvas.yview_moveto(0.5)
    scrolled.canvas.xview_moveto(0.5)
    before_x, before_y = scrolled.canvas.xview(), scrolled.canvas.yview()
    emit_wheel(scrolled.interior, -1, state=0x10)
    top.update()
    assert scrolled.canvas.yview()[0] > before_y[0]
    assert scrolled.canvas.xview() == before_x
    current_y = scrolled.canvas.yview()
    emit_wheel(scrolled.interior, 1, state=0x11)
    top.update()
    assert scrolled.canvas.xview()[0] < before_x[0]
    assert scrolled.canvas.yview() == current_y


@pytest.mark.parametrize("kind", ["listbox", "spinbox", "combobox", "table"])
def test_nested_widget_owns_x11_wheel(wheel_window, kind):
    top, scrolled, view, parent = wheel_window
    if kind == "listbox":
        widget = tk.Listbox(scrolled.interior, height=3)
        for i in range(100):
            widget.insert("end", str(i))
        widget.pack()
        read = widget.yview
    elif kind == "spinbox":
        from tkinter import ttk

        widget = ttk.Spinbox(scrolled.interior, from_=0, to=100)
        widget.set(50)
        widget.pack()
        read = widget.get
    elif kind == "combobox":
        from tkinter import ttk

        widget = ttk.Combobox(
            scrolled.interior, values=["A", "B", "C"], state="readonly"
        )
        widget.current(0)
        widget.pack()
        read = widget.get
    else:
        import pandas as pd

        host = tk.Frame(scrolled.interior, width=200, height=80)
        host.pack()
        widget = MultiPositionTable(host, dataframe=pd.DataFrame({"X": range(100)}))
        widget.show()
        read = widget.yview
    KeystrokeController(view, parent)
    top.update()
    before_widget = read()
    before_outer = scrolled.canvas.yview()
    emit_wheel(widget, -1)
    top.update()
    assert read() != before_widget
    assert scrolled.canvas.yview() == before_outer


@pytest.mark.parametrize(
    "platform,delta,expected",
    [
        ("Windows", 120, 1),
        ("Windows", -240, -2),
        ("Darwin", 1, 1),
        ("Darwin", -3, -3),
        ("Linux", 120, 1),
        ("Linux", 0, 0),
        ("Windows", 30, 1),
    ],
)
def test_delta_wheels(platform, delta, expected, monkeypatch):
    monkeypatch.setattr(
        "navigate.view.custom_widgets.mouse_wheel.platform.system", lambda: platform
    )
    assert wheel_steps(SimpleNamespace(num="??", delta=delta)) == expected


@pytest.mark.parametrize("num,expected", [(4, 1), (5, -1)])
def test_x11_buttons_do_not_require_a_numeric_delta(num, expected):
    assert wheel_steps(SimpleNamespace(num=num, delta="??")) == expected


def test_zoom_limit_and_zero_delta_do_not_corrupt_zoom():
    c = zoom_controller(CameraViewController)
    c.zoom_width = c.zoom_height = 5
    before = (c.zoom_scale, c.zoom_width, c.zoom_height)
    c.mouse_wheel(SimpleNamespace(num=4, delta=0, x=50, y=50))
    assert (c.zoom_scale, c.zoom_width, c.zoom_height) == before
    c.mouse_wheel(SimpleNamespace(num="??", delta=0, x=50, y=50))
    assert (c.zoom_scale, c.zoom_width, c.zoom_height) == before
    c._redraw_current_view.assert_not_called()
