"""Deterministic regressions for coarse platform clocks and early sleep wakeups."""

import pytest

from navigate.model.physical_sweep import MonotonicSweepClock


@pytest.mark.parametrize("target_ns", [1_000_000, 100_000_000])
def test_advance_waits_for_coarse_clock_progress_with_bounded_deadline(
    monkeypatch, target_ns
):
    elapsed = 0
    sleeps = []

    def sleep(seconds):
        nonlocal elapsed
        sleeps.append(seconds)
        # Simulate an early wakeup and a Windows-style 15.625 ms clock tick.
        elapsed += max(1, round(seconds * 1e9 / 2))

    monkeypatch.setattr(
        "navigate.model.physical_sweep.time.monotonic_ns",
        lambda: elapsed // 15_625_000 * 15_625_000,
    )
    monkeypatch.setattr("navigate.model.physical_sweep.time.sleep", sleep)
    clock = MonotonicSweepClock()
    clock.advance_to(target_ns)
    assert clock.now_ns >= min(target_ns, 20_000_000)
    assert 0 < elapsed < 40_000_000
    assert all(0 < seconds <= 0.02 for seconds in sleeps)


def test_past_deadline_does_not_sleep(monkeypatch):
    monkeypatch.setattr("navigate.model.physical_sweep.time.monotonic_ns", lambda: 10)
    sleeps = []
    monkeypatch.setattr("navigate.model.physical_sweep.time.sleep", sleeps.append)
    MonotonicSweepClock().advance_to(9)
    assert sleeps == []
