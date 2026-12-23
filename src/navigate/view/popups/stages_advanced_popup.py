# Copyright (c) 2021-2026  The University of Texas Southwestern Medical Center.
# All rights reserved.
# Redistribution and use in source and binary forms, with or without
# modification, are permitted for academic and research use only (subject to the
# limitations in the disclaimer below) provided that the following conditions are met:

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

# Standard Library Imports
import tkinter as tk
from tkinter import ttk

# Local Imports
from navigate.config.stage_settings import DEFAULT_STAGE_EDITOR_BOUNDS
from navigate.view.custom_widgets.popup import PopUp
from navigate.view.custom_widgets.validation import ValidatedSpinbox, ValidatedCombobox
from navigate.view.custom_widgets.LabelInputWidgetFactory import LabelInput
from navigate.view.custom_widgets.hover import HoverButton, HoverCheckButton
from navigate.view.theme import get_theme_space_px

# A negative ttk width is a minimum. Longer labels expand to fit the font.
_BUTTON_WIDTH = -6


class AdvancedStageParametersPopup:
    """Class creates the popup to set advanced stage parameters."""

    def __init__(self, root, *args, **kwargs):
        """Initialize the stage settings popup.

        Parameters
        ----------
        root : tkinter.Tk
            Root window of the application.
        args : list
            List of arguments.
        kwargs : dict
            Dictionary of keyword arguments.
        """
        #: PopUp: Popup window for the selected microscope.
        self.popup = PopUp(
            root,
            name="Advanced Stage Parameters",
            size="+320+180",
            top=False,
            transient=False,
        )
        self.popup.resizable(tk.TRUE, tk.TRUE)

        # Creating the frame for the popup
        self.frame = self.popup.content_frame

        #: dict: Dictionary to hold the buttons for updating limits.
        self.buttons = {}

        #: dict: Dictionary to hold the spinboxes for stage limits.
        self.spinboxes = {}

        #: dict: Dictionary to hold the flip flags for each stage.
        self.flip_flags = {}

        #: dict: Dictionary to hold the flip buttons for each stage.
        self.flip_button = {}

        #: BooleanVar: Variable to hold the state of the stage limits checkbox.
        self.enable_stage_limits_var = None

        #: Checkbutton: Checkbox for the stage limits.
        self.stage_limits_enabled = None

        #: BooleanVar: Requested idle position polling for the selected microscope.
        self.enable_stage_polling_var = None
        #: HoverCheckButton: Available only for supported stage configurations.
        self.stage_polling_enabled = None

        #: HoverCheckButton: Button to save the limits.
        self.save_button = None

        #: LabelInput: Dropdown for selecting the microscope.
        self.microscope = LabelInput(
            self.frame,
            label_pos="left",
            label="Microscope",
            input_class=ValidatedCombobox,
            input_var=tk.StringVar(),
            label_args={"style": "Title.TLabel"},
            input_args={
                "state": "readonly",
            },
        )
        self.microscope.grid(
            row=0,
            column=0,
            padx=get_theme_space_px(5),
            pady=get_theme_space_px(5),
            sticky="ew",
        )

        #: dict: Boxed columns on the Stage Limits tab.
        self.column_frames = {}
        #: dict: Boxed columns on the Stage Velocity tab.
        self.motion_frames = {}

        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=1)
        #: ttk.Notebook: The scope selector applies to every tab.
        self.notebook = ttk.Notebook(self.frame)
        self.notebook.grid(row=1, column=0, sticky="nsew", padx=5, pady=5)
        self._row_pad = get_theme_space_px(5)
        inset = (self._row_pad, get_theme_space_px(10))
        self.limits_tab = ttk.Frame(self.notebook, padding=inset)
        self.velocity_tab = ttk.Frame(self.notebook, padding=inset)
        self.notebook.add(self.limits_tab, text="Stage Limits")
        self.notebook.add(self.velocity_tab, text="Stage Velocity")
        self.motion_entries = {}
        #: dict: Per-axis lower and upper bounds saved independently of live settings.
        self.velocity_limits = {}
        self.motion_units = {}
        self.motion_buttons = {}
        self.motion_notes = {}

    def _stage_columns(
        self, tab: ttk.Frame, stages: list[str], columns: dict[str, str]
    ) -> dict[str, ttk.LabelFrame]:
        """Group related controls and align axis labels across both tabs."""
        pad = self._row_pad
        frames = {}
        for column, (key, title) in enumerate(columns.items()):
            frame = ttk.LabelFrame(tab, text=title)
            frame.grid(
                row=0, column=column, padx=pad, pady=(pad, 3 * pad), sticky="nsew"
            )
            frame.columnconfigure(0, weight=1)
            for row in range(len(stages)):
                frame.rowconfigure(row, weight=1, uniform="axis")
            tab.columnconfigure(column, weight=1)
            frames[key] = frame

        for row, axis in enumerate(stages):
            ttk.Label(
                frames["stage"], text=axis.capitalize(), style="BodyBold.TLabel"
            ).grid(row=row, column=0, padx=pad, sticky="w")
        return frames

    def populate_view(
        self,
        stages: list,
        min_dict: dict,
        max_dict: dict,
        flip_axes: dict,
        offsets: dict,
        home_dict: dict,
        editor_bounds: tuple[float, float] = DEFAULT_STAGE_EDITOR_BOUNDS,
    ) -> None:
        """Populate the view with the stages.

        Add the widgets to the view for each stage in alphabetical order.
        Creates a row for each stage with: stage name, min_dict limit spinbox,
        update min_dict button, max limit spinbox, and update max button.

        Parameters
        ----------
        stages : list
            The list of stage names as strings.
        min_dict : dict
            A dictionary containing the minimum limits for each stage.
        max_dict : dict
            A dictionary containing the maximum limits for each stage.
        flip_axes : dict
            A dictionary containing the flip flags for each stage.
        offsets : dict
            A dictionary containing the offsets for each stage.
        home_dict : dict
            Optional software home coordinates by axis.
        editor_bounds : tuple of float, optional
            Minimum and maximum editable linear coordinates in micrometers.
        """
        pad = self._row_pad
        stages = sorted(stages)
        columns = {
            "stage": "Stage",
            "min": "Minimum Stage Limit",
            "max": "Maximum Stage Limit",
            "home": "Home Position",
            "offset": "Stage Offsets",
            "flip": "Reverse Direction",
        }
        self.column_frames = self._stage_columns(self.limits_tab, stages, columns)
        for row, axis in enumerate(stages):
            values = {
                "min": min_dict.get(axis, 0),
                "max": max_dict.get(axis, 0),
                "home": home_dict.get(axis, ""),
                "offset": offsets.get(axis, 0),
            }
            # A missing home must stay blank, even for long-travel stages.
            if values["home"] in (None, "None"):
                values["home"] = ""
            # Keep existing coordinates editable even outside a new GUI range.
            bounds = list((-100000, 100000) if axis == "theta" else editor_bounds)
            bounds.extend(float(v) for v in values.values() if v not in ("", None))
            for key, value in values.items():
                name = f"{axis}_{key}"
                frame = self.column_frames[key]
                entry = ValidatedSpinbox(
                    frame,
                    from_=min(bounds),
                    to=max(bounds),
                    width=13,
                    format="%.3f",
                    increment=1 if key == "offset" else 0.1,
                    required=key != "home",
                )
                entry.set_precision(-3)
                entry.set(value)
                entry.grid(row=row, column=0, padx=pad, pady=pad)
                label = columns[key].lower()
                entry.hover.setdescription(
                    f"The relative offset between microscope instances for {axis}."
                    if key == "offset"
                    else f"Set the {label} for {axis}."
                )
                self.spinboxes[name] = entry
                if key != "offset":
                    button = HoverButton(frame, text="Update", width=_BUTTON_WIDTH)
                    button.grid(row=row, column=1, padx=pad, pady=pad)
                    button.hover.setdescription(
                        f"Use the current {axis} position as the {label}."
                    )
                    self.buttons[name] = button

            flag = tk.BooleanVar(
                master=self.limits_tab, value=flip_axes.get(axis, False)
            )
            self.flip_flags[axis] = flag
            button = HoverCheckButton(self.column_frames["flip"], variable=flag)
            button.grid(row=row, column=0, padx=pad)
            button.hover.setdescription(
                f"Reverse the direction of movement for {axis}."
            )
            self.flip_button[axis] = button

        # Provide a checkbox to disable the stage limits.
        controls = ttk.Frame(self.limits_tab)
        controls.grid(
            row=2,
            column=0,
            columnspan=5,
            sticky="w",
            padx=get_theme_space_px(5),
            pady=get_theme_space_px(5),
        )
        self.enable_stage_limits_var = tk.BooleanVar(master=self.frame)
        self.stage_limits_enabled = HoverCheckButton(
            controls,
            text="Stage Limits Enabled",
            variable=self.enable_stage_limits_var,
            style="BodyBold.TCheckbutton",
        )
        self.stage_limits_enabled.grid(
            row=0,
            column=0,
            padx=get_theme_space_px(5),
            pady=get_theme_space_px(5),
            sticky="w",
        )
        self.stage_limits_enabled.hover.setdescription(
            "Enable or disable the stage limits. If disabled, the limits will not be "
            "enforced."
        )

        self.enable_stage_polling_var = tk.BooleanVar(master=self.frame)
        self.stage_polling_enabled = HoverCheckButton(
            controls,
            text="Stage Polling Enabled",
            variable=self.enable_stage_polling_var,
            style="BodyBold.TCheckbutton",
        )
        self.stage_polling_enabled.grid(
            row=0,
            column=1,
            sticky="w",
            padx=get_theme_space_px(5),
            pady=get_theme_space_px(5),
        )

        self.reset_limits_button = HoverButton(controls, text="Revert limits")
        self.reset_limits_button.grid(row=0, column=2, padx=get_theme_space_px(5))
        self.reset_limits_button.hover.setdescription(
            "Restore the last saved minimum, maximum and home values without moving the stage."
        )

        # Save button.
        self.save_button = HoverButton(
            self.limits_tab, text="Save", width=_BUTTON_WIDTH
        )
        self.save_button.grid(
            row=2,
            column=5,
            columnspan=1,
            padx=get_theme_space_px(5),
            pady=get_theme_space_px(5),
            sticky="e",
        )
        self.save_button.hover.setdescription(
            "Click to save the limits for all stages."
        )

        self._create_motion_controls(stages)
        self._create_servo_controls()

    def _create_motion_controls(self, stages: list[str]) -> None:
        """Build one common row per software axis, disabled until readback."""
        tab = self.velocity_tab
        pad = self._row_pad
        columns = {
            "stage": "Stage",
            "limits": "Allowed Velocity Range",
            "velocity": "Maximum Velocity",
            "acceleration": "Acceleration",
            "notes": "Notes",
            "actions": "Actions",
        }
        self.motion_frames = self._stage_columns(tab, stages, columns)
        tab.columnconfigure(4, minsize=240)
        limits = self.motion_frames["limits"]
        limits.columnconfigure(2, weight=1)
        for row, axis in enumerate(stages):
            self.velocity_limits[axis] = {}
            for column, bound in ((0, "min"), (2, "max")):
                entry = ttk.Entry(limits, width=9, state="disabled")
                entry.grid(row=row, column=column, padx=pad, pady=pad, sticky="ew")
                self.velocity_limits[axis][bound] = entry
            ttk.Label(limits, text="to").grid(row=row, column=1)
            self.motion_entries[axis] = {}
            self.motion_units[axis] = {}
            for name in ("velocity", "acceleration"):
                frame = self.motion_frames[name]
                entry = ttk.Entry(frame, width=13, state="disabled")
                entry.grid(row=row, column=0, padx=pad, pady=pad, sticky="ew")
                unit = ttk.Label(frame, width=10)
                unit.grid(row=row, column=1, padx=pad, sticky="w")
                self.motion_entries[axis][name] = entry
                self.motion_units[axis][name] = unit
            note = ttk.Label(self.motion_frames["notes"], wraplength=220)
            note.grid(row=row, column=0, padx=pad, sticky="w")
            self.motion_notes[axis] = note
            button = ttk.Button(
                self.motion_frames["actions"],
                text="Apply",
                width=_BUTTON_WIDTH,
                state="disabled",
            )
            button.grid(row=row, column=0, padx=pad, pady=pad)
            self.motion_buttons[axis] = button

        ttk.Label(
            tab,
            text="Save Limits stores the allowed ranges for this microscope. "
            "Apply changes the controller settings for one axis.",
            wraplength=700,
        ).grid(row=2, column=0, columnspan=4, padx=2 * pad, sticky="w")
        self.save_velocity_limits = ttk.Button(
            tab, text="Save Limits", width=_BUTTON_WIDTH, state="disabled"
        )
        self.save_velocity_limits.grid(row=2, column=4, padx=pad, pady=pad, sticky="e")
        self.motion_refresh = ttk.Button(tab, text="Refresh", width=_BUTTON_WIDTH)
        self.motion_refresh.grid(row=2, column=5, padx=pad, pady=pad, sticky="e")
        self.motion_status = tk.StringVar(master=tab)
        ttk.Label(tab, textvariable=self.motion_status, wraplength=780).grid(
            row=3, column=0, columnspan=6, padx=2 * pad, pady=pad, sticky="w"
        )

    def _create_servo_controls(self) -> None:
        """Add this tab only when the selected microscope supports profiles."""
        self.servo_frame = ttk.Frame(self.notebook, padding=10)
        self.servo_frame.columnconfigure(0, weight=1)
        controls = ttk.Frame(self.servo_frame)
        controls.grid(row=0, column=0, sticky="w")
        ttk.Label(controls, text="Axis").pack(side="left", padx=5)
        self.servo_axis = ttk.Combobox(controls, width=7, state="readonly")
        self.servo_axis.pack(side="left")
        ttk.Label(controls, text="Preset").pack(side="left", padx=5)
        self.servo_preset = ttk.Combobox(
            controls, values=list(range(1, 10)), width=4, state="readonly"
        )
        self.servo_preset.set("1")
        self.servo_preset.pack(side="left")
        self.servo_buttons = {}
        actions = ttk.Frame(self.servo_frame)
        actions.grid(row=1, column=0, sticky="w")
        for index, (operation, label) in enumerate(
            (
                ("read", "Refresh"),
                ("export", "Export backup…"),
                ("approve", "Approve current profile…"),
                ("use_profile", "Use approved profile…"),
                ("save_preset", "Save LIVE to startup…"),
                ("restore", "Restore approved LIVE…"),
                ("home", "Hardware home axis…"),
                ("home_stop", "Stop hardware home"),
                ("home_recover", "Recover homing cleanup"),
            )
        ):
            button = ttk.Button(actions, text=label, state="disabled")
            button.grid(row=index // 3, column=index % 3, padx=4, pady=3, sticky="ew")
            self.servo_buttons[operation] = button
        self.servo_status = tk.StringVar(
            master=self.frame, value="Discovering servo support…"
        )
        ttk.Label(
            self.servo_frame, textvariable=self.servo_status, wraplength=850
        ).grid(row=2, column=0, sticky="w", padx=5, pady=5)
        details = ttk.Frame(self.servo_frame)
        details.grid(row=3, column=0, sticky="nsew")
        details.columnconfigure(0, weight=1)
        self.servo_details = tk.Text(
            details, height=10, width=100, state="disabled", wrap="word"
        )
        self.servo_details.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(
            details, orient="vertical", command=self.servo_details.yview
        )
        scroll.grid(row=0, column=1, sticky="ns")
        self.servo_details.configure(yscrollcommand=scroll.set)
        ttk.Label(
            self.servo_frame,
            text="Preset writes are explicit. Ordinary Save and closing this window never write hardware tuning.",
            wraplength=850,
        ).grid(row=4, column=0, sticky="w", padx=5, pady=5)

    def clear_view(self) -> None:
        """Rebuild tab contents without replacing the microscope selector."""
        for tab in (self.limits_tab, self.velocity_tab):
            for widget in tab.winfo_children():
                widget.destroy()
        if getattr(self, "servo_frame", None) is not None:
            self.servo_frame.destroy()
            self.servo_frame = None
        for controls in (
            self.spinboxes,
            self.buttons,
            self.flip_button,
            self.flip_flags,
            self.column_frames,
            self.motion_frames,
            self.motion_entries,
            self.velocity_limits,
            self.motion_units,
            self.motion_buttons,
            self.motion_notes,
        ):
            controls.clear()
        self.stage_limits_enabled = None
        self.stage_polling_enabled = None
        self.enable_stage_polling_var = None
        self.save_button = None
