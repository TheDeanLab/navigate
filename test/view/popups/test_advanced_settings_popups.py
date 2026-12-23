# Copyright (c) 2021-2026  The University of Texas Southwestern Medical Center.
# All rights reserved.

# Redistribution and use in source and binary forms, with or without
# modification, are permitted for academic and research use only
# (subject to the limitations in the disclaimer below)
# provided that the following conditions are met:

#      * Redistributions of source code must retain the above copyright notice,
#      this list of conditions and the following disclaimer.

#      * Redistributions in binary form must reproduce the above copyright
#      notice, this list of conditions and the following disclaimer in the
#      documentation and/or other materials provided with the distribution.

#      * Neither the name of the copyright holders nor the names of its
#      contributors may be used to endorse or promote products derived from this
#      software without specific prior written permission.

# NO EXPRESS OR IMPLIED LICENSES TO ANY PARTY'S PATENT RIGHTS ARE GRANTED BY
# THIS LICENSE. THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND
# CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A
# PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR
# CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL,
# EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
# PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR
# BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER
# IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

from tkinter import ttk

import pytest

pytest.importorskip("pandastable")

from navigate.config.stage_settings import stage_editor_bounds
from navigate.view.popups.camera_setting_popup import AdvancedCameraSettingPopup
from navigate.view.popups.stages_advanced_popup import AdvancedStageParametersPopup


def test_advanced_camera_setting_popup_uses_typography_styles(tk_root):
    popup = AdvancedCameraSettingPopup(tk_root)
    popup.populate_view({"x": False, "y": True})
    tk_root.update_idletasks()

    assert popup.microscope.label.cget("style") == "Title.TLabel"

    axis_labels = [
        widget
        for widget in popup.column_frames["axis"].winfo_children()
        if isinstance(widget, ttk.Label)
    ]
    assert axis_labels
    assert all(label.cget("style") == "BodyBold.TLabel" for label in axis_labels)

    section_labels = [
        widget
        for widget in popup.camera_control_frame.winfo_children()
        if isinstance(widget, ttk.Label)
        and widget.cget("text")
        in {"Cooling Settings", "Temperature (°C)", "Trigger Source"}
    ]
    assert len(section_labels) == 3
    assert all(label.cget("style") == "Section.TLabel" for label in section_labels)

    popup.popup.destroy()


def test_advanced_stage_popup_uses_typography_styles(tk_root):
    popup = AdvancedStageParametersPopup(tk_root)
    popup.populate_view(
        stages=["x", "y"],
        min_dict={"x": -10, "y": -20},
        max_dict={"x": 10, "y": 20},
        flip_axes={"x": False, "y": True},
        offsets={"x": 0, "y": 0},
        home_dict={"x": None, "y": None},
    )
    tk_root.update_idletasks()

    assert popup.microscope.label.cget("style") == "Title.TLabel"

    stage_labels = [
        widget
        for widget in popup.column_frames["stage"].winfo_children()
        if isinstance(widget, ttk.Label)
    ]
    assert stage_labels
    assert all(label.cget("style") == "BodyBold.TLabel" for label in stage_labels)
    assert popup.stage_limits_enabled.cget("style") == "BodyBold.TCheckbutton"

    popup.popup.destroy()


@pytest.mark.parametrize(
    "settings, expected",
    [
        ({}, (-1000000, 1000000)),
        ({"min": -400000}, (-400000, 1000000)),
        ({"min": -500000, "max": 750000}, (-500000, 750000)),
        ({"min": 2, "max": 1}, (-1000000, 1000000)),
        ({"max": float("inf")}, (-1000000, 1000000)),
    ],
)
def test_stage_editor_bounds(settings: dict, expected: tuple) -> None:
    assert stage_editor_bounds({"stage_limits": settings}) == expected


def test_stage_limits_long_travel_and_existing_coordinates(tk_root) -> None:
    popup = AdvancedStageParametersPopup(tk_root)
    try:
        popup.populate_view(
            ["z", "f", "theta"],
            {"z": -100000, "f": -600000, "theta": 0},
            {"z": 100000, "f": 100000, "theta": 360},
            {},
            {"f": "850000.2"},
            {"f": None},
            editor_bounds=(-500000, 750000),
        )
        for field in ("min", "max", "home", "offset"):
            entry = popup.spinboxes[f"z_{field}"]
            assert entry.cget("from") == -500000
            assert entry.cget("to") == 750000
            entry.delete(0, "end")
            entry.insert(0, "-250000.5")
            assert entry.get() == "-250000.5"
            assert entry.trigger_focusout_validation()
            assert popup.spinboxes[f"f_{field}"].cget("from") == -600000
            assert popup.spinboxes[f"f_{field}"].cget("to") == 850000.2
        assert popup.spinboxes["f_home"].get() == ""
        assert popup.spinboxes["theta_max"].cget("to") == 100000
    finally:
        popup.popup.destroy()


def test_stage_tabs_use_matching_boxed_columns_and_axis_labels(tk_root):
    popup = AdvancedStageParametersPopup(tk_root)
    axes = ["f", "theta", "x", "y", "z"]
    try:
        popup.populate_view(axes, {}, {}, {}, {}, {})
        tk_root.update()
        frames = popup.column_frames
        for key in ("min", "max", "home"):
            assert isinstance(frames[key], ttk.LabelFrame)
            for axis in axes:
                assert popup.spinboxes[f"{axis}_{key}"].master is frames[key]
                assert popup.buttons[f"{axis}_{key}"].master is frames[key]

        motion = popup.motion_frames
        for axis in axes:
            for entry in popup.velocity_limits[axis].values():
                assert entry.master is motion["limits"]
            for key in ("velocity", "acceleration"):
                assert popup.motion_entries[axis][key].master is motion[key]
                assert popup.motion_units[axis][key].master is motion[key]
            assert popup.motion_notes[axis].master is motion["notes"]
            assert popup.motion_buttons[axis].master is motion["actions"]

        heights = set()
        for tab, groups in ((popup.limits_tab, frames), (popup.velocity_tab, motion)):
            popup.notebook.select(tab)
            tk_root.update()
            for group in groups.values():
                assert isinstance(group, ttk.LabelFrame)
                assert group.cget("style") == frames["stage"].cget("style")
                heights.update(group.grid_bbox(0, i)[3] for i in range(len(axes)))
            for row, axis in enumerate(axes):
                label = groups["stage"].grid_slaves(row=row, column=0)[0]
                assert label.cget("text") == axis.capitalize()
                assert label.cget("style") == "BodyBold.TLabel"
        assert len(heights) == 1
        assert heights.pop() > popup.motion_buttons["f"].winfo_reqheight()
    finally:
        popup.popup.destroy()


def test_stage_buttons_accommodate_their_full_labels(tk_root):
    popup = AdvancedStageParametersPopup(tk_root)
    try:
        popup.populate_view(["x"], {}, {}, {}, {}, {})
        probe = ttk.Button(popup.popup, width=0)
        for tab in (popup.limits_tab, popup.velocity_tab):
            popup.notebook.select(tab)
            tk_root.update()
            buttons = (
                (popup.buttons["x_min"], popup.reset_limits_button, popup.save_button)
                if tab is popup.limits_tab
                else (
                    popup.motion_buttons["x"],
                    popup.motion_refresh,
                    popup.save_velocity_limits,
                )
            )
            for button in buttons:
                probe.configure(text=button.cget("text"))
                tk_root.update_idletasks()
                assert button.winfo_width() >= probe.winfo_reqwidth()
    finally:
        popup.popup.destroy()
