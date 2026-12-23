"""Main-thread controls for explicitly commissioned stage servo profiles."""

from __future__ import annotations

from tkinter import filedialog, messagebox, simpledialog
from typing import Any
from uuid import uuid4


def format_servo_details(
    record: dict[str, Any], approved: dict[str, Any] | None
) -> str:
    """Format read-only identities and exact parameter values for inspection.

    Parameters
    ----------
    record : dict
        Selected axis's confirmed readback and status.
    approved : dict or None
        Approved axis record, when a profile is selected.

    Returns
    -------
    str
        Human-readable identity and parameter comparison.
    """
    if not record.get("supported"):
        return record.get("reason", "Servo presets unavailable")
    identity = record["identity"]
    differences = (
        ", ".join(record.get("differences", [])) or "none against an approved profile"
        if approved
        else "no approved profile selected"
    )
    lines = [
        f"Controller {identity['controller_serial']} / output {identity['output']} / motor {identity['peripheral_serial']}",
        "Firmware: " + ".".join(map(str, identity["firmware"])),
        "Differences: " + differences,
        "Acceleration (controller units): "
        + ", ".join(f"{key}={value}" for key, value in record["acceleration"].items()),
        "",
        f"{'Parameter':20} {'LIVE':18} {'Startup':18} {'Preset ' + str(record['selected_preset']):18} Approved",
    ]
    sources = [
        record["live"],
        record["startup_tuning"] or {},
        record["selected_tuning"],
        approved["live"] if approved else {},
    ]
    names = sorted(
        {name for source in sources for name in source.get("parameters", {})}
    )
    for name in names:
        values = [
            str(source.get("parameters", {}).get(name, "—")) for source in sources
        ]
        lines.append(f"{name:20} " + " ".join(f"{value:18}" for value in values))
    return "\n".join(lines)


