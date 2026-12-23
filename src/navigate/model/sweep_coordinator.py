# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Opt-in worker entry point for validated, independently recoverable sweeps.

Deterministic adapters execute individual or simultaneous-camera passes.
Physical backend activation and electrical qualification remain separate work.
No ordinary model per-frame feature, DAQ restart or stage polling loop is invoked.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
from numbers import Integral
from pathlib import Path
from typing import Any, Callable, cast
from uuid import uuid4

import numpy as np

from navigate.model.features.indexed_frame_writer import IndexedFrameWriter
from navigate.model.frame_pipeline import (
    FrameDestination,
    FrameIntegrityError,
    FrameIssue,
    FrameLedger,
    FrameReconciliation,
    FrameStream,
    OwnedFramePool,
)
from navigate.model.slab_compression import MAX_PLANE_BYTES
from navigate.model.slab_preview import SlabPreviewPublisher
from navigate.model.slab_manifest import SlabManifestStore, SlabProgress, _atomic_json
from navigate.model.sweep_contract import (
    CoordinatorOptions,
    SlabRunResult,
    SweepAttemptResult,
    SweepBackend,
    SweepCapabilities,
    SweepClock,
    SweepObservation,
    SweepSpec,
    SweepWriter,
)
from navigate.model.sweep_writer import ScheduledSweepWriter, ThreadedSweepWriter
from navigate.tools.slab_geometry import SlabPlan, plan_slab, plan_sweep_groups

WriterFactory = Callable[
    [Path, SweepSpec, SweepCapabilities, CoordinatorOptions, SweepClock], SweepWriter
]


class _Cancelled(RuntimeError):
    """Internal cancellation signal, never treated as a retryable fault."""


def _save_json(path: Path, value: object) -> None:
    _atomic_json(path, value)


def _simulation_writer(
    path: Path,
    spec: SweepSpec,
    capabilities: SweepCapabilities,
    options: CoordinatorOptions,
    clock: SweepClock,
) -> SweepWriter:
    sink = IndexedFrameWriter(
        path,
        spec.stream,
        spec.destination_bounds,
        spec.sweep.view.shape,
        capabilities.dtype,
        compress_pixels=options.compress_pixels,
    )
    try:
        return ScheduledSweepWriter(
            sink, options.writer_capacity, clock, latency_ns=options.writer_latency_ns
        )
    except BaseException:
        sink.close()
        raise


def threaded_sweep_writer(
    path: Path,
    spec: SweepSpec,
    capabilities: SweepCapabilities,
    options: CoordinatorOptions,
    clock: SweepClock,
) -> SweepWriter:
    """Create the bounded disk worker used by physical acquisition."""
    sink = IndexedFrameWriter(
        path,
        spec.stream,
        spec.destination_bounds,
        spec.sweep.view.shape,
        capabilities.dtype,
        compress_pixels=options.compress_pixels,
    )
    try:
        return ThreadedSweepWriter(sink, options.writer_capacity)
    except BaseException:
        sink.close()
        raise


