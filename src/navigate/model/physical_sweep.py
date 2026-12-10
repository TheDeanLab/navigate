"""Configured physical acquisition using explicit stage and camera interfaces."""

from __future__ import annotations

from dataclasses import asdict

import hashlib
import math
import threading
import time
from typing import Any, Callable

import numpy as np

from navigate.model.devices.daq.encoder_program import EncoderProgram
from navigate.model.frame_pipeline import FrameBatch, FrameIssue
from navigate.model.sweep_contract import SweepCapabilities, SweepObservation, SweepSpec
from navigate.tools.slab_geometry import SlabPlan, SweepPlan


class MonotonicSweepClock:
    """Bound worker sleeps using the actual monotonic clock."""

    @property
    def now_ns(self) -> int:
        return time.monotonic_ns()

    def advance_to(self, target_ns: int) -> None:
        # A sleep can finish before a coarse platform clock ticks (notably
        # Windows before Python 3.13). Verify progress in the same clock domain
        # used by the coordinator, while keeping the worker wait bounded.
        deadline = min(target_ns, self.now_ns + 20_000_000)
        while (remaining := deadline - self.now_ns) > 0:
            time.sleep(remaining / 1e9)


class _CameraStopOperation:
    """Retain one SDK call and its buffers until its completion is acknowledged."""

    def __init__(self, session: PhysicalEncoderSession) -> None:
        self.done = threading.Event()
        self.capture_stopped = False
        self.final: FrameBatch | None = None
        self.error: BaseException | None = None
        self.applied = False
        self.thread = threading.Thread(
            target=self._run, args=(session,), name="slab-camera-stop", daemon=True
        )

    def _run(self, session: PhysicalEncoderSession) -> None:
        try:
            if session._capture_started and not session.capture.stop_capture():
                raise RuntimeError("Camera capture stop unconfirmed")
            self.capture_stopped = True
            if session._receipts_armed:
                self.final = session.backend.camera.get_frame_receipts(
                    timeout_ms=0, max_frames=1
                )
        except BaseException as exc:
            self.error = exc
        finally:
            self.done.set()


def scope_encoder_program(frames: int) -> EncoderProgram:
    """Load the explicit historical commissioning example for standalone tooling.

    Physical acquisition never uses this helper; it requires an instrument profile.
    """
    from pathlib import Path
    import yaml
    from navigate.config.slab_instrument import SlabInstrument

    with (
        Path(__file__).parents[1] / "config" / "slab_instrument_example.yml"
    ).open() as source:
        profile = SlabInstrument.from_dict(yaml.safe_load(source))
    return profile.program(frames)


