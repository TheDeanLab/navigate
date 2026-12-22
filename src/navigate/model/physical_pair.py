# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Two independently verified CXP cameras on one hardware encoder trajectory."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from ctypes import c_int32
from dataclasses import asdict
import math
import time
from typing import Any, Callable, Iterator

import numpy as np

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.device_startup_functions import SequenceDeviceFactory
from navigate.model.devices.camera.hamamatsu_outputs import HamamatsuOutputTriggers
from navigate.model.devices.camera.slab_hamamatsu import HamamatsuSlabAdapter
from navigate.model.devices.daq.ni_pair import PAIR_SYNC_LIMIT_TICKS, PairProgram
from navigate.model.devices.stage.slab_asi import ASISlabStageAdapter
from navigate.model.frame_pipeline import FrameBatch, FrameReceipt, FrameStream
from navigate.model.physical_sweep import MonotonicSweepClock, PhysicalCameraEpoch
from navigate.model.sweep_contract import SweepCapabilities, SweepObservation, SweepSpec
from navigate.tools.slab_geometry import SlabPlan, SweepPlan, plan_sweep_groups


@contextmanager
def _secondary_dcam(active: Any, serial: str) -> Iterator[Any]:
    """Borrow Camera B from discovery or temporarily open the unused index."""
    from navigate.model.devices.APIs.hamamatsu.HamamatsuAPI import DCAM, camReg

    if camReg.maxCameras != 2 or active.device_index not in (0, 1):
        raise RuntimeError("Cannot identify the free second DCAM camera")
    # Discovery opens lower indices on its way to A. B may already be open
    # even when only A has a microscope wrapper.
    dcam = SequenceDeviceFactory.get_existing_connection("camera", serial)
    if dcam is None:
        if camReg.numCameras != 1:
            raise RuntimeError("Cannot identify the free second DCAM camera")
        dcam = DCAM(1 - active.device_index, preserve_subarray=True)
        try:
            if not dcam.get_camera_handler() or dcam._serial_number != serial:
                raise RuntimeError("Cannot verify the newly opened Camera B handle")
            yield dcam
        finally:
            dcam.dev_close()
        return

    if (
        camReg.numCameras != 2
        or SequenceDeviceFactory.get_existing_connection(
            "camera", active._serial_number
        )
        is not active
        or not isinstance(dcam, DCAM)
        or dcam is active
        or dcam._serial_number != serial
        or not dcam.get_camera_handler()
        or dcam.device_index != 1 - active.device_index
    ):
        raise RuntimeError("Cannot verify the discovered Camera B handle")
    receipts = dcam._receipt_state()
    with receipts.lock:
        if (
            receipts.running
            or receipts.enabled
            or receipts.blocked_reason
            or receipts.legacy_cleanup_unconfirmed
            or dcam._slab_allocated
        ):
            raise RuntimeError("Discovered Camera B is busy or requires cleanup")
    yield dcam


class _SecondaryCamera:
    """Expose the stable receipt API on a borrowed or session-owned DCAM handle."""

    def __init__(self, dcam: Any) -> None:
        self.camera_controller = dcam
        self.is_acquiring = False
        self.camera_parameters: dict[str, Any] = {}
        self.enable_slab_frame_copy = dcam.enable_slab_frame_copy
        self.get_frame_receipt_capabilities = dcam.get_frame_receipt_capabilities
        self.arm_frame_receipts = dcam.arm_frame_receipts
        self.disarm_frame_receipts = dcam.disarm_frame_receipts
        self.get_frame_receipts = dcam.get_frame_receipts
        self.copy_frame = dcam.copy_frame