class SweepCoordinator:
    """Run a frozen slab on a hardware worker using bounded, explicit interfaces.

    Parameters
    ----------
    backend : SweepBackend
        Adapter with read-only preflight and no-I/O session creation.
    options : CoordinatorOptions, optional
        Resource limits, polling cadence, deadlines, and whole-sweep retry limit.
    writer_factory : callable, optional
        Creates an asynchronous owned-frame sink for each new attempt. The
        default models disk delay on the simulation clock; real physical runs
        must use a qualified backend and an actual writer worker.
    allow_physical : bool, optional
        Explicitly permit a commissioned physical backend with a disk worker.
    """

    def __init__(
        self,
        backend: SweepBackend,
        options: CoordinatorOptions | None = None,
        writer_factory: WriterFactory | None = None,
        *,
        allow_physical: bool = False,
        preview_publisher: SlabPreviewPublisher | None = None,
    ) -> None:
        if options is None:
            options = CoordinatorOptions()
        if not isinstance(options, CoordinatorOptions):
            raise TypeError("options must be CoordinatorOptions")
        if type(allow_physical) is not bool:
            raise TypeError("Physical execution permission must be boolean")
        if allow_physical and writer_factory is None:
            raise ValueError("Physical execution requires an explicit disk worker")
        self.preview_publisher = preview_publisher
        self.allow_physical = allow_physical
        self.backend = backend
        self.options = options
        self.writer_factory = writer_factory or _simulation_writer
        self._running = False
        self._journal: SlabManifestStore | None = None

    def preflight(self, plan: SlabPlan) -> tuple[SweepCapabilities, ...]:
        """Validate the entire immutable plan and all views before moving anything."""
        if not isinstance(plan, SlabPlan) or not plan.sweeps:
            raise ValueError("A nonempty immutable slab plan is required")
        if (
            plan.view_timings
            and self.allow_physical
            and not getattr(self.backend, "physical_interleaved", False)
        ):
            raise ValueError("Per-view encoder timing is qualified for simulation only")
        if (
            plan_slab(
                plan.calibration,
                plan.request,
                view_timings=dict(plan.view_timings) or None,
            )
            != plan
        ):
            raise ValueError("Slab plan differs from its validated calibration/request")
        period_ns = round(1_000_000_000 / plan.sampling.frame_rate_hz)
        if period_ns < 1:
            raise ValueError("Frame rate exceeds integer-nanosecond timing precision")
        self.backend.preflight(plan)
        capabilities = []
        for sweep in plan.sweeps:
            caps = self.backend.describe(sweep)
            if not isinstance(caps, SweepCapabilities):
                raise TypeError("Backend must return explicit sweep capabilities")
            if not caps.simulation and not self.allow_physical:
                raise ValueError("Physical sweep execution is not qualified")
            if (
                not caps.stable_copy
                or plan.request.timing_mode not in caps.timing_modes
            ):
                raise ValueError("Camera ownership or sweep timing mode is unsupported")
            dtype = np.dtype(caps.dtype)
            if dtype.itemsize != sweep.view.bytes_per_pixel:
                raise ValueError("Camera dtype disagrees with the frozen view format")
            pixels = int(sweep.view.shape[0]) * int(sweep.view.shape[1])
            if (
                self.options.compress_pixels
                and pixels * dtype.itemsize > MAX_PLANE_BYTES
            ):
                raise ValueError("Frame exceeds the compressed decode limit")
            buffers = self.options.ring_capacity + self.options.pool_capacity
            if pixels * dtype.itemsize * buffers > self.options.max_buffer_bytes:
                raise ValueError("Camera and staging buffers exceed the memory budget")
            capabilities.append(caps)
        # Native rows reuse the one camera ring and staging pool budget checked
        # above. Simultaneous cameras below still need independent allocations.
        for indices in plan_sweep_groups(plan):
            if len(indices) == 1:
                continue
            if not callable(getattr(self.backend, "create_group_session", None)):
                # A valid single-camera backend can lack this optional capability.
                raise ValueError(  # noqa: TRY004 - unsupported optional capability
                    "Backend does not support simultaneous camera groups"
                )
            if len({capabilities[index].camera_id for index in indices}) != len(
                indices
            ):
                raise ValueError(
                    "Simultaneous views require distinct camera identities"
                )
            owned_bytes = sum(
                int(plan.sweeps[index].view.shape[0])
                * int(plan.sweeps[index].view.shape[1])
                * np.dtype(capabilities[index].dtype).itemsize
                * (self.options.ring_capacity + self.options.pool_capacity)
                for index in indices
            )
            if owned_bytes > self.options.max_buffer_bytes:
                raise ValueError(
                    "Combined camera group buffers exceed the memory budget"
                )
        return tuple(capabilities)

    def run_slab(
        self,
        plan: SlabPlan,
        output_directory: str | Path,
        acquisition_id: str,
        *,
        cancelled: Callable[[], bool] | None = None,
        progress: Callable[[SlabProgress], None] | None = None,
        requested_context: Mapping[str, Any] | None = None,
        confirmed_context: Mapping[str, Any] | None = None,
        resume: bool = False,
    ) -> SlabRunResult:
        """Acquire ordered rows/heights, retrying only fully cleaned-up attempts.

        Preflight errors raise without motion or output creation. Runtime faults
        return incomplete results and retain partial attempts. Output must be a
        new directory unless resume is explicitly requested. Resume checks the
        full plan/settings identity, metadata hashes and saved frame structure;
        unresolved cleanup prevents resume. Cancellation is checked at every
        lifecycle boundary and bounded poll; it never triggers automatic retry.
        Progress callbacks are advisory worker notifications, never hardware
        control, and callback failures do not interrupt independent cleanup.
        """
        if self._running:
            raise RuntimeError("Coordinator is already running")
        self._running = True
        try:
            if progress is not None and not callable(progress):
                raise TypeError("progress must be callable")
            return self._run_slab(
                plan,
                Path(output_directory).resolve(),
                acquisition_id,
                cancelled,
                progress,
                requested_context,
                confirmed_context,
                resume,
            )
        finally:
            try:
                if self._journal is not None:
                    self._journal.close()
            finally:
                self._journal = None
                self._running = False

    def _run_slab(
        self,
        plan: SlabPlan,
        root: Path,
        acquisition_id: str,
        cancelled: Callable[[], bool] | None,
        progress: Callable[[SlabProgress], None] | None,
        requested_context: Mapping[str, Any] | None,
        confirmed_context: Mapping[str, Any] | None,
        resume: bool,
    ) -> SlabRunResult:
        # Validate identities without letting identifiers become filesystem paths.
        FrameStream(acquisition_id, "preflight", 0, "preflight")
        capabilities = self.preflight(plan)
        journal = SlabManifestStore.create_or_resume(
            root,
            plan,
            self.options,
            acquisition_id,
            capabilities,
            requested_context=requested_context,
            confirmed_context=confirmed_context,
            resume=resume,
            allow_paired_resume=self.allow_physical
            and getattr(self.backend, "physical_interleaved", False),
        )
        self._journal = journal
        positions = tuple(dict.fromkeys(s.position_key for s in plan.sweeps))
        channels = plan.request.channels
        attempts = [
            item.result for item in journal.manifest.attempts if item.result is not None
        ]
        was_cancelled = False
        groups = (
            self.backend.execution_groups(plan)
            if getattr(self.backend, "native_raster", False)
            else plan_sweep_groups(plan)
        )
        completed_frames = sum(
            plan.sweeps[i].frame_count
            for i in {
                a.sweep_index for a in journal.manifest.attempts if a.execution_complete
            }
        )
        for indices in groups:
            if cancelled is not None and cancelled():
                was_cancelled = True
                break
            history = [
                item
                for item in journal.manifest.attempts
                if item.sweep_index in indices
            ]
            completed_indices = {
                item.sweep_index for item in history if item.execution_complete
            }
            if completed_indices and completed_indices != set(indices):
                raise ValueError("Shared-camera group has inconsistent completion")
            if completed_indices:
                continue
            first_attempt = (
                max((item.stream.attempt_id for item in history), default=-1) + 1
            )
            results: tuple[SweepAttemptResult, ...] = ()
            for attempt_id in range(
                first_attempt, first_attempt + self.options.max_attempts
            ):
                specs = tuple(
                    SweepSpec(
                        plan.sweeps[index],
                        FrameStream(
                            acquisition_id,
                            str(plan.sweeps[index].sweep_id),
                            attempt_id,
                            capabilities[index].camera_id,
                        ),
                        plan.request.timing_mode,
                        round(1_000_000_000 / plan.sampling.frame_rate_hz),
                        positions.index(plan.sweeps[index].position_key),
                        channels.index(plan.sweeps[index].channel),
                        (
                            len(positions),
                            len(channels),
                            1,
                            plan.sweeps[index].frame_count,
                        ),
                    )
                    for index in indices
                )
                # A single selected arm still needs the installed Quest
                # backend's trigger owner and inactive-path monitors.
                use_group = len(indices) > 1 or (
                    self.allow_physical and bool(plan.view_timings)
                )
                if not use_group:
                    index, spec = indices[0], specs[0]
                    path = journal.begin(index, spec)
                    results = (
                        self._attempt(
                            spec,
                            capabilities[index],
                            path,
                            cancelled,
                            progress=progress,
                            sweep_index=index,
                            total_sweeps=len(plan.sweeps),
                        ),
                    )
                else:
                    from navigate.model.multiview_sweep import (
                        MultiViewBackend,
                        run_group_attempt,
                    )

                    paths = journal.begin_group(tuple(zip(indices, specs)))
                    results = run_group_attempt(
                        cast(MultiViewBackend, cast(object, self.backend)),
                        specs,
                        tuple(capabilities[index] for index in indices),
                        paths,
                        self.options,
                        self.writer_factory,
                        cancelled=cancelled,
                        progress=progress,
                        sweep_indices=indices,
                        completed_frames=completed_frames,
                        total_sweeps=len(plan.sweeps),
                        native_raster=getattr(self.backend, "native_raster", False),
                        physical_pair=self.allow_physical and bool(plan.view_timings),
                        preview_publisher=self.preview_publisher,
                    )
                try:
                    if not use_group:
                        journal.finish_attempt(results[0])
                    else:
                        journal.finish_group(results)
                except Exception as exc:  # noqa: BLE001
                    # Do not proceed without durable attempt history.
                    results = tuple(
                        replace(
                            result,
                            status="failed",
                            error=result.error or str(exc),
                            cleanup_errors=(
                                *result.cleanup_errors,
                                f"manifest checkpoint: {exc}",
                            ),
                        )
                        for result in results
                    )
                attempts.extend(results)
                for index, spec, result in zip(indices, specs, results):
                    if progress is not None:
                        report = result.reconciliation
                        try:
                            progress(
                                SlabProgress(
                                    acquisition_id,
                                    spec.stream.sweep_id,
                                    attempt_id,
                                    spec.sweep.height_index,
                                    spec.sweep.row_index,
                                    index,
                                    len(plan.sweeps),
                                    report.received_frames if report else 0,
                                    report.written_frames if report else 0,
                                    spec.sweep.frame_count,
                                    result.status,
                                )
                            )
                        except Exception:  # noqa: BLE001, S110 - advisory observer
                            pass
                was_cancelled = any(result.status == "cancelled" for result in results)
                if (
                    all(result.complete for result in results)
                    or was_cancelled
                    or any(result.cleanup_errors for result in results)
                ):
                    break
            if not results or not all(result.complete for result in results):
                break
            completed_frames += sum(spec.sweep.frame_count for spec in specs)
        result = SlabRunResult(tuple(attempts), len(plan.sweeps), was_cancelled)
        journal.finish_run(cancelled=was_cancelled)
        telemetry = {}
        if (
            self.allow_physical
            and getattr(self.backend, "physical_interleaved", False)
            and self.backend.sessions
        ):
            # Archive the session under the writer lease. A resumed job
            # replaces the latest summary, never the earlier timing traces.
            archive = f"hardware-evidence-{uuid4().hex}.json"
            _save_json(root / archive, self.backend.confirmed_context())
            telemetry["hardware_evidence_file"] = archive
        summary = getattr(self.backend, "stage_transition_summary", None)
        if getattr(self.backend, "retain_stage_position", False) and callable(summary):
            telemetry["stage_transitions"] = summary()
        _save_json(
            root / "run_result.json",
            {
                "schema_version": 1,
                "acquisition_id": acquisition_id,
                "calibration_id": plan.calibration.calibration_id,
                "complete": result.complete,
                **asdict(result),
                **telemetry,
            },
        )
        return result

    def _attempt(
        self,
        spec: SweepSpec,
        caps: SweepCapabilities,
        path: Path,
        cancelled: Callable[[], bool] | None,
        *,
        progress: Callable[[SlabProgress], None] | None = None,
        sweep_index: int = 0,
        total_sweeps: int = 1,
    ) -> SweepAttemptResult:
        options = self.options
        ledger = FrameLedger(
            spec.stream,
            spec.sweep.frame_count,
            expected_position_events=spec.sweep.frame_count,
            expected_exposure_events=(
                spec.sweep.frame_count if caps.exposure_feedback_required else None
            ),
        )
        pool = OwnedFramePool(options.pool_capacity, spec.sweep.view.shape, caps.dtype)
        session = None
        writer = None
        observation: SweepObservation | None = None
        started_ns = finished_ns = 0
        last_clock_ns = 0
        error = None
        was_cancelled = False
        cleanup_errors: list[str] = []
        reconciliation: FrameReconciliation | None = None
        received_frames = saved_frames = 0

        def report_progress(status: str) -> None:
            if progress is None:
                return
            try:
                progress(
                    SlabProgress(
                        spec.stream.acquisition_id,
                        spec.stream.sweep_id,
                        spec.stream.attempt_id,
                        spec.sweep.height_index,
                        spec.sweep.row_index,
                        sweep_index,
                        total_sweeps,
                        received_frames,
                        saved_frames,
                        spec.sweep.frame_count,
                        status,
                    )
                )
            except Exception:  # noqa: BLE001, S110 - advisory observer
                pass

        def check_cancel() -> None:
            if cancelled is not None and cancelled():
                raise _Cancelled("Acquisition cancelled")

        def clock_now() -> int:
            nonlocal last_clock_ns
            assert session is not None
            value = session.clock.now_ns
            if (
                isinstance(value, bool)
                or not isinstance(value, Integral)
                or value < last_clock_ns
            ):
                raise ValueError(
                    "Sweep clock must report monotonic integer nanoseconds"
                )
            last_clock_ns = int(value)
            return last_clock_ns

        def collect_writes() -> None:
            nonlocal saved_frames
            if writer is None:
                return
            progress = writer.poll()
            for issue in progress.issues:
                ledger.report_issue(issue)
            for record in progress.records:
                ledger.mark_written(record)
                saved_frames += 1

        def collect() -> SweepObservation:
            nonlocal observation, received_frames
            assert session is not None and writer is not None
            collect_writes()
            batch_limit = max(
                1,
                min(
                    options.max_batch_frames,
                    pool.capacity - pool.outstanding,
                    options.writer_capacity - writer.pending,
                ),
            )
            status = session.collect_status(batch_limit)
            if not isinstance(status, SweepObservation):
                raise TypeError("Backend must return a SweepObservation")
            # Preserve observed counters even when receipt validation fails.
            observation = status
            if len(status.batch.receipts) > batch_limit:
                raise FrameIntegrityError("Backend exceeded its bounded receipt batch")
            active_session = session
            receipts = ledger.receive(status.batch)
            received_frames += len(receipts)
            for receipt in receipts:
                # Device polling and image copies can outlast a disk write.
                # Retire those acknowledgments before reserving another lease.
                collect_writes()
                ordinal = receipt.camera_sequence
                record = ledger.record(
                    receipt,
                    FrameDestination(
                        spec.position_index, spec.channel_index, 0, ordinal
                    ),
                    height_index=spec.sweep.height_index,
                    row_index=spec.sweep.row_index,
                    segment_index=spec.sweep.segment_index,
                    view_id=spec.sweep.view.view_id,
                    channel_id=spec.sweep.channel,
                    planned_position_um=spec.sweep.image_center(ordinal),
                    timing_quality="camera_order_unverified",
                )
                frame = pool.capture(
                    record,
                    lambda target, item=receipt: active_session.copy_frame(
                        item, target
                    ),
                )
                if self.preview_publisher is not None:
                    self.preview_publisher.offer(frame, spec)
                try:
                    writer.submit(frame)
                except BaseException:
                    if frame.active:
                        frame.release()
                    raise
            collect_writes()
            report_progress("running")
            return status

        def cleanup(name: str) -> None:
            if session is None:
                return
            try:
                getattr(session, name)()
            except Exception as exc:  # noqa: BLE001 - attempt every independent cleanup
                detail = f"{name}: {exc}"
                cleanup_errors.append(detail)
                ledger.report_issue(FrameIssue("cleanup_failed", detail))

        try:
            report_progress("preparing")
            check_cancel()
            session = self.backend.create_session(spec, options.ring_capacity)
            bind_cancel = getattr(session, "set_cancel_check", None)
            if callable(bind_cancel):
                bind_cancel(check_cancel)
            started_ns = clock_now()
            writer = self.writer_factory(path, spec, caps, options, session.clock)
            _save_json(
                path / "sweep.json",
                {
                    "schema_version": 1,
                    "spec": asdict(spec),
                    "capabilities": asdict(caps),
                    "options": asdict(options),
                },
            )
            # Cleanup is registered before the first potentially partial mutation.
            for operation in (
                session.prepare,
                session.arm_camera,
                session.arm_daq,
                session.arm_receiver,
            ):
                check_cancel()
                operation()
                check_cancel()
            if session.is_ready() is not True:
                raise RuntimeError("Camera, DAQ, counters, or receiver are not ready")
            check_cancel()
            session.start_scan()
            deadline = clock_now() + options.sweep_timeout_ns
            drain_deadline = None
            while True:
                check_cancel()
                observation = collect()
                if ledger.issues:
                    raise FrameIntegrityError("Sweep reported an integrity fault")
                if observation.motion_done and observation.daq_done:
                    if drain_deadline is None:
                        drain_deadline = clock_now() + options.drain_timeout_ns
                    if (
                        observation.camera_done
                        and not observation.batch.receipts
                        and writer.pending == 0
                    ):
                        break
                    if observation.camera_done and observation.batch.receipts:
                        # A completed camera can still have several bounded
                        # batches buffered; draining them requires no new time.
                        continue
                limit = (
                    deadline
                    if drain_deadline is None
                    else min(deadline, drain_deadline)
                )
                if clock_now() >= limit:
                    raise TimeoutError("Sweep or final-frame drain deadline expired")
                before = clock_now()
                session.clock.advance_to(min(limit, before + options.poll_interval_ns))
                if clock_now() <= before:
                    raise RuntimeError("Sweep clock failed to advance")
        except Exception as exc:  # noqa: BLE001 - retain partial data on runtime faults
            error = str(exc)
            was_cancelled = isinstance(exc, _Cancelled)
            ledger.report_issue(
                FrameIssue(
                    "cancelled" if was_cancelled else "sweep_failed",
                    error or type(exc).__name__,
                )
            )
        finally:
            report_progress("draining")
            # Always inhibit first. Failures never skip the other cleanup owners.
            cleanup("inhibit_outputs")
            cleanup("stop_stage")
            if session is not None and writer is not None and error is not None:
                camera_failed = False
                try:
                    deadline = clock_now() + options.drain_timeout_ns
                    while True:
                        try:
                            collect_writes()
                        except Exception as exc:  # noqa: BLE001
                            ledger.report_issue(
                                FrameIssue(
                                    "writer_drain_failed",
                                    str(exc) or type(exc).__name__,
                                )
                            )
                        if not camera_failed:
                            try:
                                observation = collect()
                            except Exception as exc:  # noqa: BLE001
                                camera_failed = True
                                ledger.report_issue(
                                    FrameIssue(
                                        "camera_drain_failed",
                                        str(exc) or type(exc).__name__,
                                    )
                                )
                        camera_drained = camera_failed or (
                            observation is not None
                            and observation.camera_done
                            and not observation.batch.receipts
                        )
                        if camera_drained and writer.pending == 0:
                            break
                        if (
                            not camera_failed
                            and observation is not None
                            and observation.camera_done
                            and observation.batch.receipts
                        ):
                            continue
                        if clock_now() >= deadline:
                            raise TimeoutError("Abort drain deadline expired")
                        before = clock_now()
                        session.clock.advance_to(
                            min(deadline, before + options.poll_interval_ns)
                        )
                        if clock_now() <= before:
                            raise RuntimeError("Sweep clock failed during abort drain")
                except Exception as exc:  # noqa: BLE001
                    ledger.report_issue(
                        FrameIssue("drain_failed", str(exc) or type(exc).__name__)
                    )
            for name in (
                "stop_camera",
                "restore_camera",
                "restore_daq",
                "restore_stage",
            ):
                cleanup(name)
            if writer is not None:
                try:
                    collect_writes()
                    counts = observation
                    reconciliation = ledger.reconcile(
                        position_events=counts.position_events if counts else None,
                        frame_launches=counts.frame_launches if counts else None,
                        camera_frames=counts.camera_frames if counts else None,
                        exposure_events=counts.exposure_events if counts else None,
                    )
                    if writer.pending or pool.outstanding:
                        raise RuntimeError(
                            "Cannot checkpoint outstanding image ownership"
                        )
                    token = writer.checkpoint(
                        reconciliation, outstanding_leases=pool.outstanding
                    )
                    reconciliation = ledger.checkpoint(
                        token, outstanding_leases=pool.outstanding
                    )
                except Exception as exc:  # noqa: BLE001
                    error = error or f"Writer finalization failed: {exc}"
                    ledger.report_issue(
                        FrameIssue("checkpoint_failed", str(exc) or type(exc).__name__)
                    )
                try:
                    if writer.close(options.writer_close_timeout_s) is not True:
                        raise TimeoutError(
                            "Writer still owns an active image after close timeout"
                        )
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(f"writer.close: {exc}")
                    ledger.report_issue(
                        FrameIssue("cleanup_failed", cleanup_errors[-1])
                    )
            if session is not None:
                finalize = getattr(session, "finalize_position", None)
                if callable(finalize):
                    try:
                        finalize(
                            success=(
                                error is None
                                and not cleanup_errors
                                and reconciliation is not None
                                and reconciliation.complete
                                and not ledger.issues
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        cleanup_errors.append(f"finalize_position: {exc}")
                        ledger.report_issue(
                            FrameIssue("cleanup_failed", cleanup_errors[-1])
                        )
            # Keep device/polling ownership until the writer has relinquished all
            # frames and any verified final return has finished.
            cleanup("restore_polling")
            if session is not None:
                try:
                    finished_ns = clock_now()
                except Exception as exc:  # noqa: BLE001
                    finished_ns = last_clock_ns
                    cleanup_errors.append(f"clock: {exc}")
                    ledger.report_issue(
                        FrameIssue("cleanup_failed", cleanup_errors[-1])
                    )

        if reconciliation is not None and ledger.issues != reconciliation.issues:
            reconciliation = replace(
                reconciliation, issues=ledger.issues, checkpointed=False
            )
        status = (
            "cancelled"
            if was_cancelled
            else (
                "complete"
                if error is None
                and not cleanup_errors
                and reconciliation is not None
                and reconciliation.complete
                else "failed"
            )
        )
        result = SweepAttemptResult(
            spec.stream,
            str(path),
            status,
            reconciliation,
            error,
            tuple(cleanup_errors),
            started_ns,
            finished_ns,
        )
        try:
            path.mkdir(parents=True, exist_ok=True)
            _save_json(
                path / "attempt_result.json",
                {"schema_version": 1, "complete": result.complete, **asdict(result)},
            )
        except Exception as exc:  # noqa: BLE001
            result = replace(
                result,
                status="failed",
                error=error or str(exc),
                cleanup_errors=(*result.cleanup_errors, f"result metadata: {exc}"),
            )
        report_progress("checkpointing" if result.complete else result.status)
        return result
