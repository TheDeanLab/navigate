"""The optical calibration view exposes reviewable settings and guarded actions."""

import gc
import tkinter as tk

import pytest

from navigate.view.popups.pixel_size_calibration_popup import PixelSizeCalibrationPopup


@pytest.fixture
def popup():
    root = tk.Tk()
    root.withdraw()
    view = PixelSizeCalibrationPopup(root)
    yield view
    root.update_idletasks()
    root.destroy()
    view.variables.clear()
    view.context = view.status = None
    gc.collect()


def test_actions_follow_scan_and_acceptance_state(popup):
    assert str(popup.buttons["accept"]["state"]) == "disabled"
    assert str(popup.buttons["cancel"]["state"]) == "disabled"
    popup.set_busy(True)
    assert all(str(widget["state"]) == "disabled" for widget in popup.inputs.values())
    assert str(popup.buttons["cancel"]["state"]) == "normal"
    popup.set_busy(False, acceptable=True)
    assert str(popup.inputs["axis"]["state"]) == "readonly"
    assert str(popup.buttons["accept"]["state"]) == "normal"
    assert popup.variables["reverse"].get()
    assert popup.variables["return_to_start"].get()


def test_residual_plot_keeps_subpixel_scale_visible(popup):
    popup.plot({"fits": [], "samples": []})
    low, high = popup.axes[1].get_ylim()
    assert low <= -0.5 and high >= 0.5
    assert "unbinned" in popup.axes[0].get_ylabel()
    popup.popup.update_idletasks()
    for button in popup.buttons.values():
        assert (
            button.winfo_rooty() + button.winfo_height()
            <= popup.popup.winfo_rooty() + popup.popup.winfo_height()
        )
