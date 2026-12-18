# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Tk-owned optical calibration workflow; devices and files run on workers."""

from __future__ import annotations

import json
import math
from typing import Any
from uuid import uuid4

from navigate.config.config import update_config_dict
from navigate.model.analysis.pixel_size import scan_positions
from navigate.tools.common_functions import copy_proxy_object
from navigate.tools.pixel_size_calibration import save_pixel_size_calibration


class PixelSizeCalibrationController:
    """Manage provisional measurements and explicit acceptance.

    Parameters
    ----------
    view : PixelSizeCalibrationPopup
        Tk controls and plots.
    parent_controller : Controller
        Application controller owning the model resource and event pump.
    """

    def __init__(self, view: Any, parent_controller: Any) -> None:
        self.view = view
        self.parent = parent_controller
        self.busy = False
        self.saving = False
        self.cancelled = False
        self._stop_pending = False
        self._capture_done = False
        self._reading_position = False
        self._close_pending = False
        self._exit_pending = False
        self._menu_states = []
        self.request_id = None
        self.measurement = None
        self.display_state = None
        self.expected_frames = 0
        self.target = None
        self._restoring_settings = False
        self.parent.register_event_listener("pixel_size_calibration", self.handle_event)
        self.view.popup.protocol("WM_DELETE_WINDOW", self.close)
        self.view.inputs["axis"].bind("<<ComboboxSelected>>", self.axis_changed)
        for name, callback in (
            ("current", self.use_current_position),
            ("run", lambda: self.parent.execute("pixel_size_calibration")),
            ("cancel", self.cancel),
            ("accept", self.accept),
            ("reject", self.reject),
            ("close", self.close),
        ):
            self.view.buttons[name].configure(command=callback)
        self.showup()
        for variable in self.view.variables.values():
            variable.trace_add("write", self._remember_settings)

    def _remember_settings(self, *args: Any) -> None:
        """Keep Tk preferences in GUI configuration, saved by normal application exit."""
        if self._restoring_settings or self.target is None:
            return
        gui = self.parent.configuration.get("gui")
        if gui is None:
            update_config_dict(
                self.parent.manager, self.parent.configuration, "gui", {}
            )
            gui = self.parent.configuration["gui"]
        preferences = copy_proxy_object(gui.get("pixel_size_calibration", {}))
        if not isinstance(preferences, dict):
            preferences = {}
        microscope, zoom = self.target
        if not isinstance(preferences.get(microscope), dict):
            preferences[microscope] = {}
        preferences[microscope][zoom] = {
            key: variable.get() for key, variable in self.view.variables.items()
        }
        update_config_dict(
            self.parent.manager, gui, "pixel_size_calibration", preferences
        )

    def _saved_settings(self, target: tuple[str, str]) -> dict:
        """Read preferences for a microscope/zoom, tolerating missing YAML sections."""
        saved = copy_proxy_object(self.parent.configuration.get("gui", {}))
        for key in ("pixel_size_calibration", *target):
            saved = saved.get(key, {}) if isinstance(saved, dict) else {}
        return saved if isinstance(saved, dict) else {}

    @staticmethod
    def _valid_saved_number(key: str, value: Any) -> bool:
        """Validate persisted numeric inputs before restoring editable fields."""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        if isinstance(value, bool) or not math.isfinite(number):
            return False
        return {
            "start": True,
            "step": number > 0,
            "distance": number != 0,
            "settle": 0 <= number <= 10,
            "average": 1 <= number <= 10 and number.is_integer(),
            "backlash": number >= 0,
        }[key]

    def _context(self) -> tuple[str, str]:
        """Return the current microscope and zoom identity."""
        state = self.parent.configuration["experiment"]["MicroscopeState"]
        return state["microscope_name"], state["zoom"]

    def showup(self) -> None:
        """Raise the popup and refresh defaults when its target changes."""
        if not self.busy:
            target = self._context()
            changed_target = self.target != target
            self._restoring_settings = True
            saved = self._saved_settings(target) if changed_target else {}
            if changed_target:
                self.target = target
                self.measurement = None
                self.view.plot(None)
                name, zoom = target
                pixel = float(
                    self.parent.configuration["configuration"]["microscopes"][name][
                        "zoom"
                    ]["pixel_size"][zoom]
                )
                camera = self.parent.configuration["experiment"]["CameraParameters"][
                    name
                ]
                field = min(camera["x_pixels"], camera["y_pixels"]) * pixel
                axes = [
                    axis
                    for axis in self.parent.configuration_controller.stage_axes
                    if axis in ("x", "y", "z")
                ]
                self.view.inputs["axis"].configure(values=axes)
                for key, value in {
                    "axis": axes[0] if axes else "",
                    "start": "",
                    "step": f"{field * 0.02:.4g}",
                    "distance": f"{field * 0.2:.4g}",
                    "settle": "0.2",
                    "average": "3",
                    "backlash": "0",
                    "reverse": True,
                    "return_to_start": True,
                }.items():
                    candidate = saved.get(key)
                    if key == "axis":
                        if candidate in axes:
                            value = candidate
                    elif key in ("reverse", "return_to_start"):
                        if isinstance(candidate, bool):
                            value = candidate
                    elif self._valid_saved_number(key, candidate):
                        # A coordinate belongs to the saved axis, not its fallback.
                        if key != "start" or saved.get("axis") in axes:
                            value = str(candidate)
                    self.view.variables[key].set(value)
            channels = self.parent.configuration["experiment"]["MicroscopeState"][
                "channels"
            ]
            selected = [key for key, value in channels.items() if value["is_selected"]]
            self.channel_labels = {
                key.replace("channel_", "CH", 1): key for key in selected
            }
            labels = list(self.channel_labels)
            self.view.inputs["channel"].configure(values=labels)
            if changed_target and saved.get("channel") in labels:
                self.view.variables["channel"].set(saved["channel"])
            if self.view.variables["channel"].get() not in labels:
                self.view.variables["channel"].set(labels[0] if labels else "")
            self._restoring_settings = False
            if changed_target and not self.view.variables["start"].get():
                self.use_current_position()
            self._refresh_context()
            self._refresh_buttons()
        # PopUp.showup() forces global topmost status; this is a modeless window.
        self.view.popup.attributes("-topmost", False)
        self.view.popup.deiconify()
        self.view.popup.lift()

    def _refresh_context(self) -> None:
        """Display the exact setting that acceptance will replace."""
        name, zoom = self.target
        pixel = self.parent.configuration["configuration"]["microscopes"][name]["zoom"][
            "pixel_size"
        ][zoom]
        self.view.context.set(
            f"{name} · zoom {zoom} · Current: {float(pixel):.6g} µm / unbinned pixel\nSave to: {self.parent.configuration_path}"
        )

    def _refresh_buttons(self) -> None:
        """Enable acceptance only after both a valid fit and completed cleanup."""
        acceptable = bool(
            self.measurement
            and self.measurement["result"]["acceptable"]
            and not self.cancelled
        )
        self.view.set_busy(self.busy, acceptable)
        if self.saving:
            self.view.buttons["cancel"].configure(state="disabled")

    def use_current_position(self) -> None:
        """Read fresh hardware coordinates on the model resource."""
        if (
            self.busy
            or self._reading_position
            or self.parent.acquire_bar_controller.is_acquiring
        ):
            return
        axis, target = self.view.variables["axis"].get(), self._context()
        self._reading_position = True

        def finish(position: dict | None, error: str) -> None:
            self._reading_position = False
            if error:
                self.view.status.set(error)
            elif (
                not self.busy
                and self._context() == target
                and self.view.variables["axis"].get() == axis
            ):
                self.view.variables["start"].set(position[f"{axis}_pos"])

        def worker() -> None:
            position, error = None, ""
            try:
                position = self.parent.model.get_stage_position(require_fresh=True)
                if f"{axis}_pos" not in position:
                    raise ValueError(
                        "No stage coordinate is available for the selected axis."
                    )
            except Exception as exception:
                error = str(exception)
            self.parent._run_on_main_thread(finish, position, error)

        try:
            self.parent.threads_pool.createThread("model", worker)
        except Exception as error:
            finish(None, str(error))

    def axis_changed(self, event: Any = None) -> None:
        """Invalidate the previous axis coordinate and request a fresh readback.

        Parameters
        ----------
        event : tkinter.Event, optional
            Axis selection notification from the popup.
        """
        if self.busy:
            return
        self.view.variables["start"].set("")
        self.use_current_position()

    def start(self) -> None:
        """Freeze validated UI inputs before starting the existing capture worker."""
        if self.busy:
            return
        try:
            if self.parent.acquire_bar_controller.is_acquiring:
                raise ValueError("Stop acquisition before calibrating.")
            if self._reading_position or any(
                getattr(self.parent, key, 0)
                for key in (
                    "_camera_settings_pending",
                    "_laser_settings_pending",
                    "_stage_position_moves_pending",
                    "_stage_servo_pending",
                    "_stage_home_active",
                )
            ):
                raise ValueError("Wait for pending stage or device settings to finish.")
            if self._context() != self.target:
                self.showup()
                raise ValueError(
                    "Microscope or zoom changed; review the refreshed settings."
                )
            warning = self.parent.update_experiment_setting()
            if warning:
                raise ValueError(warning)
            if self._context() != self.target:
                raise ValueError(
                    "Wait for the microscope or zoom change, then reopen calibration."
                )
            settings = {
                name: variable.get() for name, variable in self.view.variables.items()
            }
            settings["channel"] = self.channel_labels.get(
                settings["channel"], settings["channel"]
            )
            channels = self.parent.configuration["experiment"]["MicroscopeState"][
                "channels"
            ]
            if not channels.get(settings["channel"], {}).get("is_selected", False):
                raise ValueError(
                    "Activate the calibration channel in Channel Settings first."
                )
            if settings[
                "axis"
            ] not in self.parent.configuration_controller.stage_axes or settings[
                "axis"
            ] not in (
                "x",
                "y",
                "z",
            ):
                raise ValueError("Choose an available in-plane X, Y or Z stage axis.")
            for name in ("start", "step", "distance", "settle", "backlash", "average"):
                settings[name] = float(settings[name])
            positions = scan_positions(
                settings["start"], settings["step"], settings["distance"]
            )
            if not 0 <= settings["settle"] <= 10:
                raise ValueError("Settling time must be between 0 and 10 seconds.")
            if not math.isfinite(settings["backlash"]) or settings["backlash"] < 0:
                raise ValueError("Backlash approach must be finite and nonnegative.")
            if (
                not 1 <= settings["average"] <= 10
                or not settings["average"].is_integer()
            ):
                raise ValueError("Average between one and ten frames per position.")
            self._check_configured_limits(settings, positions)
            settings.update(
                microscope=self.target[0], zoom=self.target[1], request_id=uuid4().hex
            )
            settings = json.loads(json.dumps(settings, allow_nan=False))
        except (ValueError, TypeError) as error:
            self.view.status.set(str(error))
            return
        self.request_id = settings["request_id"]
        self.expected_frames = (
            len(positions)
            * (2 if settings["reverse"] else 1)
            * int(settings["average"])
        )
        self.display_state = copy_proxy_object(
            self.parent.configuration["experiment"]["MicroscopeState"]
        )
        self.display_state.update(
            image_mode="live", number_z_steps=1, is_multiposition=False
        )
        for key, channel in self.display_state["channels"].items():
            channel["is_selected"] = key == settings["channel"]
        self.measurement = None
        self.cancelled = False
        self._capture_done = False
        self._stop_pending = False
        self.busy = True
        self.view.plot(None)
        self.view.status.set("Starting calibration…")
        self.parent.stop_acquisition_flag = False
        self.parent.pixel_size_calibration_cancelled = False
        self._hold_controls(True)
        self._refresh_buttons()
        try:
            self.parent.threads_pool.createThread(
                "camera",
                self.parent.capture_image,
                args=("pixel_size_calibration", "pixel_size_calibration", settings),
            )
        except Exception as error:
            self.capture_finished(str(error))

    def _check_configured_limits(self, settings: dict, positions: list[float]) -> None:
        """Apply the same configured stage limits consulted by the autofocus popup."""
        stage = self.parent.configuration["experiment"].get("StageParameters", {})
        if not stage.get("limits", True):
            return
        get_limits = self.parent.configuration_controller.get_stage_position_limits
        axis = settings["axis"]
        lower, upper = get_limits("_min")[axis], get_limits("_max")[axis]
        approach = math.copysign(settings["backlash"], settings["distance"])
        targets = positions + [positions[0] - approach]
        if settings["reverse"]:
            targets.append(positions[-1] + approach)
        if min(targets) < lower or max(targets) > upper:
            raise ValueError(
                f"Scan or backlash approach exceeds {axis.upper()} limits ({lower:g}, {upper:g} µm)."
            )

    def _hold_controls(self, active: bool) -> None:
        """Reserve acquisition controls and prevent competing configuration edits."""
        self.parent.set_mode_of_sub("customized" if active else "stop")
        self.parent._set_autofocus_acquisition_state(
            "calibrating" if active else "idle"
        )
        bar = self.parent.acquire_bar_controller
        if active:
            bar.is_acquiring = True
            bar.view.acquire_btn.configure(text="Stop", state="normal")
            bar.view.pull_down.state(["disabled"])
        menubar = self.parent.view.menubar
        if active:
            self._menu_states = []
            for index in range(menubar.index("end") + 1):
                if menubar.type(index) == "cascade":
                    self._menu_states.append((index, menubar.entrycget(index, "state")))
                    menubar.entryconfigure(index, state="disabled")
        else:
            for index, state in self._menu_states:
                menubar.entryconfigure(index, state=state)
            self._menu_states = []

    def block_command(self, command: str) -> bool:
        """Block competing commands while calibration owns acquisition or saving."""
        if not self.busy:
            return False
        if command in ("stop_acquire", "stop_stage", "exit"):
            self._exit_pending |= command == "exit"
            if not self.saving:
                self.cancel()
        else:
            self.view.status.set(
                "Finish or cancel calibration before changing acquisition settings."
            )
        return True

    def cancel(self) -> None:
        """Request stop on a worker; retain ownership until model cleanup completes."""
        if not self.busy or self.saving or self._stop_pending:
            return
        self.cancelled = True
        self.parent.pixel_size_calibration_cancelled = True
        self._stop_pending = True
        self.measurement = None
        self.view.status.set("Stopping calibration…")

        def finished(error: str) -> None:
            self._stop_pending = False
            if error:
                self.view.status.set(f"Stop failed: {error}. Retry Cancel scan.")
                return
            if self._capture_done:
                self.capture_finished()

        def worker() -> None:
            error = ""
            try:
                self.parent.model.run_command("pixel_size_calibration_cancel")
            except Exception as exception:
                error = str(exception)
            self.parent._run_on_main_thread(finished, error)

        try:
            self.parent.threads_pool.createThread("model", worker)
        except Exception as error:
            finished(str(error))

    def handle_event(self, payload: dict) -> None:
        """Consume detached model measurements through the Tk event pump."""
        if payload.get("request_id") != self.request_id or self.cancelled:
            return
        if payload["status"] == "progress":
            sample = payload["sample"]
            detail = "" if sample["valid"] else f" — {sample['reason']}"
            self.view.status.set(
                f"Measured {payload['completed']} / {payload['total']} positions{detail}"
            )
        elif payload["status"] == "complete":
            self.measurement = payload
            result = payload["result"]
            self.view.plot(result)
            if result["acceptable"]:
                details = "; ".join(
                    f"{f['pass']}: {f['pixel_size_um']:.6g} µm/px, R²={f['r_squared']:.5f}, RMS={f['rms_pixels']:.3g} px"
                    for f in result["fits"]
                )
                self.view.status.set(
                    f"Measured {result['pixel_size_um']:.6g} µm / unbinned pixel.\n{details}\nReview the fit, then Accept and save or Reject."
                )
            else:
                self.view.status.set(
                    "Cannot accept this measurement: " + " ".join(result["problems"])
                )
            if result.get("warnings"):
                self.view.status.set(
                    self.view.status.get()
                    + "\nWarnings: "
                    + " ".join(result["warnings"])
                )
            self._refresh_buttons()
        elif payload["status"] == "failed":
            self.measurement = None
            self.view.status.set(payload["error"])

    def capture_finished(self, error: str = "") -> None:
        """Release UI ownership only after the capture path completes cleanup."""
        self._capture_done = True
        if not self.busy or self.saving or self._stop_pending:
            return
        self.busy = False
        self._hold_controls(False)
        if error or self.cancelled:
            self.measurement = None
            self.view.status.set(
                error or "Calibration cancelled. The saved pixel size is unchanged."
            )
        self._refresh_buttons()
        if self._exit_pending:
            self._exit_pending = False
            self.parent.execute("exit")
        elif self._close_pending:
            self.close()

    def accept(self) -> None:
        """Save on a worker, then make the accepted pixel size current on Tk."""
        if (
            self.busy
            or not self.measurement
            or not self.measurement["result"]["acceptable"]
        ):
            return
        if (
            self.parent.acquire_bar_controller.is_acquiring
            or self._context() != self.target
        ):
            self.view.status.set(
                "Stop acquisition and return to the measured microscope/zoom before accepting."
            )
            return
        measurement = json.loads(json.dumps(self.measurement, allow_nan=False))
        path = self.parent.configuration_path
        self.busy = self.saving = True
        self._hold_controls(True)
        self._refresh_buttons()
        self.view.status.set("Saving accepted calibration…")

        def finish(provenance: dict | None, error: str) -> None:
            self.busy = self.saving = False
            self._hold_controls(False)
            if error:
                self.view.status.set(
                    f"Could not save calibration: {error}. Current pixel size is unchanged."
                )
            else:
                name, zoom = self.target
                microscope = self.parent.configuration["configuration"]["microscopes"][
                    name
                ]
                # Inherited microscopes can share the same zoom proxy. Detach
                # this microscope's calibration before applying its new value.
                config = copy_proxy_object(microscope["zoom"])
                value = measurement["result"]["pixel_size_um"]
                config["pixel_size"][zoom] = value
                history = dict(config.get("pixel_size_calibration", {}))
                history[zoom] = provenance
                config["pixel_size_calibration"] = history
                update_config_dict(self.parent.manager, microscope, "zoom", config)
                camera = self.parent.configuration["experiment"]["CameraParameters"][
                    name
                ]
                camera["fov_x"] = float(camera["x_pixels"]) * value
                camera["fov_y"] = float(camera["y_pixels"]) * value
                self.parent.camera_setting_controller.calculate_physical_dimensions()
                self._refresh_context()
                self.measurement = None
                self.view.status.set(
                    f"Saved and applied {value:.6g} µm / unbinned pixel for {name}, zoom {zoom}."
                )
            self._refresh_buttons()
            if self._exit_pending:
                self._exit_pending = False
                self.parent.execute("exit")
            elif self._close_pending:
                self.close()

        def worker() -> None:
            provenance, error = None, ""
            try:
                provenance = save_pixel_size_calibration(path, measurement)
            except Exception as exception:
                error = str(exception)
            self.parent._run_on_main_thread(finish, provenance, error)

        try:
            self.parent.threads_pool.createThread("model", worker)
        except Exception as error:
            finish(None, str(error))

    def reject(self) -> None:
        """Discard the provisional result without changing configuration."""
        if not self.busy:
            self.measurement = None
            self.request_id = None
            self.view.status.set(
                "Measurement rejected. The saved pixel size is unchanged."
            )
            self._refresh_buttons()

    def close(self) -> None:
        """Cancel first if active, otherwise hide this reusable popup."""
        if self.busy:
            self._close_pending = True
            self.cancel()
        else:
            self._close_pending = False
            self.view.popup.withdraw()
