"""Independent uint32 capture accounting and bounded cyclic timing validation."""

import itertools
import json
from dataclasses import FrozenInstanceError, replace

import numpy as np
import pytest

from navigate.model.devices.daq.cyclic_monitor import EncoderTimingMonitor
from test.model.devices.daq.test_cyclic_program import make_monitor

TICKS = (2000, 14000, 26000, 38000, 50000)


def finished(
    values=TICKS, *, spec=None, observed_events=5, drained=True, elapsed_ns=3_000_000
):
    monitor = EncoderTimingMonitor(make_monitor() if spec is None else spec)
    monitor.ingest(values)
    return monitor.finish(
        observed_events=observed_events, drained=drained, elapsed_ns=elapsed_ns
    )


def test_valid_capture_is_incomplete_until_independent_final_evidence_arrives():
    monitor = EncoderTimingMonitor(make_monitor())
    first = monitor.ingest(TICKS[:2])
    assert first.quality == "incomplete" and first.sample_count == 2
    assert first.raw_ticks == () and not first.timestamps_included
    assert first.arm_elapsed_ns is None and first.drained is None
    monitor.ingest(TICKS[2:])
    assert monitor.sample_count == 5
    report = monitor.finish(observed_events=5, drained=True, elapsed_ns=3_000_000)
    assert report.quality == "valid" and report.finalized
    assert report.raw_ticks == TICKS and report.timestamps_included
    assert report.first_edge_error_ns == report.max_abs_phase_error_ns == 0
    assert report.max_abs_interval_error_ns == 0
    assert report.arm_elapsed_ns == 3_000_000 and report.drained is True
    assert json.loads(json.dumps(report.to_dict()))["raw_ticks"] == list(TICKS)
    encoded = json.loads(json.dumps(report.to_dict()))
    assert encoded["arm_elapsed_ns"] == 3_000_000 and encoded["drained"] is True


def test_exact_tick_arithmetic_accepts_tolerance_boundary_and_rejects_next_tick():
    spec = make_monitor(phase_tolerance_ns=50, interval_tolerance_ns=50)
    boundary = tuple(tick + 1 for tick in TICKS)
    report = finished(boundary, spec=spec)
    assert report.quality == "valid"
    assert report.first_edge_error_ns == report.max_abs_phase_error_ns == 50
    assert finished(tuple(tick + 2 for tick in TICKS), spec=spec).quality == "invalid"


def test_progress_summaries_do_not_copy_the_growing_raw_capture():
    monitor = EncoderTimingMonitor(make_monitor())
    for tick in TICKS:
        snapshot = monitor.ingest((tick,))
        assert snapshot.raw_ticks == ()
        assert not snapshot.timestamps_included
    assert monitor.snapshot(include_ticks=True).raw_ticks == TICKS
    assert not monitor.snapshot().timestamps_included


def test_timestamp_samples_and_snapshots_are_defensively_immutable():
    values = np.asarray(TICKS, dtype=np.uint32)
    monitor = EncoderTimingMonitor(make_monitor())
    monitor.ingest(values)
    values[:] = 0
    report = monitor.snapshot(include_ticks=True)
    assert report.raw_ticks == TICKS
    with pytest.raises(FrozenInstanceError):
        report.quality = "valid"
    old = report.raw_ticks
    monitor.ingest((62000,))
    assert report.raw_ticks == old


@pytest.mark.parametrize(
    "values",
    [
        (2000, 14000, 14000, 38000, 50000),
        (2000, 26000, 14000, 38000, 50000),
        (2**32 - 2, 10, 20, 30, 40),
    ],
)
def test_repeated_regressing_or_wrapping_ticks_are_invalid_and_retained(values):
    report = finished(values)
    assert report.quality == "invalid"
    assert report.raw_ticks == values
    assert any("regressed or wrapped" in issue for issue in report.issues)


def test_cumulative_phase_drift_is_detected_even_when_each_interval_is_permitted():
    spec = make_monitor(phase_tolerance_ns=100, interval_tolerance_ns=100)
    report = finished(
        tuple(tick + index for index, tick in enumerate(TICKS)), spec=spec
    )
    assert report.quality == "invalid"
    assert report.max_abs_interval_error_ns == 50
    assert report.max_abs_phase_error_ns == 200
    assert any("phase drift" in issue for issue in report.issues)


def test_local_interval_drift_is_detected_within_larger_phase_tolerance():
    spec = make_monitor(phase_tolerance_ns=500, interval_tolerance_ns=50)
    values = (2000, 14002, 26000, 38000, 50000)
    report = finished(values, spec=spec)
    assert report.quality == "invalid"
    assert report.max_abs_phase_error_ns == 100
    assert report.max_abs_interval_error_ns == 100


@pytest.mark.parametrize(
    "values,observed",
    [(TICKS[:-1], 5), (TICKS[:-1], 4), ((*TICKS, 62000), 6), (TICKS, 4), (TICKS, 6)],
)
def test_missing_or_extra_events_do_not_get_reindexed_into_a_valid_capture(
    values, observed
):
    report = finished(values, observed_events=observed)
    assert report.quality == "invalid"
    assert report.raw_ticks == values


@pytest.mark.parametrize("field", ["observed_events", "drained", "elapsed_ns"])
def test_missing_final_measurement_remains_incomplete(field):
    report = finished(**{field: None})
    assert report.quality == "incomplete"
    assert report.issues


@pytest.mark.parametrize(
    "changes",
    [
        {"observed_events": True},
        {"observed_events": -1},
        {"drained": False},
        {"drained": 1},
        {"elapsed_ns": True},
        {"elapsed_ns": -1},
        {"elapsed_ns": 1_000_000_001},
        {"elapsed_ns": 2_499_999},
    ],
)
def test_bad_count_drain_or_independent_elapsed_bounds_are_invalid(changes):
    assert finished(**changes).quality == "invalid"