class PhysicalEncoderBackend:
    """Coordinate configured device adapters without vendor-specific motion calls."""

    native_raster = False

    def __init__(
        self,
        *,
        camera: Any,
        stage: Any,
        daq: Any,
        instrument: Any,
        operating_point: dict[str, float],
        scope_only: bool = False,
        controller_exclusive: bool = False,
        suspend_polling: Callable[[], Any] | None = None,
        resume_polling: Callable[[], Any] | None = None,
    ) -> None:
        from navigate.config.slab_instrument import SlabInstrument
        from navigate.model.slab_device_interfaces import make_slab_adapters

        self.camera, self.stage, self.daq = camera, stage, daq
        self.requested_instrument = SlabInstrument.from_dict(instrument)
        capture_method = (
            "create_native_encoder_sweep"
            if self.native_raster
            else "create_encoder_sweep"
        )
        if any(
            not callable(getattr(daq, method, None))
            for method in (
                "get_slab_device_inventory",
                "preflight_slab_program",
                capture_method,
            )
        ):
            raise ValueError(
                "A real shared NI DAQ with instrument inventory, program preflight "
                "and the selected capture mode is required"
            )
        self.instrument = self.requested_instrument.resolved(
            daq.get_slab_device_inventory()
        )
        self.config = self.instrument.to_dict()
        self.point = dict(operating_point)
        if self.point not in self.config["timing"]["operating_points"]:
            raise ValueError("Timing point is not part of the instrument profile")
        self.scope_only, self.controller_exclusive = scope_only, controller_exclusive
        self.suspend_polling, self.resume_polling = suspend_polling, resume_polling
        self.motion_adapter, self.camera_adapter = make_slab_adapters(
            stage=stage,
            camera=camera,
            profile=self.instrument,
            controller_exclusive=controller_exclusive,
        )
        self.clock = MonotonicSweepClock()
        self.sessions = []
        self.plan = None

    def program(self, frames: int) -> EncoderProgram:
        """Compile the exact frozen instrument route for this capture epoch."""
        return self.instrument.program(frames, native=self.native_raster)

    def _validate_sweep(self, sweep: SweepPlan) -> None:
        if not 2 <= sweep.frame_count <= self.config["motion"]["max_frames"]:
            raise ValueError("Sweep exceeds configured frame budget")
        if (
            sweep.view.shape != tuple(self.config["camera"]["shape"])
            or sweep.view.bytes_per_pixel != 2
        ):
            raise ValueError("Calibrated view differs from configured camera format")
        if not math.isclose(
            abs(sweep.signed_step_um), self.point["spacing_um"], abs_tol=1e-8
        ) or not math.isclose(sweep.speed_um_s, self.point["speed_um_s"], abs_tol=1e-8):
            raise ValueError("Plan differs from the configured encoder spacing/speed")
        if sweep.focus_um is not None:
            raise ValueError("Physical focus commands are not qualified")

    def preflight(self, plan: SlabPlan) -> None:
        """Read connected identities and capabilities without arming or motion."""
        if self.scope_only is not True or self.controller_exclusive is not True:
            raise ValueError(
                "Scope-only wiring and exclusive device ownership required"
            )
        if any(not session.restored for session in self.sessions):
            raise RuntimeError("Previous physical sweep requires recovery")
        if not plan.sweeps or plan.request.timing_mode != "encoder":
            raise ValueError("Physical profile requires encoder sweeps")
        if (
            len({s.view.view_id for s in plan.sweeps}) != 1
            or len({s.channel for s in plan.sweeps}) != 1
            or plan.request.view_groups
        ):
            raise ValueError(
                "Physical profile requires one sequential view and channel"
            )
        for sweep in plan.sweeps:
            self._validate_sweep(sweep)
        method = (
            "create_native_encoder_sweep"
            if self.native_raster
            else "create_encoder_sweep"
        )
        if not callable(getattr(self.daq, method, None)):
            raise ValueError("The shared DAQ does not implement this capture mode")
        if self.native_raster and not self.motion_adapter.supports_native_raster:
            raise ValueError("Stage adapter does not support native row timing")
        if self.program(2).quadrature_source is not None and (
            self.native_raster
            or not self.motion_adapter.supports_quadrature_frame_source
        ):
            raise ValueError("Stage adapter does not support this NI quadrature source")
        if not self.motion_adapter.supports_encoder_frame_events:
            raise ValueError(
                "Stage adapter supports motion-only commissioning; finite encoder "
                "frame pulses, division and scan-window gating require implementation "
                "and PXI qualification before camera/DAQ acquisition"
            )
        self.daq.preflight_slab_program(self.program(2))
        self.motion_adapter.preflight(plan, native=self.native_raster)
        self.camera_adapter.preflight(
            exposure_ms=self.point["exposure_ms"],
            interval_ms=self.point["nominal_interval_ms"],
        )
        self.plan = plan

    def describe(self, sweep: SweepPlan) -> SweepCapabilities:
        self._validate_sweep(sweep)
        return SweepCapabilities(
            self.config["camera"]["serial_number"],
            self.config["camera"]["dtype"],
            timing_modes=("encoder",),
            simulation=False,
            exposure_feedback_required=True,
        )

    def create_session(
        self, spec: SweepSpec, ring_capacity: int
    ) -> PhysicalEncoderSession:
        if self.plan is None or spec.sweep not in self.plan.sweeps:
            raise ValueError("Preflight the frozen physical plan first")
        if any(not session.restored for session in self.sessions):
            raise RuntimeError("A physical attempt still owns the devices")
        if (
            not 2 <= ring_capacity <= 32
            or spec.stream.camera_id != self.config["camera"]["serial_number"]
        ):
            raise ValueError("Invalid physical ring size or stream identity")
        session = PhysicalEncoderSession(self, spec, ring_capacity)
        self.sessions.append(session)
        return session

    def confirmed_context(self) -> dict[str, Any]:
        return {
            "profile": self.config["profile_id"],
            "simulation": False,
            "scope_only": True,
            "independent_inhibit_qualified": False,
            "instrument": self.config,
            "instrument_fingerprint": self.instrument.fingerprint,
            "requested_instrument_fingerprint": self.requested_instrument.fingerprint,
            "wiring": self.instrument.wiring(),
            "encoder_spacing_um": self.point["spacing_um"],
            "speed_um_s": self.point["speed_um_s"],
            "nominal_period_ns": round(self.point["nominal_interval_ms"] * 1e6),
            "actual_period_ns": round(
                self.point["spacing_um"] / self.point["speed_um_s"] * 1e9
            ),
            "camera_serial": self.config["camera"]["serial_number"],
            "position_quality": "planned_encoder_lattice_not_optically_qualified",
            "sessions": [session.evidence for session in self.sessions],
            "ni_program": self.program(
                self.plan.sweeps[0].frame_count if self.plan else 2
            ).to_dict(),
            **self.motion_adapter.confirmed_context(),
        }

    def recover(self) -> bool:
        """Retry retained cleanup without returning the stage or starting capture."""
        errors = []
        for session in self.sessions:
            if session.restored:
                continue
            session.allow_return = False
            for method in (
                "inhibit_outputs",
                "stop_stage",
                "stop_camera",
                "restore_camera",
                "restore_daq",
                "restore_stage",
                "restore_polling",
            ):
                try:
                    if method == "stop_camera":
                        session.stop_camera(retry_failed=True)
                    else:
                        getattr(session, method)()
                except Exception as exc:
                    errors.append(f"{method}: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))
        return all(session.restored for session in self.sessions)


class PhysicalEncoderSession:
    """One camera epoch with retained motion, output, and image ownership."""

    _CAMERA_STOP_TIMEOUT_S = 5.0

    def __init__(
        self, backend: PhysicalEncoderBackend, spec: SweepSpec, ring_capacity: int
    ) -> None:
        self.backend, self.spec, self.ring_capacity = backend, spec, ring_capacity
        self.clock = backend.clock
        self.ni = None
        self._polling_suspended = self._capture_started = False
        self._receipts_armed = self._ni_closed = self._camera_stopped = False
        self._camera_stop_operation = None
        self._camera_stop_lock = threading.Lock()
        self._camera_restored = self._stage_restored = False
        self._started = self._receiver_armed = self._natural = self._inhibited = False
        self._quiet_since = self._quiet_key = None
        self._abort_camera_quiet_since = self._abort_camera_count = None
        self._status = None
        self._camera_count = self._delivery_progress_count = 0
        self._delivery_stalled_since = None
        self._stage_stopped = False
        self._check_cancel = lambda: None
        self.allow_return = self.restored = False
        self.evidence = {
            "sweep_id": spec.sweep.sweep_id,
            "stream": asdict(spec.stream),
            "position_index": spec.position_index,
            "row_index": spec.sweep.row_index,
            "height_index": spec.sweep.height_index,
            "ni_program": backend.program(self.frame_count).to_dict(),
            "host_stop_issued": False,
            "return_samples": [],
        }
        self.motion = backend.motion_adapter.create_session(
            getattr(self, "specs", (spec,)), self.evidence
        )
        self.capture = backend.camera_adapter.create_capture(
            spec, ring_capacity, self.evidence
        )

    @property
    def frame_count(self) -> int:
        return self.spec.sweep.frame_count

    def _create_ni(self) -> Any:
        program = self.backend.program(self.frame_count)
        if program.quadrature_source is not None:
            program = self.motion.bind_frame_source(program)
            self.evidence["ni_program"] = program.to_dict()
        return self.backend.daq.create_encoder_sweep(program)

    def set_cancel_check(self, check: Callable[[], None]) -> None:
        self._check_cancel = check
        self.motion.set_cancel_check(check)

    def prepare(self) -> None:
        if self.backend.suspend_polling:
            self.backend.suspend_polling()
            self._polling_suspended = True
        self.motion.prepare()
        self.ni = self._create_ni()
        self.ni.expect_devices(
            {
                d["name"]: (d["product_type"], d["serial_number"])
                for d in self.backend.config["daq"]["devices"].values()
            }
        )
        self.ni.prepare()

    def arm_camera(self) -> None:
        self.motion.verify_ready()
        self._require_camera_stop_acknowledged()
        try:
            self.capture.arm()
        finally:
            self._capture_started = self.capture.capture_started
            self._receipts_armed = self.capture.receipts_armed

    def start_scan(self) -> None:
        if not self.is_ready():
            raise RuntimeError("Physical receivers are not armed")
        self.ni.enable_outputs()
        self._started = True
        self._stage_stopped = False
        self.motion.start()

    def arm_daq(self) -> None:
        self.ni.arm()

    def arm_receiver(self) -> None:
        self._require_camera_stop_acknowledged()
        batch = self.backend.camera.get_frame_receipts(timeout_ms=0, max_frames=1)
        if batch.camera_count != 0 or batch.receipts or batch.issues:
            raise RuntimeError("Unexpected camera activity before encoder start")
        self._receiver_armed = True

    def is_ready(self) -> bool:
        return (
            self._capture_started
            and self._receiver_armed
            and self.ni.poll().state == "armed"
        )

    def collect_status(self, max_frames: int) -> SweepObservation:
        self._require_camera_stop_acknowledged()
        batch = (
            self.backend.camera.get_frame_receipts(timeout_ms=0, max_frames=max_frames)
            if self._receipts_armed and not self._camera_stopped
            else FrameBatch(camera_count=self._camera_count)
        )
        if batch.camera_count is not None:
            self._camera_count = batch.camera_count
        if self.ni is not None and not self._ni_closed:
            self._status = self.ni.poll()
        status = self._status
        issues = list(batch.issues)
        if status is not None:
            issues.extend(FrameIssue("ni_failed", error) for error in status.errors)
        if self._started and not self._inhibited and status is not None:
            now = time.monotonic()
            if (
                self._camera_count != self._delivery_progress_count
                or status.camera_exposures <= self._camera_count
            ):
                self._delivery_stalled_since = None
            elif self._delivery_stalled_since is None:
                self._delivery_stalled_since = now
            elif now - self._delivery_stalled_since >= 2.0:
                self.evidence["camera_delivery_stall"] = {
                    "camera_frames": self._camera_count,
                    "exposure_events": status.camera_exposures,
                    "no_progress_seconds": now - self._delivery_stalled_since,
                }
                raise RuntimeError(
                    "Camera image delivery stalled for two seconds despite "
                    "exposure feedback; acquisition requires verified cleanup"
                )
            self._delivery_progress_count = self._camera_count
        if self._started and not self._inhibited and not self._natural:
            idle = self.motion.poll_idle()
            key = (
                status.position_events,
                status.frame_launches,
                status.camera_exposures,
                self._camera_count,
            )
            now = time.monotonic()
            if idle and key == self._quiet_key:
                self._quiet_since = (
                    now if self._quiet_since is None else self._quiet_since
                )
                if now - self._quiet_since >= 0.5:
                    self.evidence["before_stationary_verification"] = asdict(status)
                    self.motion.wait_until_stopped()
                    self.evidence["before_ni_finish"] = asdict(self.ni.poll())
                    self._status = status = self.ni.finish()
                    self._record_source_evidence()
                    self.evidence["after_ni_finish"] = asdict(status)
                    self._ni_closed = status.state == "finished"
                    if status.errors or status.state != "finished":
                        raise RuntimeError(
                            f"Physical finite completion failed: {status.errors}"
                        )
                    self._natural = True
                    self._stage_stopped = True
            else:
                self._quiet_since = None
            self._quiet_key = key
        expected = self.frame_count
        abort_camera_done = False
        if self._inhibited and self._ni_closed:
            # The scope inhibit line is not wired. Only confirmed task closure
            # establishes that further triggers have been suppressed. Accepted
            # readouts may still arrive; drain them until the observed camera
            # count and empty receipt batches stay quiet for at least 500 ms.
            now = time.monotonic()
            if (
                batch.camera_count is not None
                and not batch.receipts
                and not batch.issues
            ):
                if (
                    self._abort_camera_quiet_since is None
                    or self._abort_camera_count != self._camera_count
                ):
                    self._abort_camera_quiet_since = now
                abort_camera_done = now - self._abort_camera_quiet_since >= 0.5
            else:
                self._abort_camera_quiet_since = None
            self._abort_camera_count = self._camera_count
        if self._camera_count > expected:
            issues.append(
                FrameIssue("camera_excess", "Camera exceeded expected frames")
            )
        self.evidence.update(
            camera_frames=self._camera_count,
            natural_completion=self._natural,
            ni_status=status.to_dict() if status else None,
            abort_camera_drained=abort_camera_done,
        )
        return SweepObservation(
            FrameBatch(batch.receipts, tuple(issues), self._camera_count, batch.status),
            status.position_events if status else None,
            status.frame_launches if status else None,
            self._camera_count,
            self._natural or self._stage_stopped,
            self._natural or self._ni_closed,
            (self._natural and self._camera_count == expected)
            or self._camera_stopped
            or abort_camera_done,
            exposure_events=status.camera_exposures if status else None,
        )

    def copy_frame(self, receipt: Any, target: np.ndarray) -> None:
        """Copy owned pixels and retain a bounded checksum before writer handoff."""
        self._require_camera_stop_acknowledged()
        records = self.evidence.setdefault("frame_sha256", [])
        if len(records) >= self.frame_count or receipt.camera_sequence != len(records):
            raise RuntimeError("Physical copy sequence exceeds its checksum budget")
        if not target.flags.c_contiguous:
            raise ValueError("Physical frame copies require contiguous owned storage")
        self.backend.camera.copy_frame(receipt, target)
        records.append(
            {
                "camera_sequence": receipt.camera_sequence,
                "sha256": hashlib.sha256(memoryview(target).cast("B")).hexdigest(),
            }
        )

    def set_acquisition_outcome(self, *, success: bool) -> None:
        """Permit a return correction only after successful coordinated draining."""
        self.allow_return = bool(success and self._natural)

    def inhibit_outputs(self) -> None:
        self._inhibited = True
        if self.ni is None:
            # Positioning can be cancelled before any NI executor is created.
            # There are no owned output tasks to close; permit the empty drain.
            self._ni_closed = True
        elif not self._ni_closed:
            # The request line is UNCONNECTED in this profile. Closing tasks
            # and writing verified safe values is necessary to suppress TTL.
            try:
                closed = self.ni.close()
            finally:
                self._record_source_evidence()
            if not closed:
                raise RuntimeError("NI scope outputs could not be made safe")
            self._status = self.ni.poll()
            self._ni_closed = True

    def _record_source_evidence(self) -> None:
        """Copy the finite position record once at stop, not on every poll."""
        if self.ni is not None and self.ni.program.quadrature_source is not None:
            self.evidence["quadrature_frame_source"] = self.ni.quadrature_evidence()

    def _require_camera_stop_acknowledged(self) -> None:
        operation = self._camera_stop_operation
        if operation is not None and not operation.applied:
            raise RuntimeError(
                "Camera stop remains pending; recovery must acknowledge its result"
            )

    def stop_camera(self, *, retry_failed: bool = False) -> None:
        """Bound a retained SDK stop without abandoning or racing its native call.

        Parameters
        ----------
        retry_failed : bool, optional
            Explicit recovery may retry a completed, unconfirmed stop. An
            operation still running is always reused and never cancelled.
        """
        with self._camera_stop_lock:
            if self._camera_stopped:
                return
            operation = self._camera_stop_operation
            if operation is None or (
                retry_failed and operation.applied and not operation.capture_stopped
            ):
                operation = self._camera_stop_operation = _CameraStopOperation(self)
                self.evidence["camera_stop_pending"] = True
                self.evidence["camera_stop_attempts"] = (
                    self.evidence.get("camera_stop_attempts", 0) + 1
                )
                try:
                    operation.thread.start()
                except Exception as exc:
                    # Thread.start failures occur before its worker starts.
                    # Keep this a completed failure that explicit recovery can
                    # retry; BaseException may interrupt an already-started
                    # worker, so it must not fabricate completion here.
                    operation.error = exc
                    operation.done.set()
                self.evidence["camera_stop_thread_id"] = operation.thread.native_id
        if not operation.done.wait(self._CAMERA_STOP_TIMEOUT_S):
            self.evidence["camera_stop_wait_timed_out"] = True
            raise TimeoutError(
                "Camera SDK stop is still pending; buffers and device ownership "
                "remain reserved. Recovery will wait for the same operation."
            )
        with self._camera_stop_lock:
            if self._camera_stopped:
                return
            operation.applied = True
            self.evidence["camera_stop_pending"] = False
            self.evidence["camera_stop_capture_confirmed"] = operation.capture_stopped
            self.evidence["camera_stop_error"] = (
                f"{type(operation.error).__name__}: {operation.error}"
                if operation.error is not None
                else None
            )
            # A native stop can succeed before its final transfer query fails.
            # Record confirmed ownership state before raising validation faults.
            self._camera_stopped = operation.capture_stopped
            if self._capture_started and self._camera_stopped:
                self.backend.camera.is_acquiring = False
            if operation.error is not None:
                raise RuntimeError(f"Camera stop operation failed: {operation.error}")
            final = operation.final
        if final is not None:
            # DCAM can confirm capture stop while latching a failed final
            # transfer query. Inspect that stopped-buffer observation before
            # releasing receipts; it must agree with the completed drain.
            previous_count = self._camera_count
            self.evidence["camera_final_stop_count"] = final.camera_count
            self.evidence["camera_final_stop_issues"] = [
                issue.code for issue in final.issues
            ]
            if final.camera_count is not None:
                self._camera_count = final.camera_count
                self.evidence["camera_frames"] = self._camera_count
            if final.issues or final.receipts or final.camera_count != previous_count:
                raise RuntimeError(
                    "Final camera stop observation disagrees with the completed drain"
                )

    def restore_daq(self) -> None:
        self.inhibit_outputs()
        if self.ni is None:
            self._ni_closed = True

    def stop_stage(self) -> None:
        self._stage_stopped = False
        self.motion.stop(natural=self._natural)
        self._stage_stopped = True

    def restore_camera(self) -> None:
        self._require_camera_stop_acknowledged()
        if not self._camera_stopped:
            raise RuntimeError("Stop camera before restoring its settings")
        self.capture.restore()
        self._receipts_armed = self.capture.receipts_armed
        self._camera_restored = True

    def restore_stage(self) -> None:
        if not self._stage_stopped or not self._ni_closed or not self._camera_stopped:
            raise RuntimeError(
                "Confirm stage, outputs, and camera stopped before restoring motion"
            )
        self.motion.restore()
        self._stage_restored = True

    def finalize_position(self, *, success: bool) -> None:
        if not success or not self._natural:
            return
        if not (self._stage_restored and self._camera_restored and self._ni_closed):
            raise RuntimeError("Device cleanup must complete before position return")
        self._stage_restored = False
        self.motion.finalize_position(success=True)
        self._stage_restored = True

    def restore_polling(self) -> None:
        if not (self._stage_restored and self._camera_restored and self._ni_closed):
            raise RuntimeError("Physical cleanup remains incomplete")
        self.motion.release()
        if self._polling_suspended and self.backend.resume_polling:
            self.backend.resume_polling()
            self._polling_suspended = False
        self.restored = True
