"""Incoming channels retain their pixels and identity through Tk redraws."""

from unittest.mock import MagicMock
import tkinter as tk

from navigate.view.main_application_window import MainApp
from test.model.dummy import DummyController

import numpy as np
import pytest

from navigate.controller.sub_controllers.camera_view import CameraViewController


@pytest.fixture
def camera(tk_root):
    top = tk.Toplevel(tk_root)
    dummy_controller = DummyController(MainApp(top))
    top.update()
    model = MagicMock()
    model.get_offset_variance_maps.return_value = (None, None)
    dummy_controller.model = model
    c = CameraViewController(
        dummy_controller.view.camera_waveform.camera_tab, dummy_controller
    )
    c.view.master.select(c.view)
    c.view.live_frame.live.set("Live")
    state = {
        "channels": {
            "channel_1": {"is_selected": True},
            "channel_3": {"is_selected": True},
        },
        "number_z_steps": 3,
        "stack_cycling_mode": "per_stack",
        "image_mode": "z-stack",
    }
    c.initialize_non_live_display(state, {"img_x_pixels": 32, "img_y_pixels": 32})
    c._min_frame_interval = 0
    c.display_mode_widgets["mode"].set("Single")
    c._on_display_mode_changed()
    c.populate_image = MagicMock()
    c._render_single_multichannel_frame = MagicMock(
        wraps=c._render_single_multichannel_frame
    )
    yield c
    if c._display_after_id is not None:
        c.view.after_cancel(c._display_after_id)
    c.view.update_idletasks()
    top.destroy()


def frame(value):
    return np.full((32, 32), value, dtype=np.uint16)


@pytest.mark.parametrize("mode", ["per_z", "per_stack"])
def test_single_live_renders_every_incoming_channel(camera, mode):
    camera.stack_cycling_mode = mode
    channels = ["CH1", "CH3"] * 3 if mode == "per_z" else ["CH1"] * 3 + ["CH3"] * 3
    for i, channel in enumerate(channels):
        incoming = frame(100 + i)
        camera.try_to_display_image(incoming)
        camera.view.update()
        args, kwargs = camera._render_single_multichannel_frame.call_args
        assert args[0] == channel
        np.testing.assert_array_equal(args[1], incoming)
        assert camera.image_metrics["Channel"].get() == int(channel[2:])
        assert kwargs["channel_signature"][1] == camera.selected_channels.index(channel)
    assert camera._render_single_multichannel_frame.call_count == 6


@pytest.mark.parametrize("mode", ["per_z", "per_stack"])
def test_coalesced_last_frame_keeps_channel_and_pixels(camera, mode):
    camera.stack_cycling_mode = mode
    for i in range(6):
        camera.try_to_display_image(frame(100 + i))
    camera.view.update()
    assert camera._render_single_multichannel_frame.call_count == 1
    args, kwargs = camera._render_single_multichannel_frame.call_args
    assert args[0] == "CH3"
    np.testing.assert_array_equal(args[1], frame(105))
    assert kwargs["channel_signature"] == ("camera", 1, 2, 1)


def test_rate_limit_delivers_final_frame_without_another_arrival(camera):
    camera.stack_cycling_mode = "per_z"
    camera.try_to_display_image(frame(100))
    camera.view.update()
    camera._min_frame_interval = 0.02
    camera.try_to_display_image(frame(200))
    root = camera.view.winfo_toplevel()
    root.after(40, root.quit)
    root.mainloop()
    assert camera._render_single_multichannel_frame.call_count == 2
    args, _ = camera._render_single_multichannel_frame.call_args
    assert args[0] == "CH3"
    np.testing.assert_array_equal(args[1], frame(200))


def test_slice_channel_selection_and_zoom_preserve_selected_frame(camera):
    for i in range(6):
        camera.try_to_display_image(frame(100 + i))
    camera.view.update()
    camera.view.live_frame.live.set("Slice")
    camera.update_display_state()
    assert not camera.view.live_frame.channel.instate(["disabled"])
    camera.view.live_frame.channel.set("CH3")
    camera.view.slider.set(2)
    camera.slider_update()
    args, _ = camera._render_single_multichannel_frame.call_args
    assert args[0] == "CH3"
    np.testing.assert_array_equal(args[1], frame(105))
    camera._redraw_current_view()
    assert camera._render_single_multichannel_frame.call_args.args[0] == "CH3"
    assert camera.view.slider.get() == 2


def test_overlay_still_collects_both_channels(camera):
    camera.display_mode_widgets["mode"].set("Overlay")
    camera._on_display_mode_changed()
    camera._compose_overlay_from_channels = MagicMock(
        wraps=camera._compose_overlay_from_channels
    )
    for i in range(6):
        camera.try_to_display_image(frame(100 + i))
        camera.view.update()
    assert camera.image_metrics["Channel"].get() == 3
    images = camera._compose_overlay_from_channels.call_args.args[0]
    np.testing.assert_array_equal(images["CH1"], frame(102))
    np.testing.assert_array_equal(images["CH3"], frame(105))


def _enable_overlay(camera, mode):
    camera.stack_cycling_mode = mode
    camera.display_mode_widgets["mode"].set("Overlay")
    camera._on_display_mode_changed()
    camera._compose_overlay_from_channels = MagicMock(
        wraps=camera._compose_overlay_from_channels
    )
    camera.populate_image.reset_mock()