class PhysicalPairBackend:
    """Commissioned full-frame, fixed-height independent-row camera pairing."""

    physical_interleaved = True
    native_raster = False
    retain_stage_position = True

    def __init__(
        self,
        *,
        camera: Any,
        other_cameras: list[Any],
        stage: Any,
        daq: Any,
        instrument: dict[str, Any],
        operating_point: dict[str, float],
        settling_time_ms: float,
        scope_only: bool,
        controller_exclusive: bool,
        suspend_polling: Callable[[], None],
        resume_polling: Callable[[], None],
    ) -> None:
        if (
            scope_only is not True
            or controller_exclusive is not True
            or settling_time_ms != 2000
        ):
            raise ValueError(
                "The Quest pair requires scope-only, exclusive control and 2000 ms settling"
            )
        self.daq = daq
        self.camera = camera
        self.other_cameras = other_cameras
        self.instrument = SlabInstrument.from_dict(instrument).resolved(
            daq.get_slab_device_inventory()
        )
        self.instrument.require_quest_pair()
        self.config = self.instrument.to_dict()
        self.paths = self.instrument.paths_for("interleaved")
        self.point = operating_point
        if self.point not in self.config["timing"]["operating_points"]:
            raise ValueError("Unqualified camera pair operating point")
        self.motion_adapter = ASISlabStageAdapter(
            stage=stage, profile=self.instrument, controller_exclusive=True
        )
        if self.motion_adapter.axes != ("X", "Y", "Z"):
            raise ValueError("The Quest pair requires Tiger X/Y/Z axes")
        self.motion_adapter.set_settling_time(settling_time_ms)
        self.suspend_polling = suspend_polling
        self.resume_polling = resume_polling
        self.sessions: list[PairSession] = []
        self.plan: SlabPlan | None = None
        self.clock = MonotonicSweepClock()

    @staticmethod
    def _check_restart_policy(camera: Any, name: str) -> None:
        """Refuse the single-camera USB reset workaround before either arm."""
        if (
            getattr(camera, "camera_parameters", {}).get("reinitialize_on_restart")
            is True
        ):
            raise ValueError(
                f"Camera {name} has reinitialize_on_restart enabled. "
                "Disable this single-camera USB workaround for paired DCAM acquisition."
            )

    @contextmanager
    def cameras(self) -> Iterator[list[HamamatsuSlabAdapter]]:
        """Reuse existing devices and close only a handle opened by this session."""
        with ExitStack() as stack:
            active = self.camera.camera_controller
            if active._serial_number != self.paths[0]["camera"]["serial_number"]:
                raise ValueError("Active camera must be A (PHX3)")
            self._check_restart_policy(self.camera, "A")
            candidates = [
                c
                for c in self.other_cameras
                if getattr(
                    getattr(c, "camera_controller", None), "_serial_number", None
                )
                == self.paths[1]["camera"]["serial_number"]
            ]
            if not candidates:
                serial = self.paths[1]["camera"]["serial_number"]
                dcam = stack.enter_context(_secondary_dcam(active, serial))
                candidates.append(_SecondaryCamera(dcam))
            if len(candidates) != 1:
                raise ValueError("Camera B must have a unique DCAM handle")
            self._check_restart_policy(candidates[0], "B")
            adapters = []
            for name, camera, board in zip(
                ("path_a", "path_b"),
                (self.camera, candidates[0]),
                ("AS-FBD-4XCXP6-2PE8", "AS-FBD-4XCXP12-3PE4"),
            ):
                adapter = HamamatsuSlabAdapter(
                    camera=camera, profile=self.instrument, path=name
                )
                adapter.preflight(
                    exposure_ms=self.point["exposure_ms"],
                    interval_ms=self.point["nominal_interval_ms"],
                )
                sdk = camera.camera_controller
                if sdk.get_string_value(c_int32(0x04000101)) != board:
                    raise ValueError(f"Incorrect frame grabber on {name}")
                if (
                    HamamatsuOutputTriggers(sdk).field("kind", 2).get("current")
                    != "low"
                ):
                    raise ValueError(f"{name} Timing Output 2 must already be low")
                adapters.append(adapter)
            yield adapters

    def preflight(self, plan: SlabPlan) -> None:
        if any(not session.restored for session in self.sessions):
            raise RuntimeError("Previous pair needs recovery")
        if (
            plan.request.timing_mode != "encoder"
            or len({s.channel for s in plan.sweeps}) != 1
            or len(plan.height_positions_um) != 1
        ):
            raise ValueError("Use one channel, one fixed height and encoder timing")
        if len({s.slow_um for s in plan.sweeps}) != 1:
            raise ValueError("This commissioning profile supports one fixed Y row")
        groups = plan_sweep_groups(plan)
        if len(groups) != 1 or tuple(s.view.view_id for s in plan.sweeps) != tuple(
            p["view_id"] for p in self.paths
        ):
            raise ValueError("Plan one shared A/B trajectory")
        timings = dict(plan.view_timings)
        self.delays = tuple(
            timings[s.view.view_id].trigger_delay_ns for s in plan.sweeps
        )
        for sweep in plan.sweeps:
            self.describe(sweep)
            self.daq.preflight_slab_program(
                PairProgram(self.instrument, sweep.frame_count, self.delays)
            )
        self.motion_adapter.preflight(plan, native=False)
        self.check_stationary_axes(plan.sweeps[0])
        with self.cameras():
            pass
        self.plan = plan

    def check_stationary_axes(self, sweep: SweepPlan) -> None:
        for axis, target in (("Y", sweep.slow_um), ("Z", sweep.height_um)):
            actual = self.motion_adapter.tiger.get_axis_position_um(axis)
            if not math.isclose(actual, target, rel_tol=0, abs_tol=0.300001):
                raise ValueError(
                    f"Pair requires fixed {axis}. Current {actual:g} µm, target {target:g} µm"
                )

    def describe(self, sweep: SweepPlan) -> SweepCapabilities:
        if (
            sweep.focus_um is not None
            or not math.isclose(abs(sweep.signed_step_um), 1.4)
            or not math.isclose(sweep.speed_um_s, 52.5)
            or tuple(sweep.view.shape) != (2304, 4096)
        ):
            raise ValueError(
                "Pair requires full frames at 1.4 µm and 52.5 µm/s without focus motion"
            )
        path = next(p for p in self.paths if p["view_id"] == sweep.view.view_id)
        return SweepCapabilities(
            path["camera"]["serial_number"],
            "uint16",
            timing_modes=("encoder",),
            simulation=False,
            exposure_feedback_required=True,
        )

    def create_group_session(
        self, specs: tuple[SweepSpec, ...], ring_capacity: int
    ) -> PairSession:
        if (
            self.plan is None
            or tuple(s.sweep for s in specs) != self.plan.sweeps
            or any(not s.restored for s in self.sessions)
            or tuple(s.stream.camera_id for s in specs)
            != tuple(p["camera"]["serial_number"] for p in self.paths)
        ):
            raise RuntimeError("Preflight the exact pair before arming")
        session = PairSession(self, specs, ring_capacity)
        self.sessions.append(session)
        return session

    def confirmed_context(self) -> dict[str, Any]:
        return dict(
            simulation=False,
            scope_only=True,
            independent_inhibit_qualified=False,
            profile=self.config["profile_id"],
            instrument=self.config,
            instrument_fingerprint=self.instrument.fingerprint,
            wiring=PairProgram.wiring(self.instrument),
            settling_time_ms=self.motion_adapter.settling_time_ms,
            nominal_period_ns=26666667,
            actual_period_ns=26666667,
            camera_mode="global reset edge",
            position_quality="planned_encoder_lattice_not_optically_qualified",
            sessions=[s.evidence for s in self.sessions],
            **self.motion_adapter.confirmed_context(),
        )

    def recover(self) -> bool:
        failures = []
        for session in self.sessions:
            if session.restored:
                continue
            for action in [
                session.inhibit_outputs,
                session.stop_stage,
                *[
                    lambda m=m: m.stop_camera(retry_failed=True)
                    for m in session.members.values()
                    if not m._camera_stopped
                ],
                *[
                    m.restore_camera
                    for m in session.members.values()
                    if not m._camera_restored
                ],
                session.restore_daq,
                session.restore_stage,
                session.restore_polling,
            ]:
                try:
                    action()
                except Exception as error:
                    failures.append(str(error))
        if failures:
            raise RuntimeError(", ".join(failures))
        return True