def test_complete_hidden_tick_wrap_cannot_be_certified_by_clean_small_ticks():
    report = finished(elapsed_ns=214_748_364_800)
    assert report.quality == "invalid"
    assert report.raw_ticks == TICKS
    assert any("safe bound" in issue for issue in report.issues)
    assert report.arm_elapsed_ns == 214_748_364_800


def test_failed_drain_and_unknown_elapsed_evidence_remain_auditable():
    report = finished(drained=False, elapsed_ns=None)
    assert report.quality == "invalid"
    assert report.drained is False and report.arm_elapsed_ns is None


@pytest.mark.parametrize("value", [True, -1, 1.5, "3000000"])
def test_snapshot_elapsed_evidence_requires_a_nonnegative_integer(value):
    with pytest.raises((TypeError, ValueError)):
        replace(finished(), arm_elapsed_ns=value)


@pytest.mark.parametrize(
    "changes",
    [{"arm_elapsed_ns": None}, {"drained": None}, {"drained": False}, {"drained": 1}],
)
def test_valid_snapshot_requires_elapsed_and_positive_drain_evidence(changes):
    with pytest.raises((TypeError, ValueError)):
        replace(finished(), **changes)


def test_sdk_overflow_and_read_failure_are_sticky_despite_later_good_data():
    monitor = EncoderTimingMonitor(make_monitor())
    monitor.ingest(TICKS[:2], overflow=True)
    monitor.fail("Driver reported timestamp buffer loss")
    monitor.ingest(TICKS[2:])
    report = monitor.finish(observed_events=5, drained=True, elapsed_ns=3_000_000)
    assert report.quality == "invalid"
    assert report.raw_ticks == TICKS
    assert any("overflow" in issue for issue in report.issues)


def test_storage_and_reads_are_bounded_even_for_an_unbounded_iterator():
    spec = make_monitor(buffer_capacity=6, read_capacity=3)
    monitor = EncoderTimingMonitor(spec)
    source = itertools.count(2000, 12000)
    report = monitor.ingest(source)
    assert report.quality == "invalid" and report.sample_count == 4
    assert next(source) == 50000
    monitor.ingest((50000, 62000, 74000))
    report = monitor.snapshot(include_ticks=True)
    assert len(report.raw_ticks) == 6 and report.sample_count == 7
    assert any("capacity exhausted" in issue for issue in report.issues)


def test_iterator_failure_keeps_already_received_samples_and_invalidates_capture():
    def broken_read():
        yield 2000
        yield 14000
        raise OSError("read transport failed")

    monitor = EncoderTimingMonitor(make_monitor())
    assert monitor.ingest(broken_read()).quality == "invalid"
    assert monitor.snapshot(include_ticks=True).raw_ticks == TICKS[:2]


@pytest.mark.parametrize("value", [True, -1, 2**32, 2000.0, "2000", None])
def test_timestamp_values_must_be_uint32_integers(value):
    report = finished((value, *TICKS[1:]))
    assert report.quality == "invalid"
    assert report.sample_count == 5
    assert report.raw_ticks == TICKS[1:]


def test_late_data_cannot_preserve_a_previously_valid_final_snapshot():
    monitor = EncoderTimingMonitor(make_monitor())
    monitor.ingest(TICKS)
    old = monitor.finish(observed_events=5, drained=True, elapsed_ns=3_000_000)
    assert monitor.ingest(()).quality == "valid"
    assert monitor.ingest((62000,)).quality == "invalid"
    assert old.quality == "valid" and old.raw_ticks == TICKS


def test_only_identical_finalization_is_idempotent_and_failure_cannot_be_repaired():
    monitor = EncoderTimingMonitor(make_monitor())
    monitor.ingest(TICKS)
    original = monitor.finish(observed_events=5, drained=True, elapsed_ns=3_000_000)
    assert (
        monitor.finish(observed_events=5, drained=True, elapsed_ns=3_000_000)
        == original
    )
    assert (
        monitor.finish(observed_events=4, drained=True, elapsed_ns=3_000_000).quality
        == "invalid"
    )
    assert (
        monitor.finish(observed_events=5, drained=True, elapsed_ns=3_000_000).quality
        == "invalid"
    )


def test_fault_diagnostics_are_bounded_too():
    monitor = EncoderTimingMonitor(make_monitor())
    for index in range(100):
        monitor.fail(f"Fault {index}")
    assert len(monitor.snapshot().issues) == 32
    assert monitor.snapshot().quality == "invalid"


def test_large_external_fault_messages_do_not_create_unbounded_diagnostics():
    monitor = EncoderTimingMonitor(make_monitor())
    for index in range(100):
        monitor.fail(f"Fault {index}: " + "details" * 100_000)
    snapshot = monitor.snapshot()
    assert snapshot.quality == "invalid"
    assert len(snapshot.issues) == 32
    assert all(len(issue) <= 512 for issue in snapshot.issues)


def test_snapshot_constructor_rejects_inconsistent_or_mutable_typed_records():
    report = finished()
    with pytest.raises(ValueError):
        replace(report, raw_ticks=(True, *TICKS[1:]))
    with pytest.raises(ValueError):
        replace(report, timestamps_included=False)
    with pytest.raises(TypeError):
        replace(report, issues="bad")
    with pytest.raises(ValueError):
        replace(report, max_abs_phase_error_ns=float("nan"))
    for name in ("expected_events", "sample_count", "observed_events"):
        for value in (-1, True):
            with pytest.raises(ValueError):
                replace(report, **{name: value})