class StageServoController:
    """Keep Tk state on its owner and route hardware work through the model.

    Parameters
    ----------
    owner : AdvancedStageParametersController
        Popup controller owning the currently selected microscope.
    """

    def __init__(self, owner: Any) -> None:
        #: AdvancedStageParametersController: Popup owning these controls.
        self.owner = owner
        #: bool: Whether a model-worker request is outstanding.
        self.busy = False
        #: dict or None: Current reviewed readback, invalidated on errors.
        self.snapshot: dict[str, Any] | None = None
        #: str or None: Selection token used to discard stale replies.
        self.request_id: str | None = None
        #: dict or None: Active hardware home, retained until verified cleanup.
        self.homing: dict[str, Any] | None = None
        #: str: Last completed homing outcome, retained through refresh.
        self.home_notice = ""
        #: str or None: Single Tk timer for the next nonblocking progress request.
        self.home_poll_after = None

    @property
    def view(self) -> Any:
        """Return the popup's current widgets after microscope changes."""
        return self.owner.view

    def populate(self) -> None:
        """Discover capabilities without opening another hardware connection."""
        self.snapshot = None
        for operation, button in self.view.servo_buttons.items():
            button.configure(command=lambda name=operation: self.action(name))
        self.view.servo_axis.bind(
            "<<ComboboxSelected>>", lambda event: self.request("read")
        )
        self.view.servo_preset.bind(
            "<<ComboboxSelected>>", lambda event: self.request("read")
        )
        self.request("discover")

    def _controls(self, busy: bool) -> None:
        self.busy = busy
        active = bool(self.homing and self.homing.get("active"))
        motion = getattr(self.owner, "motion_controller", None)
        locked = busy or active
        self.view.microscope.widget.configure(
            state="disabled" if locked or (motion and motion.busy) else "readonly"
        )
        self.view.servo_axis.configure(state="disabled" if locked else "readonly")
        self.view.servo_preset.configure(state="disabled" if locked else "readonly")
        axis = self.view.servo_axis.get()
        supported = bool(
            self.snapshot
            and self.snapshot.get("axes", {}).get(axis, {}).get("supported")
        )
        for operation, button in self.view.servo_buttons.items():
            enabled = not busy and (operation == "read" or (supported and not active))
            if operation in ("approve", "use_profile") and self.snapshot:
                enabled = enabled and all(
                    record.get("supported")
                    for record in self.snapshot.get("axes", {}).values()
                )
            if operation == "home":
                enabled = (
                    enabled
                    and bool(self.snapshot.get("hardware_home_supported"))
                    and axis != "theta"
                    and all(
                        record.get("status") == "Verified"
                        for record in self.snapshot["axes"].values()
                    )
                )
            elif operation in ("home_stop", "home_recover"):
                recovery = bool(
                    self.homing and self.homing.get("state") == "recovery_required"
                )
                enabled = (
                    not busy
                    and active
                    and (recovery if operation == "home_recover" else not recovery)
                )
            button.configure(state="normal" if enabled else "disabled")

    def request(self, operation: str, **fields: Any) -> None:
        """Capture widget values before dispatching an asynchronous model call."""
        if self.busy:
            return
        if self.home_poll_after is not None:
            self.view.popup.after_cancel(self.home_poll_after)
            self.home_poll_after = None
        self.request_id = uuid4().hex
        request = {
            "microscope": self.owner.current_microscope,
            "axis": self.view.servo_axis.get(),
            "preset": int(self.view.servo_preset.get()),
            "request_id": self.request_id,
            "operation": operation,
            "revision": self.snapshot.get("revision") if self.snapshot else None,
            "home_id": self.homing.get("id") if self.homing else None,
            **fields,
        }
        self._controls(True)
        self.view.servo_status.set(
            "Reading stage settings…"
            if operation in ("read", "discover")
            else "Verifying request…"
        )
        try:
            self.owner.parent_controller.execute(
                "stage_servo_settings", request, self.receive
            )
        except Exception as error:
            self.receive({**request, "error": str(error)})

    def receive(self, result: dict[str, Any]) -> None:
        """Apply only a current selection's reply on the Tk main thread."""
        if (
            result.get("request_id") != self.request_id
            or result.get("microscope") != self.owner.current_microscope
        ):
            return
        self.snapshot = None if result.get("error") else result
        self._controls(False)
        if result.get("error"):
            self.view.servo_status.set(result["error"])
            return
        if "homing" in result:
            self.homing = result["homing"]
            self.snapshot = None
            self._controls(False)
            state = self.homing["state"]
            self.view.servo_status.set(
                f"Hardware home {self.homing['axis'].upper()}: {state} | "
                f"{self.homing.get('elapsed_s', 0):.1f} s | "
                f"Position: {self.homing.get('position_um')} µm"
                + (f" | {self.homing['error']}" if self.homing.get("error") else "")
            )
            if self.homing["active"]:
                if state != "recovery_required":
                    self.home_poll_after = self.view.popup.after(
                        500, lambda: self.request("home_status")
                    )
            else:
                self.home_notice = f"Last hardware home: {state}"
                if self.homing.get("error"):
                    self.home_notice += f" ({self.homing['error']})"
                if self.homing.get("position_error"):
                    self.home_notice += (
                        f" | Position refresh failed: {self.homing['position_error']}"
                    )
                self.homing = None
                self.request("read")
            return
        available = result.get("available_axes", [])
        if not available:
            return
        frame = self.view.servo_frame
        frame.master.add(frame, text="Servo Profiles")
        self.view.servo_axis.configure(values=available)
        if self.view.servo_axis.get() not in available:
            self.view.servo_axis.set(available[0])
        if "axes" not in result:
            self.request("read")
            return
        axis = self.view.servo_axis.get()
        record = result["axes"][axis]
        self.view.servo_status.set(
            f"{axis.upper()}: {record['status']} | Startup preset: {record.get('startup', 'unavailable')}"
            + (
                f" | {result['load_description']}"
                if result.get("load_description")
                else ""
            )
            + (f" | {result['profile_error']}" if result.get("profile_error") else "")
            + (
                f" | {result['operation_error']}"
                if result.get("operation_error")
                else ""
            )
            + (f" | {self.home_notice}" if self.home_notice else "")
        )
        self.view.servo_details.configure(state="normal")
        self.view.servo_details.delete("1.0", "end")
        self.view.servo_details.insert(
            "1.0",
            format_servo_details(record, result.get("approved_axes", {}).get(axis)),
        )
        self.view.servo_details.configure(state="disabled")
        binding = result.get("profile_binding", {})
        hardware = self.owner.stage_dict["hardware"]
        entry = (
            hardware[result["hardware_index"]]
            if not hasattr(hardware, "get")
            else hardware
        )
        if any(
            entry.get(key, "") != value for key, value in binding.items()
        ) or result.get("binding_changed"):
            for key, value in binding.items():
                entry[key] = value
            # This saves only configuration references, never a hardware preset.
            try:
                self.owner.save_stage_parameters()
            except Exception as error:
                messagebox.showerror(
                    "Servo profile configuration",
                    f"Profile active in this session, but configuration could not be saved: {error}",
                )
        self._controls(False)

    def action(self, operation: str) -> None:
        """Collect an explicit approval and a new backup path for preset writes."""
        if self.busy:
            return
        if operation == "read":
            self.request("read")
            return
        if operation in ("home_stop", "home_recover"):
            self.request(operation)
            return
        if not self.snapshot:
            return
        fields = {}
        if operation == "use_profile":
            path = filedialog.askopenfilename(
                title="Select an approved servo profile",
                filetypes=[("JSON profile", "*.json")],
            )
            if not path:
                return
            if not messagebox.askyesno(
                "Use approved servo profile",
                "Use this file to guard motion? Mismatched tuning will block new moves. This does not apply tuning to hardware.",
            ):
                return
            fields["path"] = path
        else:
            if operation == "home":
                axis = self.view.servo_axis.get().upper()
                if not messagebox.askyesno(
                    "Hardware reference selected axis",
                    f"Home {axis} using the controller's reference procedure? Confirm the travel envelope is clear. "
                    "The approved tuning will be verified first. Speed is temporarily capped at 1 mm/s, then restored. "
                    "Acceleration and tuning are unchanged. This is different from moving to the software Home position.",
                ):
                    return
            elif operation == "approve":
                description = simpledialog.askstring(
                    "Commission servo profile",
                    "Describe the validated load and mounting (for example, bottom Y carrying X):",
                )
                if not description or not description.strip():
                    return
                if not messagebox.askyesno(
                    "Approve current servo profile",
                    "Confirm that LIVE tuning has been validated for this load on every mapped axis. LIVE must match each startup preset. This records an approval; it does not tune the stages.",
                ):
                    return
                fields["load_description"] = description
            elif operation in ("save_preset", "restore"):
                axis = self.view.servo_axis.get().upper()
                message = (
                    f"Save {axis} LIVE tuning to preset {self.view.servo_preset.get()} and use it at power-up? Confirm that LIVE is appropriate for the mounted load. A backup is required. Changing the approved startup preset blocks motion until you approve a new profile."
                    if operation == "save_preset"
                    else f"Apply {axis}'s approved stored preset to LIVE? Servo holding behavior changes immediately. A backup is required."
                )
                if not messagebox.askyesno("Write controller servo preset", message):
                    return
            path = filedialog.asksaveasfilename(
                title="Choose a NEW profile or backup file",
                defaultextension=".json",
                filetypes=[("JSON", "*.json")],
            )
            if not path:
                return
            fields[
                (
                    "backup_path"
                    if operation in ("save_preset", "restore", "home")
                    else "path"
                )
            ] = path
        self.request(operation, **fields)