class _Member(PhysicalCameraEpoch):
    """One camera owns one receipt stream and stop acknowledgment."""

    def __init__(
        self, adapter: HamamatsuSlabAdapter, spec: SweepSpec, capacity: int
    ) -> None:
        self._camera = adapter.camera
        self._init_camera()
        self.evidence = {"stream": asdict(spec.stream)}
        self.capture = adapter.create_capture(spec, capacity, self.evidence)
        self.receiver = False
        self.quiet_since: float | None = None

    def arm(self) -> None:
        try:
            self.capture.arm()
        finally:
            self._capture_started = self.capture.capture_started
            self._receipts_armed = self.capture.receipts_armed

    def poll(self, limit: int) -> FrameBatch:
        self._require_camera_stop_acknowledged()
        if not self._receipts_armed or self._camera_stopped:
            return FrameBatch(camera_count=self._camera_count)
        batch = self._camera.get_frame_receipts(timeout_ms=0, max_frames=limit)
        if batch.camera_count is not None:
            if batch.camera_count != self._camera_count:
                self.quiet_since = None
            self._camera_count = batch.camera_count
        self.evidence["camera_frames"] = self._camera_count
        return batch


#: Additional approach before the Tiger's own ramp. Keep 2 µm of the
#: qualified 10 µm margin for rounding, settling error and drift.
PAIR_APPROACH_LEAD_UM = 8.0