def _feed(camera, values):
    """Deliver frames one at a time and return the draw count after each."""
    draws = []
    for value in values:
        before = camera.populate_image.call_count
        camera.try_to_display_image(frame(value))
        camera.view.update()
        draws.append(camera.populate_image.call_count - before)
    return draws


def _composed_values(camera):
    images = camera._compose_overlay_from_channels.call_args.args[0]
    return {name: int(image[0, 0]) for name, image in images.items()}


def test_overlay_per_stack_updates_during_first_channel_stack(camera):
    _enable_overlay(camera, "per_stack")
    # CH1 z0..z2 then CH3 z0..z2: every frame must reach the canvas.
    assert _feed(camera, [100, 101, 102]) == [1, 1, 1]
    assert _composed_values(camera) == {"CH1": 102}
    assert _feed(camera, [103, 104, 105]) == [1, 1, 1]
    assert _composed_values(camera) == {"CH1": 102, "CH3": 105}


def test_overlay_per_z_draws_once_per_completed_plane(camera):
    _enable_overlay(camera, "per_z")
    assert _feed(camera, range(100, 106)) == [0, 1, 0, 1, 0, 1]
    assert _composed_values(camera) == {"CH1": 104, "CH3": 105}


@pytest.mark.parametrize("mode", ["per_z", "per_stack"])
def test_overlay_never_composites_previous_volume(camera, mode):
    _enable_overlay(camera, mode)
    _feed(camera, range(100, 106))
    # The next position starts with CH1 at z0; the spool still holds the
    # previous position's CH3 for every plane.
    draws = _feed(camera, [900])
    if mode == "per_z":
        assert draws == [0]
        _feed(camera, [901])
        assert _composed_values(camera) == {"CH1": 900, "CH3": 901}
    else:
        assert draws == [1]
        assert _composed_values(camera) == {"CH1": 900}


def test_overlay_coalescing_keeps_last_drawable_plane(camera):
    _enable_overlay(camera, "per_z")
    # CH1/CH3 at z0 complete a plane; CH1 at z1 arrives before the redraw.
    for value in (100, 101, 102):
        camera.try_to_display_image(frame(value))
    camera.view.update()
    assert camera.populate_image.call_count == 1
    assert _composed_values(camera) == {"CH1": 100, "CH3": 101}
    assert camera.image_metrics["Channel"].get() == 3


def test_overlay_redraw_uses_last_drawn_plane(camera):
    _enable_overlay(camera, "per_z")
    _feed(camera, [100, 101, 102])  # z1 is incomplete
    camera.populate_image.reset_mock()
    camera._redraw_current_view()
    camera.view.update()
    assert camera.populate_image.call_count == 1
    assert _composed_values(camera) == {"CH1": 100, "CH3": 101}


@pytest.mark.parametrize("size", [474, 512])
def test_unzoomed_view_includes_last_row_and_column(camera, size):
    # 474 * (32 / 474) == 31.999999999999996; truncation dropped the last pixel.
    camera.update_canvas_size(size, size)
    camera.reset_display(False, False)
    y_slice, x_slice = camera._prepare_zoom_window()
    assert (y_slice.start, y_slice.stop) == (0, 32)
    assert (x_slice.start, x_slice.stop) == (0, 32)


def test_linux_wheel_changes_rendered_camera_pixels(camera):
    from navigate.controller.sub_controllers.keystrokes import KeystrokeController
    from test.controller.sub_controllers.test_keystrokes import (
        build_keystroke_test_context,
    )
    from test.controller.sub_controllers.test_linux_mouse_wheel import emit_wheel

    if camera.view.tk.call("tk", "windowingsystem") != "x11":
        pytest.skip("X11 event integration")
    _, parent = build_keystroke_test_context()
    parent.camera_view_controller = camera
    KeystrokeController(camera.parent_controller.view, parent)
    camera.try_to_display_image(np.arange(1024, dtype=np.uint16).reshape(32, 32))
    camera.view.update()
    before = camera.populate_image.call_args.args[0].copy()
    x, y = camera.canvas_width // 2, camera.canvas_height // 2
    emit_wheel(camera.canvas, 1, x=x, y=y)
    camera.view.update()
    after = camera.populate_image.call_args.args[0]
    assert camera.zoom_scale > 1
    assert not np.array_equal(before, after)
    emit_wheel(camera.canvas, -1, x=x, y=y)
    camera.view.update()
    assert camera.zoom_scale == pytest.approx(1)
    np.testing.assert_array_equal(camera.populate_image.call_args.args[0], before)


def test_slice_selection_supersedes_queued_live_frame(camera):
    for i in range(6):
        camera.try_to_display_image(frame(100 + i))
    # CH3 is still queued when the user selects a CH1 slice.
    camera.view.live_frame.live.set("Slice")
    camera.update_display_state()
    camera.view.live_frame.channel.set("CH1")
    camera.slider_update()
    camera.view.update()
    args, _ = camera._render_single_multichannel_frame.call_args
    assert args[0] == "CH1"
    np.testing.assert_array_equal(args[1], frame(101))
