"""Read-only motion guards and explicit Zaber servo preset transactions.

No preset routine here writes acceleration or individual tuning parameters.
Explicit homing is delegated to a cancellable motion worker. Preset actions copy
parameter sets inside the controller, avoiding decimal conversion through a
file or GUI.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from navigate.model.devices.stage.zaber import ZaberStage


def fingerprint(value: Any) -> str:
    """Hash detached, finite JSON readbacks without rounding their values.

    Parameters
    ----------
    value : object
        JSON-serializable readback or revision inputs.

    Returns
    -------
    str
        SHA256 digest of the canonical JSON representation.
    """
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode("utf-8")
    ).hexdigest()


def tuning_readback(tuner: Any, preset: Any) -> dict[str, Any]:
    """Canonicalize SDK parameters without rounding or rewriting values.

    Parameters
    ----------
    tuner : ServoTuner
        Existing axis's SDK tuning reader.
    preset : ServoTuningParamset
        Parameter set to inspect.

    Returns
    -------
    dict
        Type, version and exact values indexed by parameter name.
    """
    value = tuner.get_tuning(preset).to_dict()
    parameters = {item["name"]: item["value"] for item in value["params"]}
    if len(parameters) != len(value["params"]) or not parameters:
        raise ValueError("Invalid or duplicate servo parameter readback")
    if not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        for v in parameters.values()
    ):
        raise ValueError("Nonfinite servo tuning readback")
    return {
        "type": value["type"],
        "version": value["version"],
        "parameters": parameters,
    }


def write_new_json(path: str, value: dict[str, Any]) -> Path:
    """Durably write a new backup/profile without overwriting existing files.

    Parameters
    ----------
    path : str
        New destination filename.
    value : dict
        Finite JSON data to preserve.

    Returns
    -------
    pathlib.Path
        Resolved path after flushing the file to disk.
    """
    target = Path(path).expanduser().resolve()
    with target.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return target


class ZaberServoProfiles:
    """Manage one wrapper's approved profile under its shared controller lock.

    Parameters
    ----------
    stage : ZaberStage
        Existing connection owner; no second serial connection is opened.
    hardware : mapping
        Hardware configuration containing optional servo_profile and its SHA256.
    """

    def __init__(self, stage: ZaberStage, hardware: Any) -> None:
        #: ZaberStage: Wrapper owning the existing shared connection.
        self.stage = stage
        #: mapping: Profile binding in the wrapper's hardware configuration.
        self.hardware = hardware
        #: str: Connection-instance token rejecting stale requests.
        self.token = uuid4().hex
        #: dict or None: Most recent successful full verification.
        self.last_verification: dict[str, Any] | None = None

    def _read(self, preset: int | None = None) -> dict[str, Any]:
        """Read identity, LIVE, startup contents and acceleration for every axis."""
        from zaber_motion import CommandFailedException, NotSupportedException
        from zaber_motion.ascii import ServoTuner, ServoTuningParamset as P

        self.stage._check_open()
        device = self.stage.controller.devices[self.stage.device_number]
        device.identify()
        version = device.firmware_version
        axes = {}
        for axis, handle in self.stage._axes.items():
            tuner = ServoTuner(handle)
            try:
                live = tuning_readback(tuner, P.LIVE)
            except NotSupportedException:
                axes[axis] = {"supported": False, "reason": "Servo presets unavailable"}
                continue
            except CommandFailedException as error:
                if error.details.response_data != "BADCOMMAND":
                    raise
                axes[axis] = {"supported": False, "reason": "Servo presets unavailable"}
                continue
            startup = int(tuner.get_startup_paramset().value)
            saved = tuning_readback(tuner, P(startup)) if 1 <= startup <= 9 else None
            acceleration = {
                name: float(handle.settings.get(name))
                for name in (
                    "accel",
                    "motion.accelonly",
                    "motion.decelonly",
                    "motion.accel.ramptime",
                )
            }
            if not all(math.isfinite(value) for value in acceleration.values()):
                raise RuntimeError("Nonfinite Zaber acceleration readback")
            axes[axis] = {
                "supported": True,
                "identity": {
                    "controller_serial": str(device.serial_number),
                    "peripheral_serial": str(handle.peripheral_serial_number),
                    "output": self.stage.axes_mapping[axis],
                    "firmware": [version.major, version.minor, version.build],
                },
                "live": live,
                "startup": startup,
                "startup_tuning": saved,
                "acceleration": acceleration,
            }
            if preset is not None:
                axes[axis]["selected_preset"] = preset
                axes[axis]["selected_tuning"] = (
                    saved if preset == startup else tuning_readback(tuner, P(preset))
                )
        # Also validates that the complete SDK tuning payload is finite JSON.
        fingerprint(axes)
        return axes

    def _profile(self) -> dict[str, Any] | None:
        """Load a pinned profile; a missing or edited file never disables guarding."""
        path = self.hardware.get("servo_profile", "")
        digest = self.hardware.get("servo_profile_sha256", "")
        if not path:
            if digest:
                raise ValueError("Servo profile checksum requires a profile file")
            return None
        raw = Path(path).expanduser().read_bytes()
        if not digest or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(
                "Servo profile checksum mismatch; explicitly select the approved file again"
            )
        profile = json.loads(raw)
        self._validate_profile(profile)
        return profile

    def _validate_profile(self, profile: dict[str, Any]) -> None:
        """Require a complete profile for this wrapper's mapped axes."""
        if (
            not isinstance(profile, dict)
            or type(profile.get("schema_version")) is not int
            or profile.get("schema_version") != 1
            or profile.get("kind") != "zaber-servo-profile"
            or not isinstance(profile.get("load_description"), str)
            or not profile["load_description"].strip()
            or set(profile.get("axes", {})) != set(self.stage.axes_mapping)
        ):
            raise ValueError(
                "Invalid servo profile schema, load description or axis mapping"
            )
        for axis, value in profile["axes"].items():
            if (
                set(value)
                != {
                    "supported",
                    "identity",
                    "live",
                    "startup",
                    "startup_tuning",
                    "acceleration",
                }
                or value["supported"] is not True
                or type(value["startup"]) is not int
                or not 1 <= value["startup"] <= 9
                or value["live"] != value["startup_tuning"]
            ):
                raise ValueError(f"Invalid or unsaved approved tuning for {axis}")
        fingerprint(profile)

    @staticmethod
    def _differences(observed: dict, expected: dict, prefix: str = "") -> list[str]:
        """List exact changed field paths, including individual tuning parameters."""
        differences = []
        for key in sorted(set(observed) | set(expected)):
            name = f"{prefix}.{key}" if prefix else key
            left, right = observed.get(key), expected.get(key)
            if isinstance(left, dict) and isinstance(right, dict):
                differences.extend(ZaberServoProfiles._differences(left, right, name))
            elif left != right:
                differences.append(name)
        return differences

    def verify(self) -> None:
        """Check commissioned settings before motion; never write or self-approve."""
        self.last_verification = None
        profile = self._profile()
        if profile is None:
            return
        observed = self._read()
        differences = self._differences(observed, profile["axes"])
        if differences:
            raise RuntimeError(
                "Zaber servo profile mismatch: " + ", ".join(differences)
            )
        self.last_verification = {
            "profile_sha256": self.hardware["servo_profile_sha256"],
            "load_description": profile["load_description"],
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "axes": deepcopy(observed),
        }

    @staticmethod
    def _status(
        value: dict[str, Any],
        differences: list[str],
        has_profile: bool,
        profile_error: str | None,
    ) -> str:
        """Describe one confirmed readback independently of transaction faults."""
        if not value["supported"]:
            return "Unsupported"
        if profile_error:
            return "Profile unavailable"
        if differences:
            return "Mismatch"
        if has_profile:
            return "Verified"
        if not 1 <= value["startup"] <= 9:
            return "Startup preset not numbered"
        if value["live"] != value["startup_tuning"]:
            return "Unsaved live changes"
        return "Not commissioned"

    def _snapshot(self, preset: int) -> dict[str, Any]:
        observed = self._read(preset)
        error = None
        try:
            profile = self._profile()
        except (ValueError, OSError, TypeError, KeyError) as failure:
            profile, error = None, str(failure)
        statuses = {}
        for axis, value in observed.items():
            expected = profile["axes"][axis] if profile else None
            current = {
                k: v
                for k, v in value.items()
                if k not in ("selected_preset", "selected_tuning")
            }
            differences = self._differences(current, expected) if expected else []
            state = self._status(value, differences, profile is not None, error)
            statuses[axis] = {"status": state, "differences": differences, **value}
            if self.stage.controller.servo_operation_error and value["supported"]:
                statuses[axis]["status"] = "Unconfirmed operation"
        binding = {
            key: self.hardware.get(key, "")
            for key in ("servo_profile", "servo_profile_sha256")
        }
        return {
            "axes": statuses,
            "hardware_home_supported": True,
            "revision": fingerprint(
                [
                    self.token,
                    self.stage.controller.servo_revision,
                    observed,
                    binding,
                    error,
                ]
            ),
            "profile_error": error,
            "profile_binding": binding,
            "load_description": profile["load_description"] if profile else "",
            "approved_axes": deepcopy(profile["axes"]) if profile else {},
            "operation_error": self.stage.controller.servo_operation_error,
        }

    def _idle(self) -> None:
        """Require every motor on the physical controller to be idle."""
        device = self.stage.controller.devices[self.stage.device_number]
        if any(device.get_axis(i).is_busy() for i in range(1, device.axis_count + 1)):
            raise RuntimeError(
                "Stop every axis on the controller before changing servo settings"
            )

    def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        """Execute a fresh, explicit operation while excluding all other owners."""
        from zaber_motion.ascii import ServoTuner, ServoTuningParamset as P

        operation = request.get("operation", "read")
        if operation in {"home", "home_status", "home_stop", "home_recover"}:
            return self._hardware_home(request)
        session = self.stage.controller.home_session
        if operation == "read" and session is not None and session.active:
            return {"homing": session.status()}
        if operation not in {
            "read",
            "export",
            "approve",
            "use_profile",
            "save_preset",
            "restore",
        }:
            raise ValueError("Unknown stage servo operation")
        preset = request.get("preset", 1)
        if type(preset) is not int or not 1 <= preset <= 9:
            raise ValueError("Select a numbered preset from 1 through 9")
        with self.stage.controller.lock:
            self.stage.controller.require_motion_owner(None)
            before = self._snapshot(preset)
            if operation == "read":
                return before
            if request.get("revision") != before["revision"]:
                raise RuntimeError(
                    "Servo settings changed; refresh and review before continuing"
                )
            self._idle()
            raw = {
                axis: {
                    k: v
                    for k, v in record.items()
                    if k
                    not in (
                        "status",
                        "differences",
                        "selected_preset",
                        "selected_tuning",
                    )
                }
                for axis, record in before["axes"].items()
            }
            stamp = datetime.now(timezone.utc).isoformat()
            if operation == "export":
                write_new_json(
                    request["path"],
                    {
                        "kind": "zaber-servo-backup",
                        "created_at": stamp,
                        "snapshot": before,
                    },
                )
                return before
            if operation in {"approve", "use_profile"}:
                if operation == "approve":
                    profile = {
                        "schema_version": 1,
                        "kind": "zaber-servo-profile",
                        "created_at": stamp,
                        "load_description": request.get("load_description", "").strip(),
                        "axes": raw,
                    }
                    self._validate_profile(profile)
                    path = write_new_json(request["path"], profile)
                else:
                    path = Path(request["path"]).expanduser().resolve()
                    profile = json.loads(path.read_bytes())
                    self._validate_profile(profile)
                    for axis, record in raw.items():
                        if record.get("identity") != profile["axes"][axis]["identity"]:
                            raise ValueError(
                                "Approved profile belongs to different hardware or firmware"
                            )
                self.hardware["servo_profile"] = str(path)
                self.hardware["servo_profile_sha256"] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                self.last_verification = None
                self.stage.controller.servo_revision += 1
                covered_outputs = {
                    (self.stage.device_number, output)
                    for output in self.stage.axes_mapping.values()
                }
                if (
                    self.stage.controller.servo_operation_error
                    and self.stage.controller.servo_operation_axis in covered_outputs
                ):
                    try:
                        for manager in self.stage.controller.servo_managers:
                            if not manager.stage._closed:
                                manager.verify()
                    except (ValueError, RuntimeError, OSError):
                        pass  # Keep the failed-operation interlock until reconciled.
                    else:
                        self.stage.controller.servo_operation_error = None
                        self.stage.controller.servo_operation_axis = None
                return {**self._snapshot(preset), "binding_changed": True}
            axis = request.get("axis")
            if axis not in raw or not raw[axis]["supported"]:
                raise ValueError("Select an axis with servo preset support")
            physical_axis = (self.stage.device_number, self.stage.axes_mapping[axis])
            if (
                self.stage.controller.servo_operation_error
                and self.stage.controller.servo_operation_axis != physical_axis
            ):
                raise RuntimeError(
                    "Reconcile the unconfirmed preset operation on its affected axis first"
                )
            profile = self._profile()
            # An uncommissioned wrapper cannot overwrite another owner's
            # approved output. Resolve conflicts through the owning microscope.
            for manager in self.stage.controller.servo_managers:
                if manager is self or manager.stage._closed:
                    continue
                if manager.stage.device_number != self.stage.device_number:
                    continue
                if physical_axis[1] not in manager.stage.axes_mapping.values():
                    continue
                if manager._profile() is not None:
                    raise RuntimeError(
                        "Another microscope has an approved profile for this output; "
                        "close that owner before changing its presets"
                    )
            if profile:
                expected = profile["axes"][axis]
                for key in ("identity", "acceleration"):
                    if raw[axis][key] != expected[key]:
                        raise RuntimeError(
                            f"Zaber {axis} {key} differs from its approved profile"
                        )
            if operation == "restore":
                if profile is None:
                    raise RuntimeError(
                        "Select an approved profile before restoring LIVE tuning"
                    )
                source = profile["axes"][axis]["startup"]
                tuner = ServoTuner(self.stage._axes[axis])
                if tuning_readback(tuner, P(source)) != expected["live"]:
                    raise RuntimeError(
                        "Approved preset contents changed; restore with Zaber Launcher and reverify"
                    )
            else:
                tuner = ServoTuner(self.stage._axes[axis])
                if profile and raw[axis]["live"] != expected["live"]:
                    raise RuntimeError(
                        "LIVE tuning differs from the approved profile; refusing to persist it"
                    )
            # Save the exact reviewed state (including destination preset) before
            # any hardware write. A failed backup prevents the write entirely.
            write_new_json(
                request["backup_path"],
                {
                    "kind": "zaber-servo-backup",
                    "created_at": stamp,
                    "operation": operation,
                    "axis": axis,
                    "snapshot": before,
                },
            )
            self._idle()
            for manager in self.stage.controller.servo_managers:
                manager.last_verification = None
            self.stage.controller.servo_revision += 1
            try:
                if operation == "save_preset":
                    tuner.load_paramset(P(preset), P.LIVE)
                    if tuning_readback(tuner, P(preset)) != raw[axis]["live"]:
                        raise RuntimeError("Saved preset readback differs from LIVE")
                    tuner.set_startup_paramset(P(preset))
                else:
                    tuner.load_paramset(P.LIVE, P(source))
                after = self._snapshot(preset)
                expected_raw = deepcopy(raw)
                if operation == "save_preset":
                    expected_raw[axis].update(
                        startup=preset, startup_tuning=raw[axis]["live"]
                    )
                    if after["axes"][axis]["selected_tuning"] != raw[axis]["live"]:
                        raise RuntimeError("Preset verification failed")
                else:
                    expected_raw[axis]["live"] = expected["live"]
                actual = {
                    a: {k: record[k] for k in expected_raw[a]}
                    for a, record in after["axes"].items()
                }
                if actual != expected_raw:
                    raise RuntimeError(
                        "Servo transaction readback failed; review backup and refresh"
                    )
                self.stage.controller.servo_operation_error = None
                self.stage.controller.servo_operation_axis = None
                after["operation_error"] = None
                # The snapshot preceded reconciliation. Replace only the stale
                # interlock labels; no additional hardware reads or writes.
                for record in after["axes"].values():
                    record["status"] = self._status(
                        record,
                        record["differences"],
                        bool(after["approved_axes"]),
                        after["profile_error"],
                    )
                return after
            except Exception as error:
                # A timeout can mean a write was accepted. Never retry, restore
                # all settings, clear faults, or mark a partial action verified.
                self.stage.controller.servo_operation_error = f"Servo operation unconfirmed: {error}. Backup: {request['backup_path']}"
                self.stage.controller.servo_operation_axis = physical_axis
                raise RuntimeError(
                    self.stage.controller.servo_operation_error
                ) from error

    def _hardware_home(self, request: dict[str, Any]) -> dict[str, Any]:
        """Route nonblocking home commands using the existing controller owner."""
        from navigate.model.devices.stage.zaber_home import ZaberHardwareHome

        controller = self.stage.controller
        with controller.lock:
            self.stage._check_open()
            operation = request["operation"]
            if operation == "home":
                controller.require_motion_owner(None)
                session = ZaberHardwareHome(self, request)
                controller.home_session = session
                controller.servo_revision += 1
                for manager in controller.servo_managers:
                    manager.last_verification = None
                try:
                    session.launch()
                except Exception:
                    controller.home_session = None
                    raise
            else:
                session = controller.home_session
                if session is None or request.get("home_id") != session.id:
                    raise RuntimeError(
                        "Hardware homing session changed; refresh its status"
                    )
                if operation == "home_stop":
                    session.cancel.set()
                elif operation == "home_recover":
                    if session.status()["state"] != "recovery_required":
                        raise RuntimeError("No failed homing cleanup to recover")
                    session.launch(recovery=True)
            return {"homing": session.status()}