class PairSession:
    """One common stage/DAQ owner, two separate receipt and disk streams."""

    def __init__(
        self,
        backend: PhysicalPairBackend,
        specs: tuple[SweepSpec, ...],
        ring_capacity: int,
    ) -> None:
        self.backend, self.specs, self.capacity = backend, specs, ring_capacity
        self.clock = backend.clock
        self.trigger_offsets_ns = backend.delays
        self.evidence = {"return_samples": [], "host_stop_issued": False, "cameras": {}}
        self.motion = backend.motion_adapter.create_session(specs, self.evidence)
        self.motion.fixed_axes = True
        # Approach the controller's run-in point in the scan direction.
        # Keep the encoder boundary and the SCANV settling time unchanged.
        self.motion.approach_lead_um = PAIR_APPROACH_LEAD_UM
        self._waiting_for_encoder_since: float | None = None
        # Fast retrace on the loaded Tiger disturbed the fixed Y axis.
        self.motion.retrace_percent = 10.0
        self._check_cancel: Callable[[], None] = lambda: None
        self.handles = ExitStack()
        self.members: dict[FrameStream, _Member] = {}
        self.ni = None
        self.counts: dict[str, int] = {}
        self.started = self.natural = False
        self.restored = self.inhibited = self.suspended = False
        self.stage_restored = self.stopped = False
        self.quiet_since: float | None = None
        self.expected = specs[0].sweep.frame_count

    def set_cancel_check(self, check: Callable[[], None]) -> None:
        self._check_cancel = check
        self.motion.set_cancel_check(check)

    def prepare(self) -> None:
        self.backend.suspend_polling()
        self.suspended = True
        self.backend.check_stationary_axes(self.specs[0].sweep)
        adapters = self.handles.enter_context(self.backend.cameras())
        for spec, adapter in zip(self.specs, adapters):
            member = _Member(adapter, spec, self.capacity)
            self.members[spec.stream] = member
            self.evidence["cameras"][spec.stream.camera_id] = member.evidence
        self.ni = self.backend.daq.create_pair_sweep(
            PairProgram(self.backend.instrument, self.expected, self.trigger_offsets_ns)
        )
        self.motion.prepare()

    def arm_camera(self, stream: FrameStream) -> None:
        self.motion.verify_ready()
        self.members[stream].arm()

    def arm_daq(self) -> None:
        self.ni.arm()
        # Qualify an idle baseline under the same conditions as the bench
        # test. The cumulative counters must still be zero before motion.
        for _ in range(15):
            self._check_cancel()
            time.sleep(0.01)

    def arm_receiver(self, stream: FrameStream) -> None:
        member = self.members[stream]
        batch = member.poll(1)
        if batch.camera_count != 0 or batch.receipts or batch.issues:
            raise RuntimeError("Unexpected frames before encoder start")
        member.receiver = True

    def is_ready(self) -> bool:
        return (
            self.ni.armed
            and all(m.receiver and m._capture_started for m in self.members.values())
            and not any(self.ni.counts().values())
        )

    def start_scan(self) -> None:
        self.backend.check_stationary_axes(self.specs[0].sweep)
        if not self.is_ready():
            raise RuntimeError("Unexpected pre-scan encoder or camera activity")
        self._check_cancel()
        self.motion.start()
        self.started = True

    def _check_encoder_start(self, counts: dict[str, int]) -> dict[str, int]:
        """Stop early if SYNC rises during run-in and no encoder edge follows.

        The first poll after SYNC only starts a lower bound on elapsed time.
        Require a fresh counter read before aborting. The NI timestamps remain
        authoritative for validation even if polling misses the entire window.
        """
        if not counts["sync"] or counts["enc"]:
            return counts
        now = time.monotonic()
        if self._waiting_for_encoder_since is None:
            self._waiting_for_encoder_since = now
            return counts
        elapsed = now - self._waiting_for_encoder_since
        if elapsed < PAIR_SYNC_LIMIT_TICKS / 100_000:
            return counts
        fresh = self.ni.counts()
        if fresh["enc"]:
            return fresh
        self.counts = fresh
        self.evidence["counts"] = fresh
        self.evidence["sync_without_encoder_ms"] = elapsed * 1000
        raise RuntimeError(
            f"Tiger SYNC detected at least {elapsed * 1000:.1f} ms ago without "
            "a first encoder pulse. Check the X approach and ENC_INT_2 signal."
        )

    def collect_status(self, stream: FrameStream, max_frames: int) -> SweepObservation:
        member = self.members.get(stream)
        if member is None:
            return SweepObservation(
                FrameBatch(camera_count=0), 0, 0, 0, True, True, True, exposure_events=0
            )
        batch = member.poll(max_frames)
        if self.started and not self.inhibited and not self.natural:
            counts = self._check_encoder_start(self.ni.counts())
            if any(
                v > (2 if k == "sync" else self.expected) for k, v in counts.items()
            ):
                raise RuntimeError(
                    f"Unexpected extra encoder or camera edges: {counts}"
                )
            now = time.monotonic()
            retracing = self.ni.exposures_finished(counts)
            if (
                self.motion.poll_idle(
                    imaging=counts["enc"] > 0 and not retracing,
                    retracing=retracing,
                    sync_observed=counts["sync"] > 0,
                )
                and counts == self.counts
            ):
                if self.quiet_since is None:
                    self.quiet_since = now
                elif now - self.quiet_since >= 0.5:
                    self.motion.wait_until_stopped()
                    self.natural = True
                    self.ni.finish(self.evidence)
            else:
                self.quiet_since = None
            self.counts = counts
        if member._camera_count > self.expected:
            raise RuntimeError("Unexpected excess camera images")
        quiet = False
        if (
            self.inhibited
            and (self.ni is None or self.ni.closed)
            and not batch.receipts
        ):
            if member.quiet_since is None:
                member.quiet_since = time.monotonic()
            quiet = time.monotonic() - member.quiet_since >= 0.5
        name = "A" if stream == self.specs[0].stream else "B"
        return SweepObservation(
            batch,
            self.counts.get("enc", 0),
            self.counts.get(name + "t", 0),
            member._camera_count,
            self.natural or self.stopped,
            self.natural or self.inhibited,
            (self.natural and member._camera_count == self.expected) or quiet,
            exposure_events=self.counts.get(name + "x", 0),
        )

    def copy_frame(self, receipt: FrameReceipt, target: np.ndarray) -> None:
        self.members[receipt.stream]._camera.copy_frame(receipt, target)

    def inhibit_outputs(self) -> None:
        if self.ni is not None:
            self.ni.close()
        self.inhibited = True

    def stop_stage(self) -> None:
        if not self.stopped:
            self.motion.stop(
                natural=self.natural and "position_interruption" not in self.evidence
            )
            self.stopped = True
            self.evidence["natural_completion"] = self.natural

    def stop_camera(self, stream: FrameStream) -> None:
        if stream in self.members:
            self.members[stream].stop_camera()

    def restore_camera(self, stream: FrameStream) -> None:
        if stream in self.members:
            self.members[stream].restore_camera()

    def restore_daq(self) -> None:
        self.inhibit_outputs()

    def restore_stage(self) -> None:
        if (
            not self.inhibited
            or not self.stopped
            or not all(m._camera_stopped for m in self.members.values())
        ):
            raise RuntimeError("Pair stop has not been acknowledged")
        self.motion.restore()
        self.stage_restored = True

    def finalize_position(self, *, success: bool) -> None:
        if success and self.natural:
            if not (self.inhibited and self.stopped and self.stage_restored):
                raise RuntimeError(
                    "Pair return requires output inhibition and confirmed cleanup"
                )
            self.stage_restored = False
            # A return move invalidates the earlier scan-stop acknowledgment.
            # On failure recover() must verify a fresh stop before restoration.
            self.stopped = False
            try:
                self.motion.restore_pair_row()
                self.backend.check_stationary_axes(self.specs[0].sweep)
                self.motion.finalize_position(success=True)
                self.backend.check_stationary_axes(self.specs[0].sweep)
            except Exception as error:
                # The normal stop/restore sequence preceded this move. Do not
                # wait for a GUI recovery request while a motor may be busy.
                self.evidence["position_interruption"] = str(error)
                try:
                    self.stop_stage()
                    self.restore_stage()
                except Exception as cleanup:
                    self.evidence["position_cleanup_error"] = str(cleanup)
                    raise RuntimeError(
                        f"{error}. Position recovery required: {cleanup}"
                    ) from error
                raise
            self.stopped = True
            self.stage_restored = True

    def restore_polling(self) -> None:
        # Retire a session-owned secondary DCAM handle as soon as both
        # cameras are safe, even if the stage still needs explicit recovery.
        if not all(
            m._camera_stopped and m._camera_restored for m in self.members.values()
        ):
            raise RuntimeError("Pair recovery required before release")
        self.handles.close()
        if not self.stage_restored:
            raise RuntimeError("Pair recovery required before releasing the stage")
        self.motion.release()
        if self.suspended:
            self.backend.resume_polling()
            self.suspended = False
        self.restored = True
