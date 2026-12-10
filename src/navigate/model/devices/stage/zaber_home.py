"""Bounded, cancellable hardware referencing on an existing Zaber connection."""

from __future__ import annotations

from copy import deepcopy
import json
import logging
import math
from threading import Event, Lock, Thread
import time
from typing import Any
from uuid import uuid4

from navigate.model.devices.stage.zaber_servo import ZaberServoProfiles, write_new_json

logger = logging.getLogger(__name__)


class ZaberHardwareHome:
    """Own a controller until referencing and settings preservation are confirmed.

    Parameters
    ----------
    profiles : ZaberServoProfiles
        Existing wrapper's commissioned settings service.
    request : dict
        Selected axis, reviewed revision and new backup filename.

    Notes
    -----
    The caller holds the controller lock during construction and publication.
    Only maxspeed is temporarily written; no tuning or acceleration is applied.
    """

    def __init__(self, profiles: ZaberServoProfiles, request: dict[str, Any]) -> None:
        #: ZaberServoProfiles: Existing profile and connection owner.
        self.profiles = profiles
        #: ZaberStage: Wrapper containing the selected physical output.
        self.stage = profiles.stage
        #: ZaberController: Shared transaction lock and ownership record.
        self.controller = self.stage.controller
        #: str: Token preventing stale stop/recovery requests affecting a later home.
        self.id = uuid4().hex
        #: str: Selected software axis; one output is homed per request.
        self.axis = request.get("axis")
        if self.axis not in self.stage._axes or self.axis == "theta":
            raise ValueError("Select a linear Zaber axis to home")
        self.handle = self.stage._axes[self.axis]
        self.device = self.controller.devices[self.stage.device_number]
        before = profiles._snapshot(request.get("preset", 1))
        if request.get("revision") != before["revision"]:
            raise RuntimeError("Refresh and review the stage settings before homing")
        if profiles._profile() is None:
            raise RuntimeError(
                "Approve or select a validated servo profile before homing"
            )
        self.stage.verify_servo_profile()
        profiles._idle()
        for name, handle in self.stage._axes.items():
            # Several outputs can need referencing after power-up. Homing one
            # must not require another unreferenced, stationary output to move.
            if set(handle.warnings.get_flags()) - {"WR"}:
                raise RuntimeError(f"Inspect Zaber {name} warnings before homing")
        if self.handle.is_homed():
            raise RuntimeError(
                "Selected axis is already referenced; no home was issued"
            )
        units = self.controller.units
        self.speed_before = self.handle.settings.get("maxspeed")
        cap = self.handle.settings.convert_to_native_units(
            "maxspeed", 1000.0, units.VELOCITY_MICROMETRES_PER_SECOND
        )
        if not all(math.isfinite(v) and v >= 1 for v in (cap, self.speed_before)):
            raise ValueError("Invalid homing speed readback")
        self.speed_cap = math.floor(min(self.speed_before, cap))
        speed_um_s = self.handle.settings.convert_from_native_units(
            "maxspeed", self.speed_cap, units.VELOCITY_MICROMETRES_PER_SECOND
        )
        low = self.handle.settings.get("limit.min", units.LENGTH_MICROMETRES)
        high = self.handle.settings.get("limit.max", units.LENGTH_MICROMETRES)
        if (
            not all(math.isfinite(v) for v in (low, high, speed_um_s))
            or high <= low
            or speed_um_s <= 0
        ):
            raise ValueError("Invalid homing travel or speed limits")
        self.timeout = (high - low) / speed_um_s + 60.0
        if self.timeout > 3600:
            raise ValueError("Homing would exceed the one-hour timeout limit")
        self.before = profiles._read()
        self.state_before = json.loads(self.device.get_state())
        write_new_json(
            request["backup_path"],
            {
                "kind": "zaber-hardware-home-backup",
                "home_id": self.id,
                "axis": self.axis,
                "settings": self.before,
                "state": self.state_before,
                "profile_sha256": profiles.hardware["servo_profile_sha256"],
            },
        )
        #: Event: Cancellation remains set throughout cleanup and recovery.
        self.cancel = Event()
        #: Lock: Protects detached progress without taking the serial-port lock.
        self.status_lock = Lock()
        #: dict: Public progress and cleanup evidence.
        self.progress = dict(
            id=self.id,
            axis=self.axis,
            active=True,
            state="starting",
            position_um=None,
            elapsed_s=0.0,
            error=None,
            speed_cap_um_s=speed_um_s,
        )
        #: Thread or None: Device-owned worker, independent of the model RPC loop.
        self.worker: Thread | None = None
        self.changed_speed = False
        self.started = False

    @property
    def active(self) -> bool:
        """Return whether motion or unresolved cleanup still owns the controller."""
        with self.status_lock:
            return self.progress["active"]

    def status(self) -> dict[str, Any]:
        """Return detached progress without performing hardware I/O."""
        with self.status_lock:
            return deepcopy(self.progress)

    def _update(self, **fields: Any) -> None:
        with self.status_lock:
            self.progress.update(fields)

    def launch(self, *, recovery: bool = False) -> None:
        """Start initial homing or explicit cleanup-only recovery."""
        if self.worker is not None and self.worker.is_alive():
            raise RuntimeError("Homing worker is still running")
        if recovery:
            self._update(state="verifying")
        self.worker = Thread(
            target=self._run, args=(recovery,), daemon=False, name="zaber-hardware-home"
        )
        self.worker.start()

    def _write(self, command: str) -> None:
        allowed = {
            "home",
            "stop",
            f"set maxspeed {self.speed_cap}",
            f"set maxspeed {round(self.speed_before)}",
        }
        if command not in allowed:
            raise ValueError("Unexpected homing command")
        reply = self.handle.generic_command(command)
        if reply.reply_flag != "OK":
            raise RuntimeError(f"Zaber rejected {command}: {reply}")

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise InterruptedError("Hardware homing cancelled")

    def _home(self) -> None:
        units = self.controller.units
        start = time.monotonic()
        with self.controller.lock:
            self._check_cancel()
            self.profiles._idle()
            self.profiles.verify()
            if (
                self.profiles._read() != self.before
                or json.loads(self.device.get_state()) != self.state_before
            ):
                raise RuntimeError("Controller settings changed before homing")
            if self.handle.is_homed() or set(self.handle.warnings.get_flags()) - {"WR"}:
                raise RuntimeError(
                    "Axis referencing or warning status changed before homing"
                )
            self.changed_speed = True  # A timeout can still mean the write succeeded.
            self._write(f"set maxspeed {self.speed_cap}")
            if self.handle.settings.get("maxspeed") != self.speed_cap:
                raise RuntimeError("Homing speed cap was not confirmed")
            self._check_cancel()
            self.started = True
            for axis in self.stage._axes:
                self.stage._invalidate_move(axis)
            self._write("home")
        while True:
            self._check_cancel()
            with self.controller.lock:
                flags = set(self.handle.warnings.get_flags())
                error = self.handle.settings.get(
                    "encoder.pos.error", units.LENGTH_MICROMETRES
                )
                position = self.handle.get_position(units.LENGTH_MICROMETRES)
                busy = self.handle.is_busy()
                if (
                    flags - {"WR", "WH"}
                    or not math.isfinite(error)
                    or abs(error) >= 300
                ):
                    raise RuntimeError(
                        f"Homing fault: warnings={sorted(flags)}, following error={error} um"
                    )
                if not math.isfinite(position):
                    raise RuntimeError("Nonfinite homing position")
                if any(
                    self.device.get_axis(i).is_busy()
                    for i in range(1, self.device.axis_count + 1)
                    if i != self.stage.axes_mapping[self.axis]
                ):
                    raise RuntimeError("Another output moved during hardware homing")
                self._update(
                    state="homing",
                    position_um=position,
                    elapsed_s=time.monotonic() - start,
                    following_error_um=error,
                )
                if not busy:
                    if not self.handle.is_homed() or flags:
                        raise RuntimeError(
                            "Hardware home did not confirm a referenced, fault-free axis"
                        )
                    break
            if time.monotonic() - start > self.timeout:
                raise TimeoutError("Hardware homing exceeded its travel deadline")
            self.cancel.wait(0.05)

    def _cleanup(self, natural: bool) -> None:
        self._update(state="verifying")
        with self.controller.lock:
            if not natural and self.started:
                self._write("stop")
        deadline = time.monotonic() + 10.0
        while True:
            with self.controller.lock:
                busy = self.handle.is_busy()
            if not busy:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Homing stop could not be confirmed")
            time.sleep(0.05)
        with self.controller.lock:
            self.profiles._idle()
            if self.changed_speed:
                self._write(f"set maxspeed {round(self.speed_before)}")
                if self.handle.settings.get("maxspeed") != self.speed_before:
                    raise RuntimeError("Original speed could not be restored")
            if (
                self.profiles._read() != self.before
                or json.loads(self.device.get_state()) != self.state_before
            ):
                raise RuntimeError(
                    "Settings changed during homing; inspect before recovery"
                )
            homed = self.handle.is_homed()
            if natural and (not homed or self.handle.warnings.get_flags()):
                raise RuntimeError("Final hardware reference status was not confirmed")
            self._update(
                active=False,
                state="completed" if natural else "stopped",
                settings_unchanged=True,
                homed=homed,
            )

    def _run(self, recovery: bool) -> None:
        natural = False
        try:
            if not recovery:
                self._home()
                self._check_cancel()
                natural = True
        except Exception as error:
            logger.exception("Zaber hardware homing failed on %s", self.axis)
            self._update(error=str(error), motion_error=str(error))
        finally:
            try:
                self._cleanup(natural)
            except Exception as error:
                logger.exception(
                    "Zaber hardware homing cleanup failed on %s", self.axis
                )
                original = self.status().get("motion_error")
                self._update(
                    active=True,
                    state="recovery_required",
                    error=f"{original}; cleanup: {error}" if original else str(error),
                )
