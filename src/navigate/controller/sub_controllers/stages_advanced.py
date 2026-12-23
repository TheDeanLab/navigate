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
import logging
import math
import os
import time
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile
from tkinter import messagebox
from typing import Optional, TYPE_CHECKING

# Third Party Imports

# Local Imports
from navigate.config.config import update_config_dict
from navigate.config.stage_settings import (
    stage_editor_bounds,
    stage_position_polling_supported,
)
from navigate.tools.common_functions import copy_proxy_object
from navigate.tools.file_functions import write_to_yaml
from navigate.view.popups.stages_advanced_popup import AdvancedStageParametersPopup
from navigate.controller.configuration_controller import ConfigurationController
from navigate.controller.sub_controllers.stage_servo import StageServoController
from navigate.controller.sub_controllers.stage_motion import StageMotionController

if TYPE_CHECKING:
    from navigate.controller.controller import Controller

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)


class AdvancedStageParametersController:
    """Controller for the Advanced Stage Parameters popup."""

    def __init__(
        self,
        popup: AdvancedStageParametersPopup,
        parent_controller: "Controller",
        *args,
        **kwargs,
    ) -> None:
        """Initialize the AdvancedStageParametersController class.

        Parameters
        ----------
        root : tk.Tk
            The root window
        popup : AdvancedStageParametersPopup
            The popup window for stage limits
        parent_controller : Controller
            The parent controller that manages this popup
        *args
            Variable length argument list
        **kwargs
            Arbitrary keyword arguments
        """

        # Initialize the parent controller
        self.parent_controller = parent_controller

        #: PopUp: Popup window for the stage limits.
        self.view = popup

        #: ConfigurationController: Controller for the local configuration.
        self.local_config_controller = ConfigurationController(
            self.parent_controller.configuration
        )

        # Populate the list of microscopes in the dropdown.
        self.view.microscope.set_values(self.local_config_controller.microscope_list)

        #: str: The current microscope name.
        self.current_microscope = self.local_config_controller.microscope_name

        # Set the current microscope in the dropdown.
        self.view.microscope.set(self.current_microscope)

        #: dict: Stage configuration dictionary for the current microscope.
        self.stage_dict = self.local_config_controller.microscope_config["stage"]

        #: StageServoController: Optional servo-profile popup controls.
        self.servo_controller = StageServoController(self)
        #: StageMotionController: Per-axis velocity and acceleration controls.
        self.motion_controller = StageMotionController(self)
        self.update_microscope(in_initialization=True)

        # Add a trace to the microscope dropdown to detect microscope changes.
        self.view.microscope.variable.trace_add("write", self.update_microscope)

        # Configure traces for closing the window or pressing escape.
        self.view.popup.protocol("WM_DELETE_WINDOW", self.close_popup)
        self.view.popup.bind("<Escape>", lambda event: self.close_popup())

        #: dict: Current stage positions for the selected microscope.
        self.positions = None

        logger.debug("Stage limits popup initialized.")

    def showup(self):
        """This function will let the popup window show in front."""
        self.view.popup.deiconify()

    def save_stage_parameters(self) -> bool:
        """Save the current stage parameters to the configuration file."""

        # Clicking a ttk button may leave keyboard focus in the edited field.
        # Read all limits before publishing any of the pending values.
        pending = {}
        cleared_homes = []
        for key, box in self.view.spinboxes.items():
            if not key.endswith(("_min", "_max", "_home")):
                continue
            raw = box.get()
            if key.endswith("_home") and raw == "":
                cleared_homes.append(key)
                continue
            try:
                value = float(raw)
                if not math.isfinite(value) or not box.refresh_validation():
                    raise ValueError
            except ValueError:
                messagebox.showerror(
                    "Invalid stage limit", f"Check {key} before saving."
                )
                return False
            pending[key] = value
        for key, low in pending.items():
            if not key.endswith("_min"):
                continue
            axis = key[:-4]
            high = pending[axis + "_max"]
            if low > high:
                messagebox.showerror(
                    "Invalid stage limits",
                    f"The minimum for {axis} exceeds its maximum.",
                )
                return False
            home = pending.get(axis + "_home")
            if home is not None and not low <= home <= high:
                messagebox.showerror(
                    "Home outside stage limits",
                    f"{axis} home {home:g} is outside [{low:g}, {high:g}]. "
                    "Set an in-range home or clear the home field before saving.",
                )
                return False
        for key in cleared_homes:
            self.stage_dict.pop(key, None)
        self.stage_dict.update(pending)

        # Update the stage dictionary.
        update_config_dict(
            manager=self.parent_controller.manager,
            parent_dict=self.parent_controller.configuration["configuration"][
                "microscopes"
            ][self.current_microscope],
            config_name="stage",
            new_config=self.stage_dict,
        )

        # Save the updated configuration to a YAML file.
        write_to_yaml(
            content_dict=self.parent_controller.configuration["configuration"],
            filename=self.parent_controller.configuration_path,
        )

        # Update the configuration controller with the new configuration.
        self.parent_controller.configuration_controller.update_configuration()

        # Reinitialize the stage controller with the new configuration and update the stage device.
        self.parent_controller.execute("update_stage_limits", self.current_microscope)
        self._remember_limits()
        return True

    def save_velocity_limits(self, changes: dict[str, Optional[float]]) -> None:
        """Persist the selected microscope's ranges without applying live settings.

        A blank bound removes the corresponding key. Publish the changes to the
        shared stage mapping only after the entire file has been written.
        """
        parent = self.parent_controller
        configuration = parent.configuration["configuration"]
        draft = copy_proxy_object(configuration)
        name = self.current_microscope

        def update(stage: dict) -> None:
            for key, value in changes.items():
                if value is None:
                    stage.pop(key, None)
                else:
                    stage[key] = value

        update(draft["microscopes"][name]["stage"])
        # Replace the target atomically, leaving a linked configuration in place.
        path = Path(parent.configuration_path).resolve()
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            pending = Path(temp.name)
        try:
            write_to_yaml(content_dict=draft, filename=str(pending))
            if path.exists():
                original = path.stat()
                if hasattr(os, "chown"):
                    try:
                        os.chown(pending, original.st_uid, original.st_gid)
                    except PermissionError:
                        # A group member can keep the shared group but may not
                        # be allowed to assign the previous owner's user ID.
                        os.chown(pending, -1, original.st_gid)
                pending.chmod(S_IMODE(original.st_mode))
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
        update(configuration["microscopes"][name]["stage"])
        update(self.stage_dict)

    def toggle_limits(self, *args) -> None:
        """Toggle the stage limits on or off."""

        # Get the current state of the checkbox.
        limits_enabled = self.view.enable_stage_limits_var.get()

        # Update the stage controller with the new state.
        self.parent_controller.execute("stage_limits", limits_enabled)

        # Update the menu item state.
        if limits_enabled is True:
            self.parent_controller.menu_controller.disable_stage_limits.set(0)
        else:
            self.parent_controller.menu_controller.disable_stage_limits.set(1)

    def _polling_supported(self) -> bool:
        """Check the selected microscope, including Virtual Devices mode."""
        args = getattr(self.parent_controller, "args", None)
        return stage_position_polling_supported(
            self.stage_dict, bool(getattr(args, "synthetic_hardware", False))
        )

    def configure_stage_polling(self) -> None:
        """Populate polling state without modifying an unsupported configuration."""
        supported = self._polling_supported()
        self.view.enable_stage_polling_var.set(
            supported and self.stage_dict.get("position_polling", True)
        )
        self.view.stage_polling_enabled.configure(
            state="normal" if supported else "disabled",
            command=self.toggle_stage_polling,
        )
        self.view.stage_polling_enabled.hover.setdescription(
            "Refresh supported stage positions once per second while idle. "
            "Changes apply immediately; Save retains the setting."
            if supported
            else "Stage polling is available only for synthetic and ASI stages."
        )

    def toggle_stage_polling(self) -> None:
        """Apply an idle polling preference immediately to the selected microscope."""
        if not self._polling_supported():
            self.configure_stage_polling()
            return
        enabled = bool(self.view.enable_stage_polling_var.get())
        self.stage_dict["position_polling"] = enabled
        self.parent_controller.configuration["configuration"]["microscopes"][
            self.current_microscope
        ]["stage"]["position_polling"] = enabled
        if (
            self.current_microscope
            == self.parent_controller.configuration_controller.microscope_name
        ):
            # Discard any readback that began before this preference changed.
            self.parent_controller._stage_position_valid_after = time.monotonic()
            self.parent_controller.stage_controller.refresh_position_telemetry_settings()
            self.parent_controller.stage_controller.refresh_position_telemetry_status()

    def flip_axis(self, axis: str) -> None:
        """Flip the stage axis in the configuration.

        Parameters
        ----------
        axis : str
            The axis to flip, e.g., 'x', 'y', or 'z'.
        """
        # Update the loaded configuration.
        self.parent_controller.configuration["configuration"]["microscopes"][
            self.current_microscope
        ]["stage"][f"flip_{axis}"] = self.view.flip_flags[axis].get()

        # Update our local stage dictionary with the new flip flag.
        self.stage_dict[f"flip_{axis}"] = self.view.flip_flags[axis].get()
        logger.debug(
            f"Updating {axis} flip flag to {self.stage_dict[f'flip_{axis}']}..."
        )

    def update_axis(self, axis: str) -> None:
        """Copy a measured coordinate into the requested Stage Limits field.

        Parameters
        ----------
        axis : str
            The field to update, e.g., 'x_min', 'y_max', or 'f_home'.
        """
        name, _ = axis.rsplit("_", 1)
        self.positions = None
        self.parent_controller.execute(
            "query_select_microscope", self.current_microscope
        )
        if self.positions is None:
            logger.error("Updated positions not received from the controller.")
            return
        try:
            position = float(self.positions[f"{name}_pos"])
            if not math.isfinite(position):
                raise ValueError
        except (TypeError, ValueError, KeyError):
            messagebox.showerror(
                "Invalid stage position", f"Check the {name} readback."
            )
            return
        # This range only controls editing. Changing it must never widen
        # the stage's actual travel limits before validation and Save.
        for suffix in ("min", "max", "home"):
            field = self.view.spinboxes.get(f"{name}_{suffix}")
            if field is not None:
                field.configure(
                    from_=min(float(field.cget("from")), position),
                    to=max(float(field.cget("to")), position),
                )
        box = self.view.spinboxes[axis]
        box.set(position)
        box.refresh_validation()

    def _remember_limits(self) -> None:
        """Keep the last loaded or saved values separate from pending edits."""
        self._saved_limits = {
            key: box.get()
            for key, box in self.view.spinboxes.items()
            if key.endswith(("_min", "_max", "_home"))
        }

    def revert_limits(self) -> None:
        """Restore pending fields without saving or requesting motion."""
        for key, value in self._saved_limits.items():
            box = self.view.spinboxes[key]
            box.set(value)
            box.refresh_validation()

    def close_popup(self) -> None:
        """Close the popup window."""
        if getattr(self, "motion_controller", None) and self.motion_controller.busy:
            messagebox.showinfo(
                "Stage velocity", "Wait for the stage settings request to finish."
            )
            return
        if getattr(self, "servo_controller", None) and (
            self.servo_controller.busy or self.servo_controller.homing
        ):
            messagebox.showinfo(
                "Stage servo settings",
                "Wait for the current request or stop/recover hardware homing before closing.",
            )
            return
        if not self.save_stage_parameters():
            return
        self.view.popup.destroy()

        if hasattr(self.parent_controller, "stage_limits_popup_controller"):
            del self.parent_controller.stage_limits_popup_controller

        logger.debug("Stage limits popup closed and sub-controller deleted.")

    def update_microscope(
        self, *args, in_initialization: Optional[bool] = False
    ) -> None:
        """Update the microscope configuration when the microscope is changed.

        Parameters
        ----------
        in_initialization : bool, optional
            If True, this method is called during initialization and does not
            save the previous stage parameters.
        """
        # Save the configuration for the previous microscope before switching.
        if not in_initialization and not self.save_stage_parameters():
            self.view.microscope.set(self.current_microscope)
            return

        # Get the current microscope from the dropdown.
        self.current_microscope = self.view.microscope.get()
        self.view.clear_view()

        # Update the local configuration controller with the new microscope.
        self.local_config_controller.change_microscope(
            microscope_name=self.current_microscope
        )

        # update stage config dictionary
        self.stage_dict = self.local_config_controller.microscope_config["stage"]

        # Set the number of stage axes for the most recently selected microscope.
        num_stages = self.local_config_controller.stage_axes

        # Get the minimum and maximum limits for each stage axis.
        min_limits = self.local_config_controller.get_stage_position_limits(
            suffix="_min"
        )

        max_limits = self.local_config_controller.get_stage_position_limits(
            suffix="_max"
        )

        # Get the current flip flags for each stage axis.
        current_flip_flags = self.local_config_controller.stage_flip_flags

        # Get the current offsets for each stage axis.
        offsets = self.local_config_controller.stage_offsets

        # Get the current home position for each stage axis.
        home_positions = self.local_config_controller.stage_home_position

        # Initialize the view with the number of stage_list and their limits
        self.view.populate_view(
            num_stages,
            min_limits,
            max_limits,
            current_flip_flags,
            offsets,
            home_positions,
            editor_bounds=stage_editor_bounds(
                self.parent_controller.configuration.get("gui", {})
            ),
        )

        # Reconfigure traces for the new widgets
        self._configure_widget_traces()
        if getattr(self, "servo_controller", None):
            self.servo_controller.populate()
        if getattr(self, "motion_controller", None):
            self.motion_controller.populate()

    def update_spinboxes(self, axis: str) -> None:
        """Update the spinboxes for the stage limits.

        Parameters
        ----------
        axis : str
            The axis to update, e.g., 'x', 'y', or 'z'.
        """
        # Commit pending travel limits and home together on Save. The
        # controller then refreshes autofocus and slab bounds in one step.
        if axis.endswith(("_min", "_max", "_home")):
            return
        widget = self.view.spinboxes[axis]
        if not widget.trigger_focusout_validation():
            return
        try:
            value = float(widget.get())
        except ValueError:
            return
        if not math.isfinite(value):
            return
        self.stage_dict[axis] = value
        self.parent_controller.configuration["configuration"]["microscopes"][
            self.current_microscope
        ]["stage"][axis] = value

    def _configure_widget_traces(self) -> None:
        """Configure traces and commands for widgets after they're created."""
        # Configure the spinboxes for each stage limit.
        for key, value in self.view.buttons.items():
            value.configure(command=lambda k=key: self.update_axis(k))

        # Configure the reverse flags for each stage axis.
        for key, value in self.view.flip_flags.items():
            value.trace_add("write", lambda *args, k=key: self.flip_axis(k))

        # Configure trace for minimum limit, maximum limit, and offset spinboxes.
        for key, value in self.view.spinboxes.items():
            value.bind("<FocusOut>", lambda event, k=key: self.update_spinboxes(k))

        self._remember_limits()
        self.view.reset_limits_button.configure(command=self.revert_limits)

        # Save button trace.
        self.view.save_button.configure(command=self.save_stage_parameters)

        # See if the stage limits are currently enabled or disabled.
        self.stage_limits_enabled = self.parent_controller.stage_controller.stage_limits
        self.view.enable_stage_limits_var.set(self.stage_limits_enabled)

        # Checkbox trace for enabling/disabling stage limits.
        self.view.enable_stage_limits_var.trace_add("write", self.toggle_limits)
        self.configure_stage_polling()
