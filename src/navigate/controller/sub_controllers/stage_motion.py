"""Main-thread handling for the Stage Velocity tab."""

from __future__ import annotations

import math
from tkinter import messagebox
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from navigate.config.stage_settings import velocity_limits

if TYPE_CHECKING:
    from navigate.controller.sub_controllers.stages_advanced import (
        AdvancedStageParametersController,
    )


def _range_text(field: dict[str, Any]) -> str:
    """Format controller and configured bounds in the displayed units."""
    low, high = field.get("minimum"), field.get("maximum")
    if low is None and high is None:
        return ""
    if low is None:
        bounds = f"≤ {high:.12g}"
    elif high is None:
        bounds = f"≥ {low:.12g}"
    else:
        bounds = f"{low:.12g}–{high:.12g}"
    return f"{bounds} {field['unit']}"


class StageMotionController:
    """Keep saved speed ranges separate from live device settings."""

    def __init__(self, owner: AdvancedStageParametersController) -> None:
        self.owner = owner
        self.view = owner.view
        self.busy = False
        self.snapshot: dict[str, Any] = {}
        self.request_id: str | None = None
        self.view.notebook.bind("<<NotebookTabChanged>>", self._tab_changed)

    def populate(self) -> None:
        """Bind the selected microscope's new rows and retire old replies."""
        self.snapshot.clear()
        self.request_id = None
        self.view.motion_refresh.configure(command=self.request)
        self.view.save_velocity_limits.configure(command=self.save_limits)
        for axis, button in self.view.motion_buttons.items():
            button.configure(command=lambda axis=axis: self.apply(axis))
        self._tab_changed()

    def _tab_changed(self, event: Any = None) -> None:
        """Defer device queries until the velocity tab is needed."""
        if (
            self.view.notebook.select() == str(self.view.velocity_tab)
            and self.request_id is None
        ):
            self.request()

    def _controls(self, busy: bool) -> None:
        self.busy = busy
        servo = self.owner.servo_controller
        self.view.microscope.widget.configure(
            state="disabled" if busy or servo.busy or servo.homing else "readonly"
        )
        self.view.motion_refresh.configure(state="disabled" if busy else "normal")
        can_save = False
        for axis, entries in self.view.motion_entries.items():
            row = self.snapshot.get(axis, {})
            editable = not busy and "value" in row.get("velocity", {})
            can_save |= editable
            for entry in self.view.velocity_limits[axis].values():
                entry.configure(state="normal" if editable else "disabled")
            supported = False
            for key, entry in entries.items():
                field = row.get(key, {})
                enabled = not busy and "value" in field and "error" not in field
                entry.configure(state="normal" if enabled else "disabled")
                supported |= enabled
            self.view.motion_buttons[axis].configure(
                state="normal" if supported else "disabled"
            )
        self.view.save_velocity_limits.configure(
            state="normal" if can_save else "disabled"
        )

    def _range_changed(self, axis: str) -> bool:
        """Compare pending bounds with the saved range, excluding device limits."""
        return any(
            entry.get().strip()
            != str(self.owner.stage_dict.get(f"{axis}_velocity_{key}", ""))
            for key, entry in self.view.velocity_limits[axis].items()
        )

    def _show_limits(self, axis: str) -> None:
        """Show only configured bounds so blank entries retain device defaults."""
        for key, entry in self.view.velocity_limits[axis].items():
            entry.configure(state="normal")
            entry.delete(0, "end")
            if "value" in self.snapshot.get(axis, {}).get("velocity", {}):
                entry.insert(
                    0, str(self.owner.stage_dict.get(f"{axis}_velocity_{key}", ""))
                )

    def save_limits(self) -> None:
        """Validate all edited ranges together and leave pending live edits intact."""
        if self.busy:
            return
        changes, ranges = {}, {}
        for axis, entries in self.view.velocity_limits.items():
            speed = self.snapshot.get(axis, {}).get("velocity", {})
            if "value" not in speed or not self._range_changed(axis):
                continue
            bounds = {}
            for key, entry in entries.items():
                text = entry.get().strip()
                name = f"{axis}_velocity_{key}"
                try:
                    changes[name] = float(text) if text else None
                except ValueError:
                    self.view.motion_status.set(
                        f"Enter a number or leave the {axis.upper()} {key} field blank."
                    )
                    entry.focus_set()
                    return
                if text:
                    bounds[name] = changes[name]
            try:
                ranges[axis] = velocity_limits(axis, bounds, speed["device"])
            except ValueError as error:
                self.view.motion_status.set(str(error))
                return
        if not changes:
            self.view.motion_status.set("No changes to velocity limits.")
            return
        try:
            self.owner.save_velocity_limits(changes)
        except Exception as error:
            self.view.motion_status.set(f"Could not save velocity limits. {error}")
            return
        for axis, limits in ranges.items():
            speed = self.snapshot[axis]["velocity"]
            speed.pop("error", None)
            speed.update(limits)
            self._show_limits(axis)
            self._show_notes(axis)
        self._controls(False)
        self.view.motion_status.set(
            "Velocity limits saved. Live settings are unchanged."
        )

    def apply(self, axis: str) -> None:
        """Submit only changed values from one row after any device warning."""
        if self.busy:
            return
        row = self.snapshot.get(axis, {})
        if "value" in row.get("velocity", {}) and self._range_changed(axis):
            self.view.motion_status.set(
                f"Save the edited {axis.upper()} limits or refresh before applying."
            )
            return
        changes, warnings = {}, []
        for key, entry in self.view.motion_entries[axis].items():
            if "value" not in row.get(key, {}) or "error" in row[key]:
                continue
            try:
                value = float(entry.get())
                if value == row[key]["value"]:
                    continue
                if not math.isfinite(value) or value <= 0:
                    raise ValueError
            except ValueError:
                self.view.motion_status.set(
                    f"Enter a positive, finite {key} for {axis.upper()}."
                )
                entry.focus_set()
                return
            field = row[key]
            low, high = field.get("minimum"), field.get("maximum")
            if (low is not None and value < low) or (high is not None and value > high):
                self.view.motion_status.set(
                    f"{axis.upper()} {key} must be {_range_text(field)}."
                )
                entry.focus_set()
                return
            changes[key] = value
            if field["warning"]:
                warnings.append(
                    f"{key.capitalize()} {field['value']} → {value} {field['unit']}\n"
                    f"{field['warning']}"
                )
        if not changes:
            self.view.motion_status.set(f"No changes for {axis.upper()}.")
            return
        if warnings and not messagebox.askyesno(
            f"Apply settings to {axis.upper()}?",
            "\n\n".join(warnings),
            parent=self.view.popup,
        ):
            return
        self.request(axis=axis, changes=changes, expected=row, confirmed=bool(warnings))

    def request(self, **fields: Any) -> None:
        """Send detached inputs to the serialized model worker."""
        if self.busy:
            return
        self.request_id = uuid4().hex
        request = dict(
            microscope=self.owner.current_microscope,
            request_id=self.request_id,
            operation="apply" if fields else "read",
            **fields,
        )
        self._controls(True)
        self.view.motion_status.set(
            "Applying and checking settings…" if fields else "Reading settings…"
        )
        try:
            self.owner.parent_controller.execute(
                "stage_motion_settings", request, self.receive
            )
        except Exception as error:
            self.receive({**request, "error": str(error)})

    def receive(self, result: dict[str, Any]) -> None:
        """Show confirmed readbacks only for the current microscope and request."""
        if (
            result.get("request_id") != self.request_id
            or result.get("microscope") != self.owner.current_microscope
        ):
            return
        axis = result.get("axis")
        if axis is None:
            self.snapshot.clear()
        else:
            self.snapshot.pop(axis, None)
        self.snapshot.update(result.get("axes", {}))
        if result.get("error"):
            message = f"{result['error']} Refresh to check current settings."
        else:
            message = (
                f"{axis.upper()} settings verified."
                if axis
                else "Refresh reloads all values and discards pending edits."
            )
        for name, entries in self.view.motion_entries.items():
            if axis and name != axis:
                continue
            row = self.snapshot.get(name, {})
            self._show_limits(name)
            self._show_notes(name)
            for key, entry in entries.items():
                field = row.get(key, {})
                entry.configure(state="normal")
                entry.delete(0, "end")
                if "value" in field:
                    entry.insert(0, str(field["value"]))
                self.view.motion_units[name][key].configure(text=field.get("unit", ""))
        self.view.motion_status.set(message)
        self._controls(False)
        servo = self.owner.servo_controller
        if axis and servo.snapshot and axis in servo.snapshot.get("available_axes", []):
            servo.request("read")

    def _show_notes(self, axis: str) -> None:
        """Report effective bounds, including a live speed outside the saved range."""
        row = self.snapshot.get(axis, {})
        notes = [row["error"]] if "error" in row else []
        for key in self.view.motion_entries[axis]:
            field = row.get(key, {})
            if field.get("error"):
                notes.append(
                    "Check velocity limits."
                    if "device" in field
                    else f"{key.capitalize()} unavailable"
                )
            elif key == "velocity" and _range_text(field):
                low, high = field.get("minimum"), field.get("maximum")
                if (low is not None and field["value"] < low) or (
                    high is not None and field["value"] > high
                ):
                    notes.append("Live speed outside limits.")
                notes.append(f"Velocity {_range_text(field)}.")
            if field.get("note"):
                notes.append(field["note"])
        self.view.motion_notes[axis].configure(
            text=" ".join(dict.fromkeys(notes)) if row else "Unavailable"
        )
