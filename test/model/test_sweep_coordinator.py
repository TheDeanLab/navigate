"""Lifecycle and recovery boundaries for hardware-agnostic slab coordination."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from navigate.model.slab_manifest import load_slab_manifest
from navigate.model.sweep_contract import CoordinatorOptions, SweepCapabilities
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.sweep_writer import ScheduledSweepWriter
from navigate.model.synthetic_sweep import (
    SyntheticSweepBackend,
    SyntheticSweepConfig,
    VirtualClock,
)
from navigate.tools.slab_geometry import plan_slab
from test.model.test_synthetic_slab_acquisition import make_slab

CLEANUP_METHODS = (
    "inhibit_outputs",
    "stop_stage",
    "stop_camera",
    "restore_camera",
    "restore_daq",
    "restore_stage",
    "restore_polling",
)


def test_full_manifest_and_pending_stream_exist_before_prepare_or_motion(tmp_path):
    plan = make_slab()
    root = tmp_path / "durable"
    backend = SyntheticSweepBackend()
    create = backend.create_session
    checked = []

    def checked_create(spec, ring_capacity):
        saved = load_slab_manifest(root)
        assert saved.plan == plan
        assert saved.requested_context == {"camera": {"exposure_ns": 1_000_000}}
        assert saved.confirmed_context == {"simulation": True}
        assert saved.attempts[-1].stream == spec.stream
        assert saved.attempts[-1].result is None
        checked.append(True)
        return create(spec, ring_capacity)

    backend.create_session = checked_create
    result = SweepCoordinator(backend).run_slab(
        plan,
        root,
        "durable",
        requested_context={"camera": {"exposure_ns": 1_000_000}},
        confirmed_context={"simulation": True},
    )
    assert result.complete and checked == [True]


def test_progress_reports_height_row_and_received_saved_counts_after_durable_checkpoint(
    tmp_path,
):
    plan = make_slab(multi=True)
    root = tmp_path / "progress"
    observations = []
    durable_completions = []

    def progress(value):
        observations.append(value)
        if value.status == "complete":
            saved = load_slab_manifest(root)
            durable_completions.append(saved.attempts[-1].execution_complete)

    result = SweepCoordinator(SyntheticSweepBackend()).run_slab(
        plan, root, "progress", progress=progress
    )
    assert result.complete
    completed = [value for value in observations if value.status == "complete"]
    assert len(completed) == len(plan.sweeps)
    assert durable_completions == [True] * len(plan.sweeps)
    for value, sweep in zip(completed, plan.sweeps):
        assert value.height_index == sweep.height_index
        assert value.row_index == sweep.row_index
        assert value.sweep_id == str(sweep.sweep_id)
        assert value.received_frames == value.saved_frames == sweep.frame_count
        assert value.to_dict()["total_sweeps"] == len(plan.sweeps)
    for value in observations:
        assert value.saved_frames <= value.received_frames <= value.expected_frames


def test_progress_observer_failure_does_not_interrupt_cleanup_or_completion(tmp_path):
    def disconnected(_value):
        raise BrokenPipeError("UI disconnected")

    backend = SyntheticSweepBackend()
    result = SweepCoordinator(backend).run_slab(
        make_slab(), tmp_path / "no-observer", "observer", progress=disconnected
    )
    assert result.complete
    for name in CLEANUP_METHODS:
        assert any(event[1] == name for event in backend.trace)


class PreflightOnlyBackend:
    """Expose static capabilities and fail if preflight accidentally starts work."""

    def __init__(self, capability):
        self.capability = capability
        self.described = []
        self.sessions = []

    def preflight(self, plan):
        return None

    def describe(self, sweep):
        self.described.append(sweep.view.view_id)
        return self.capability(sweep)

    def create_session(self, spec, ring_capacity):
        self.sessions.append(spec)
        pytest.fail("Preflight failure must not reserve or prepare an attempt")


@pytest.mark.parametrize("fault", ["unstable_copy", "physical", "timing_mode", "dtype"])
def test_unsupported_resources_fail_before_output_creation_or_motion(tmp_path, fault):
    capability = SweepCapabilities("camera", "uint16")
    if fault == "unstable_copy":
        capability = replace(capability, stable_copy=False)
    elif fault == "physical":
        capability = replace(capability, simulation=False)
    elif fault == "timing_mode":
        capability = replace(capability, timing_modes=("cyclic",))
    else:
        capability = replace(capability, dtype="uint8")
    backend = PreflightOnlyBackend(lambda sweep: capability)
    output = tmp_path / "invalid"
    with pytest.raises((ValueError, RuntimeError)):
        SweepCoordinator(backend).run_slab(make_slab(), output, "preflight")
    assert backend.sessions == []
    assert not output.exists()


def test_preflight_checks_later_views_before_starting_the_first_sweep(tmp_path):
    original = make_slab()
    left = original.calibration.views[0]
    calibration = replace(
        original.calibration, views=(left, replace(left, view_id="right"))
    )
    plan = plan_slab(calibration, replace(original.request, spacing_view="left"))
    backend = PreflightOnlyBackend(
        lambda sweep: SweepCapabilities(
            sweep.view.view_id, "uint16", stable_copy=sweep.view.view_id != "right"
        )
    )
    with pytest.raises((ValueError, RuntimeError)):
        SweepCoordinator(backend).run_slab(plan, tmp_path / "views", "views")
    assert set(backend.described) == {"left", "right"}
    assert backend.sessions == []
    assert not (tmp_path / "views").exists()


def test_stale_replaced_sweep_is_rejected_before_motion(tmp_path):
    plan = make_slab()
    stale = replace(plan, sweeps=(replace(plan.sweeps[0], frame_count=99),))
    backend = PreflightOnlyBackend(lambda sweep: SweepCapabilities("camera", "uint16"))
    with pytest.raises(ValueError):
        SweepCoordinator(backend).run_slab(stale, tmp_path / "stale", "stale")
    assert backend.sessions == []
    assert not (tmp_path / "stale").exists()


def test_existing_attempt_paths_fail_preflight_without_new_motion(tmp_path):
    plan = make_slab()
    output = tmp_path / "existing"
    first = SweepCoordinator(SyntheticSweepBackend()).run_slab(plan, output, "same-id")
    assert first.complete
    backend = SyntheticSweepBackend()
    with pytest.raises((ValueError, RuntimeError, FileExistsError)):
        SweepCoordinator(backend).run_slab(plan, output, "same-id")
    assert not backend.sessions
    assert not any(event == "prepare" for _, event, _ in backend.trace)


def test_every_receiver_is_armed_and_ready_before_fast_motion(tmp_path):
    backend = SyntheticSweepBackend()
    result = SweepCoordinator(backend).run_slab(
        make_slab(), tmp_path / "ready", "ready"
    )
    assert result.complete
    events = [event for _, event, _ in backend.trace]
    start = events.index("start_scan")
    for event in ("prepare", "arm_camera", "arm_daq", "arm_receiver", "is_ready"):
        assert events.index(event) < start
    for event in ("prepare", "arm_camera", "arm_daq", "arm_receiver", "start_scan"):
        assert events.count(event) == 1


@pytest.mark.parametrize(
    "method",
    [
        "prepare",
        "arm_camera",
        "arm_daq",
        "arm_receiver",
        "start_scan",
        "collect_status",
        "copy_frame",
    ],
)
def test_partial_attempt_failure_attempts_all_cleanup_operations(tmp_path, method):
    backend = SyntheticSweepBackend(SyntheticSweepConfig(fail_methods=(method,)))
    result = SweepCoordinator(backend).run_slab(
        make_slab(), tmp_path / method, "failure"
    )
    assert not result.complete
    assert len(result.attempts) == 1
    assert result.attempts[0].error
    events = [event for _, event, _ in backend.trace]
    for cleanup in CLEANUP_METHODS:
        assert cleanup in events
    assert events.index("inhibit_outputs") < events.index("stop_stage")


def test_cleanup_failure_prevents_retry_and_motion_to_the_next_row(tmp_path):
    backend = SyntheticSweepBackend(
        SyntheticSweepConfig(fail_methods=("restore_stage",))
    )
    result = SweepCoordinator(backend, CoordinatorOptions(max_attempts=3)).run_slab(
        make_slab(multi=True), tmp_path / "cleanup", "cleanup"
    )
    assert not result.complete
    assert len(result.attempts) == len(backend.sessions) == 1
    assert result.attempts[0].cleanup_errors
    events = [event for _, event, _ in backend.trace]
    assert "restore_polling" in events
    assert events.count("prepare") == 1


@pytest.mark.parametrize(
    "event",
    ["prepare", "arm_camera", "arm_daq", "arm_receiver", "is_ready", "frame_complete"],
)
def test_cancellation_never_retries_and_cleans_partially_prepared_devices(
    tmp_path, event
):
    backend = SyntheticSweepBackend()

    def cancelled():
        return any(name == event for _, name, _ in backend.trace)

    result = SweepCoordinator(backend, CoordinatorOptions(max_attempts=3)).run_slab(
        make_slab(multi=True), tmp_path / event, "cancelled", cancelled=cancelled
    )
    assert result.cancelled and not result.complete
    assert len(result.attempts) == len(backend.sessions) == 1
    assert result.attempts[0].status == "cancelled"
    events = [name for _, name, _ in backend.trace]
    for cleanup in CLEANUP_METHODS:
        assert cleanup in events
    if event != "frame_complete":
        assert "start_scan" not in events


def test_cancelled_before_preparation_causes_no_motion(tmp_path):
    backend = SyntheticSweepBackend()
    result = SweepCoordinator(backend).run_slab(
        make_slab(), tmp_path / "cancelled", "cancelled", cancelled=lambda: True
    )
    assert result.cancelled and not result.complete
    assert not any(event in ("prepare", "start_scan") for _, event, _ in backend.trace)


@pytest.mark.parametrize("fault", ["missing_start", "hang_motion"])
def test_missing_start_or_motion_end_has_a_bounded_virtual_deadline(tmp_path, fault):
    config = replace(SyntheticSweepConfig(), **{fault: True})
    backend = SyntheticSweepBackend(config)
    options = CoordinatorOptions(
        sweep_timeout_ns=500_000_000,
        drain_timeout_ns=100_000_000,
        poll_interval_ns=1_000_000,
    )
    result = SweepCoordinator(backend, options).run_slab(
        make_slab(
            multi=True, timing_mode="cyclic" if fault == "missing_start" else "encoder"
        ),
        tmp_path / fault,
        fault,
    )
    assert not result.complete
    assert len(result.attempts) == len(backend.sessions) == 1
    attempt = result.attempts[0]
    assert attempt.finished_ns - attempt.started_ns <= (
        options.sweep_timeout_ns + options.drain_timeout_ns + options.poll_interval_ns
    )
    assert attempt.error
    assert "inhibit_outputs" in [event for _, event, _ in backend.trace]


def test_next_row_waits_for_motion_end_and_final_camera_readout(tmp_path):
    backend = SyntheticSweepBackend(SyntheticSweepConfig(readout_ns=30_000_000))
    plan = make_slab(multi=True)
    result = SweepCoordinator(backend).run_slab(plan, tmp_path / "drain", "drain")
    assert result.complete
    for previous, following in zip(result.attempts, result.attempts[1:]):
        previous_events = [
            (time, event)
            for time, event, sweep_id in backend.trace
            if str(sweep_id) == previous.stream.sweep_id
        ]
        next_prepared = min(
            time
            for time, event, sweep_id in backend.trace
            if str(sweep_id) == following.stream.sweep_id and event == "prepare"
        )
        assert next_prepared >= max(
            time
            for time, event in previous_events
            if event in ("frame_complete", "motion_done")
        )


def test_coordinator_does_not_use_legacy_camera_slot_polling(tmp_path, monkeypatch):
    from navigate.model.devices.camera.synthetic import SyntheticCamera

    def forbidden(*args, **kwargs):
        pytest.fail("Continuous acquisition entered legacy per-frame polling")

    monkeypatch.setattr(SyntheticCamera, "get_new_frame", forbidden)
    result = SweepCoordinator(SyntheticSweepBackend()).run_slab(
        make_slab(), tmp_path / "no-legacy", "no-legacy"
    )
    assert result.complete


def test_camera_poll_failure_still_drains_previously_owned_writer_jobs(tmp_path):
    from test.model.test_synthetic_slab_acquisition import read_attempt

    class CameraPollFailureBackend(SyntheticSweepBackend):
        def create_session(self, spec, ring_capacity):
            session = super().create_session(spec, ring_capacity)
            original = session.collect_status
            delivered_first_batch = False
            failed = False

            def collect(max_frames):
                nonlocal delivered_first_batch, failed
                if failed:
                    raise RuntimeError("Camera transport failed permanently")
                observation = original(max_frames)
                if observation.batch.receipts:
                    if delivered_first_batch:
                        failed = True
                        raise RuntimeError("Camera transport failed permanently")
                    delivered_first_batch = True
                return observation

            session.collect_status = collect
            return session

    backend = CameraPollFailureBackend()
    options = CoordinatorOptions(
        ring_capacity=4,
        pool_capacity=4,
        writer_capacity=4,
        writer_latency_ns=300_000_000,
        sweep_timeout_ns=500_000_000,
        drain_timeout_ns=500_000_000,
    )
    result = SweepCoordinator(backend, options).run_slab(
        make_slab(), tmp_path / "camera-failure", "camera-failure"
    )
    assert not result.complete
    attempt = result.attempts[0]
    assert "Camera transport failed" in attempt.error
    assert not attempt.cleanup_errors
    assert attempt.reconciliation.written_frames == 1
    entries, checkpoint = read_attempt(attempt)
    assert len(entries) == 1 and entries[0][0]["frame_ordinal"] == 0
    assert not checkpoint["complete"]


def test_writes_completed_during_camera_poll_are_retired_before_next_copy(tmp_path):
    """A slow device poll must not leave completed writes occupying the pool."""

    class PollingBackend(SyntheticSweepBackend):
        def create_session(self, spec, ring_capacity):
            session = super().create_session(spec, ring_capacity)
            collect = session.collect_status

            def delayed_poll(max_frames):
                session.clock.advance_to(session.clock.now_ns + 2 * spec.period_ns)
                return collect(max_frames)

            session.collect_status = delayed_poll
            return session

    plan = make_slab()
    options = CoordinatorOptions(
        ring_capacity=16,
        pool_capacity=2,
        writer_capacity=2,
        max_batch_frames=2,
        writer_latency_ns=50_000_000,
    )
    result = SweepCoordinator(PollingBackend(), options).run_slab(
        plan, tmp_path / "completed-acks", "completed-acks"
    )
    assert result.complete, result.attempts[0].error
    assert (
        result.attempts[0].reconciliation.written_frames == plan.sweeps[0].frame_count
    )


@pytest.mark.parametrize("readiness", [False, "ready", 1])
def test_only_explicit_readiness_allows_scan_start(tmp_path, readiness):
    class NotReadyBackend(SyntheticSweepBackend):
        def create_session(self, spec, ring_capacity):
            session = super().create_session(spec, ring_capacity)
            original = session.is_ready

            def not_ready():
                assert original()
                return readiness

            session.is_ready = not_ready
            return session

    backend = NotReadyBackend()
    result = SweepCoordinator(backend).run_slab(
        make_slab(), tmp_path / "not-ready", "not-ready"
    )
    assert not result.complete
    assert "not ready" in result.attempts[0].error
    events = [event for _, event, _ in backend.trace]
    assert "start_scan" not in events
    assert all(method in events for method in CLEANUP_METHODS)


def test_permanent_clock_failure_still_cleans_every_owner_and_saves_failure(
    tmp_path, monkeypatch
):
    cleanup_calls = []
    writer_close_calls = []

    class FailedClock(VirtualClock):
        failed = False

        @property
        def now_ns(self):
            if self.failed:
                raise RuntimeError("Clock transport failed permanently")
            return super().now_ns

    clock = FailedClock()

    class ClockFailureBackend(SyntheticSweepBackend):
        def create_session(self, spec, ring_capacity):
            session = super().create_session(spec, ring_capacity)
            collect = session.collect_status

            def fail_after_acquisition(max_frames):
                observation = collect(max_frames)
                if observation.batch.receipts:
                    clock.failed = True
                return observation

            session.collect_status = fail_after_acquisition
            for name in CLEANUP_METHODS:
                original = getattr(session, name)

                def cleanup(method=original, operation=name):
                    cleanup_calls.append(operation)
                    return method()

                setattr(session, name, cleanup)
            return session

    original_close = ScheduledSweepWriter.close

    def close(writer, timeout_s):
        writer_close_calls.append(timeout_s)
        return original_close(writer, timeout_s)

    monkeypatch.setattr(ScheduledSweepWriter, "close", close)
    backend = ClockFailureBackend(clock=clock)
    result = SweepCoordinator(backend, CoordinatorOptions(max_attempts=3)).run_slab(
        make_slab(multi=True), tmp_path / "clock-failed", "clock-failed"
    )
    assert clock.failed
    assert not result.complete
    assert len(result.attempts) == len(backend.sessions) == 1
    assert cleanup_calls == list(CLEANUP_METHODS)
    assert len(writer_close_calls) == 1
    attempt = result.attempts[0]
    assert "Clock transport failed" in attempt.error
    assert attempt.cleanup_errors
    saved = json.loads((Path(attempt.output_path) / "attempt_result.json").read_text())
    assert saved["status"] == "failed"
    assert saved["cleanup_errors"]


@pytest.mark.parametrize("closed", [False, "closed", 1])
def test_only_explicit_writer_close_confirmation_allows_another_sweep(
    tmp_path, monkeypatch, closed
):
    original_close = ScheduledSweepWriter.close

    def ambiguous_close(writer, timeout_s):
        assert original_close(writer, timeout_s)
        return closed

    monkeypatch.setattr(ScheduledSweepWriter, "close", ambiguous_close)
    backend = SyntheticSweepBackend()
    result = SweepCoordinator(backend, CoordinatorOptions(max_attempts=3)).run_slab(
        make_slab(multi=True), tmp_path / "close-confirmation", "close-confirmation"
    )
    assert not result.complete
    assert len(result.attempts) == len(backend.sessions) == 1
    assert any("writer.close" in error for error in result.attempts[0].cleanup_errors)


def test_writer_creation_failure_is_reported_before_preparing_or_moving(tmp_path):
    backend = SyntheticSweepBackend()

    def unavailable_writer(*args):
        raise OSError("Storage is unavailable")

    result = SweepCoordinator(backend, writer_factory=unavailable_writer).run_slab(
        make_slab(), tmp_path / "no-storage", "no-storage"
    )
    assert not result.complete
    assert "Storage is unavailable" in result.attempts[0].error
    events = [event for _, event, _ in backend.trace]
    assert "prepare" not in events and "start_scan" not in events
    assert all(method in events for method in CLEANUP_METHODS)


@pytest.mark.parametrize(
    "counter", ["position_events", "frame_launches", "camera_frames"]
)
def test_missing_independent_final_count_cannot_certify_saved_images(tmp_path, counter):
    class MissingCountBackend(SyntheticSweepBackend):
        def create_session(self, spec, ring_capacity):
            session = super().create_session(spec, ring_capacity)
            original = session.collect_status

            def collect(max_frames):
                return replace(original(max_frames), **{counter: None})

            session.collect_status = collect
            return session

    result = SweepCoordinator(MissingCountBackend()).run_slab(
        make_slab(), tmp_path / counter, counter
    )
    assert not result.complete
    report = result.attempts[0].reconciliation
    assert report is not None and not report.complete
    assert any(counter in issue.detail for issue in report.issues)


def test_receiver_memory_budget_is_checked_before_any_allocation_or_motion(tmp_path):
    backend = PreflightOnlyBackend(lambda sweep: SweepCapabilities("camera", "uint16"))
    output = tmp_path / "too-large"
    with pytest.raises(ValueError, match="memory budget"):
        SweepCoordinator(backend, CoordinatorOptions(max_buffer_bytes=64)).run_slab(
            make_slab(), output, "too-large"
        )
    assert not output.exists()
    assert not backend.sessions


def test_original_camera_daq_and_polling_settings_are_restored_after_a_slab(tmp_path):
    backend = SyntheticSweepBackend()
    initial = dict(backend.settings)
    result = SweepCoordinator(backend).run_slab(
        make_slab(multi=True), tmp_path / "restored", "restored"
    )
    assert result.complete
    for name in ("camera_armed", "daq_armed", "polling", "channel", "view"):
        assert backend.settings[name] == initial[name]
    assert all(session.restored for session in backend.sessions)


def test_physical_opt_in_requires_explicit_disk_worker():
    with pytest.raises(ValueError, match="disk worker"):
        SweepCoordinator(SyntheticSweepBackend(), allow_physical=True)


def test_physical_opt_in_retains_exposure_requirement(tmp_path):
    from navigate.model.sweep_coordinator import threaded_sweep_writer

    backend = SyntheticSweepBackend()
    describe = backend.describe
    backend.describe = lambda sweep: replace(
        describe(sweep), simulation=False, exposure_feedback_required=True
    )
    coordinator = SweepCoordinator(
        backend, writer_factory=threaded_sweep_writer, allow_physical=True
    )
    # The synthetic device has no independent exposure observation. Opt-in must
    # not manufacture this evidence, even when all its other counters agree.
    result = coordinator.run_slab(
        make_slab(), tmp_path / "missing-exposure", "exposure"
    )
    assert not result.complete
    report = result.attempts[0].reconciliation
    assert report.expected_exposure_events > 0
    assert report.exposure_events is None


@pytest.mark.parametrize("close_ok", [True, False])
def test_final_position_only_allowed_after_verified_writer_checkpoint(
    tmp_path, close_ok
):
    from navigate.model.sweep_coordinator import _simulation_writer

    backend = SyntheticSweepBackend()
    original_create = backend.create_session
    decisions = []

    def create(spec, ring_capacity):
        session = original_create(spec, ring_capacity)

        def finalize(*, success):
            assert list(tmp_path.rglob("checkpoint.json"))
            decisions.append(success)

        session.finalize_position = finalize
        return session

    backend.create_session = create

    def writer_factory(*args):
        writer = _simulation_writer(*args)
        close = writer.close

        def checked_close(timeout):
            closed = close(timeout)
            return closed and close_ok

        writer.close = checked_close
        return writer

    result = SweepCoordinator(backend, writer_factory=writer_factory).run_slab(
        make_slab(), tmp_path / "run", "final-position"
    )
    assert decisions == [close_ok]
    assert result.complete == close_ok


def test_cancel_check_interrupts_blocking_prepare_and_prevents_next_row(tmp_path):
    """Physical positioning can raise the same cancellation as the frame loop."""
    backend = SyntheticSweepBackend()
    create = backend.create_session
    cancelled = [False]

    def wrapped_create(spec, ring_capacity):
        session = create(spec, ring_capacity)

        def bind(check):
            def prepare():
                cancelled[0] = True
                check()
                raise AssertionError("Cancellation did not interrupt positioning")

            session.prepare = prepare

        session.set_cancel_check = bind
        return session

    backend.create_session = wrapped_create
    result = SweepCoordinator(backend).run_slab(
        make_slab(multi=True),
        tmp_path / "cancel-transition",
        "cancel-transition",
        cancelled=lambda: cancelled[0],
    )
    assert result.cancelled and not result.complete
    assert len(result.attempts) == 1
    for name in CLEANUP_METHODS:
        assert any(event[1] == name for event in backend.trace)
