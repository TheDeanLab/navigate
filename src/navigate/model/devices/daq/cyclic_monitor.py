# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Bounded validation of hardware encoder timestamps during cyclic output.

No position is inferred from these observations. Valid means that the supplied
raw timestamps and final observations meet the declared timing tolerances; it
does not qualify physical encoder accuracy or the arm-to-AO clock relationship.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from numbers import Integral
from typing import Any

from navigate.model.devices.daq.cyclic_program import EncoderMonitorSpec
from navigate.model.devices.daq.encoder_program import _integer, _number


@dataclass(frozen=True)
class EncoderMonitorSnapshot:
    """Immutable timing result with optional retained uint32 timestamps.

    ``quality`` is incomplete until final count, drain, and elapsed-time evidence
    is supplied. Timing/data faults are sticky and produce invalid quality.
    ``timestamps_included`` distinguishes a cheap summary from a raw capture;
    sample_count always reports the number of values consumed by the monitor.
    ``arm_elapsed_ns`` and ``drained`` retain the independent final observations
    used to exclude an unseen counter wrap and unread capture data.
    """

    quality: str
    expected_events: int
    sample_count: int
    observed_events: int | None
    raw_ticks: tuple[int, ...]
    timestamps_included: bool
    finalized: bool
    issues: tuple[str, ...]
    first_edge_error_ns: float | None
    max_abs_phase_error_ns: float | None
    max_abs_interval_error_ns: float | None
    arm_elapsed_ns: int | None = None
    drained: bool | None = None

    def __post_init__(self) -> None:
        if self.quality not in ("valid", "incomplete", "invalid"):
            raise ValueError("Unknown encoder monitoring quality")
        for name in ("raw_ticks", "issues"):
            if isinstance(getattr(self, name), (str, bytes)):
                raise TypeError(f"{name} must be a sequence")
            object.__setattr__(self, name, tuple(getattr(self, name)))
        object.__setattr__(
            self,
            "expected_events",
            _integer(self.expected_events, "expected_events", 1),
        )
        object.__setattr__(
            self, "sample_count", _integer(self.sample_count, "sample_count")
        )
        if self.observed_events is not None:
            object.__setattr__(
                self,
                "observed_events",
                _integer(self.observed_events, "observed_events"),
            )
        if self.arm_elapsed_ns is not None:
            object.__setattr__(
                self,
                "arm_elapsed_ns",
                _integer(self.arm_elapsed_ns, "arm_elapsed_ns"),
            )
        if self.drained is not None and not isinstance(self.drained, bool):
            raise TypeError("Final drain evidence must be boolean or unknown")
        if any(
            isinstance(tick, bool)
            or not isinstance(tick, Integral)
            or not 0 <= tick < 2**32
            for tick in self.raw_ticks
        ):
            raise ValueError("Raw timestamps must be uint32 integers")
        object.__setattr__(
            self, "raw_ticks", tuple(int(tick) for tick in self.raw_ticks)
        )
        if any(
            not isinstance(issue, str) or not issue.strip() for issue in self.issues
        ):
            raise ValueError("Monitor findings must be nonempty text")
        if not isinstance(self.timestamps_included, bool) or not isinstance(
            self.finalized, bool
        ):
            raise TypeError("Snapshot flags must be boolean")
        if (not self.timestamps_included and self.raw_ticks) or len(
            self.raw_ticks
        ) > self.sample_count:
            raise ValueError("Raw capture does not agree with the snapshot count")
        for name in (
            "first_edge_error_ns",
            "max_abs_phase_error_ns",
            "max_abs_interval_error_ns",
        ):
            value = getattr(self, name)
            if value is not None:
                value = _number(value, name)
                if name.startswith("max_") and value < 0:
                    raise ValueError("Absolute timing error cannot be negative")
                object.__setattr__(self, name, value)
        if self.quality == "valid" and (
            not self.finalized
            or self.issues
            or self.sample_count != self.expected_events
            or self.observed_events != self.expected_events
            or self.arm_elapsed_ns is None
            or self.drained is not True
            or (self.timestamps_included and len(self.raw_ticks) != self.sample_count)
        ):
            raise ValueError("A valid snapshot requires complete final observations")

    def to_dict(self) -> dict[str, Any]:
        """Return detached, versioned diagnostics suitable for an artifact."""
        return {"schema_version": 1, **asdict(self)}


class EncoderTimingMonitor:
    """Validate bounded timestamp batches without driver or filesystem access.

    Parameters
    ----------
    spec : EncoderMonitorSpec
        Immutable event count, timestamp clock, phase and storage requirements.

    Notes
    -----
    The executor owns synchronization. Call ``finish`` only after the hardware
    source has stopped and its capture has drained. The supplied elapsed time
    must independently bound host arming through final drain, including waiting
    for scan start. Raw uint32 samples alone cannot reveal a whole hidden wrap.
    """

    def __init__(self, spec: EncoderMonitorSpec) -> None:
        if not isinstance(spec, EncoderMonitorSpec):
            raise TypeError("Expected an EncoderMonitorSpec")
        self.spec = spec
        self._ticks: list[int] = []
        self._sample_count = 0
        self._previous_tick: int | None = None
        self._first_error: int | None = None
        self._max_phase_error: int | None = None
        self._max_interval_error: int | None = None
        self._issues: list[str] = []
        self._invalid = False
        self._finalized = False
        self._observed_events: int | None = None
        self._arm_elapsed_ns: int | None = None
        self._drained: bool | None = None
        self._final_arguments: tuple[Any, ...] | None = None

    @property
    def sample_count(self) -> int:
        """Return the number of consumed timestamp values without copying data."""
        return self._sample_count

    def _issue(self, detail: str, *, invalid: bool) -> None:
        if len(detail) > 512:
            detail = detail[:509] + "..."
        if detail not in self._issues and len(self._issues) < 31:
            self._issues.append(detail)
        elif detail not in self._issues and len(self._issues) == 31:
            self._issues.append("Additional monitor findings omitted")
        self._invalid = self._invalid or invalid

    def fail(self, detail: str) -> EncoderMonitorSnapshot:
        """Latch a capture overflow, driver read failure or other invalidation."""
        if not isinstance(detail, str) or not detail.strip():
            raise ValueError("A monitor fault requires a nonempty explanation")
        self._issue(detail, invalid=True)
        return self.snapshot()

    def ingest(
        self, raw_ticks: Iterable[int], *, overflow: bool = False
    ) -> EncoderMonitorSnapshot:
        """Consume one bounded hardware read, retaining raw samples after faults.

        Inputs must contain uint32-valued integers, never floating-point sample
        reconstructions. Oversized iterators are consumed only through the first
        value beyond read_capacity; further unknown data is a sticky fault.
        """
        if not isinstance(overflow, bool):
            raise TypeError("Capture overflow must be a boolean")
        if overflow:
            self._issue("Hardware encoder capture overflow", invalid=True)
        if isinstance(raw_ticks, (str, bytes)):
            return self.fail("Malformed encoder timestamp batch")
        values: list[Any] = []
        try:
            iterator = iter(raw_ticks)
            for _ in range(self.spec.read_capacity + 1):
                try:
                    values.append(next(iterator))
                except StopIteration:
                    break
        except Exception as error:  # noqa: BLE001 - data faults remain inspectable
            self._issue(f"Timestamp read failed: {type(error).__name__}", invalid=True)
        if len(values) > self.spec.read_capacity:
            self._issue("Timestamp batch exceeds bounded read capacity", invalid=True)
        if values and self._finalized:
            self._issue("Encoder timestamps arrived after final drain", invalid=True)
        rate = self.spec.timebase_rate_hz
        for value in values:
            index = self._sample_count
            self._sample_count += 1
            if isinstance(value, bool) or not isinstance(value, Integral):
                self._issue(
                    "Encoder timestamp is not an unsigned 32-bit integer", invalid=True
                )
                continue
            tick = int(value)
            if not 0 <= tick < 2**32:
                self._issue(
                    "Encoder timestamp is not an unsigned 32-bit integer", invalid=True
                )
                continue
            if len(self._ticks) < self.spec.buffer_capacity:
                self._ticks.append(tick)
            else:
                self._issue("Retained timestamp capacity exhausted", invalid=True)
            if self._sample_count > self.spec.expected_events:
                self._issue("Extra encoder timestamp events", invalid=True)
            if tick * 1_000_000_000 > self.spec.max_duration_ns * rate:
                self._issue("Timestamp exceeds declared capture duration", invalid=True)
            expected = self.spec.first_edge_ns + index * self.spec.interval_ns
            phase = tick * 1_000_000_000 - expected * rate
            if index == 0:
                self._first_error = phase
            self._max_phase_error = max(self._max_phase_error or 0, abs(phase))
            if abs(phase) > self.spec.phase_tolerance_ns * rate:
                self._issue("Encoder phase drift exceeds tolerance", invalid=True)
            if self._previous_tick is not None:
                difference = tick - self._previous_tick
                if difference <= 0:
                    self._issue(
                        "Encoder timestamps repeated, regressed or wrapped",
                        invalid=True,
                    )
                interval_error = (
                    difference * 1_000_000_000 - self.spec.interval_ns * rate
                )
                self._max_interval_error = max(
                    self._max_interval_error or 0, abs(interval_error)
                )
                if abs(interval_error) > self.spec.interval_tolerance_ns * rate:
                    self._issue(
                        "Encoder interval drift exceeds tolerance", invalid=True
                    )
            self._previous_tick = tick
        return self.snapshot()

    def finish(
        self,
        *,
        observed_events: int | None = None,
        drained: bool | None = None,
        elapsed_ns: int | None = None,
    ) -> EncoderMonitorSnapshot:
        """Finalize only with independent count, drain and elapsed-time evidence.

        Missing evidence remains incomplete; mismatches, failed drains and
        out-of-bound elapsed time are invalid. Repeated identical finalization
        is allowed. Later samples or changed final observations cannot repair
        a failed capture or preserve a previously valid outcome.
        """
        arguments = (observed_events, drained, elapsed_ns)
        if self._finalized and arguments != self._final_arguments:
            self._issue("Final encoder monitoring observations changed", invalid=True)
        self._finalized = True
        self._final_arguments = arguments
        self._drained = drained if isinstance(drained, bool) else None
        self._arm_elapsed_ns = (
            int(elapsed_ns)
            if isinstance(elapsed_ns, Integral)
            and not isinstance(elapsed_ns, bool)
            and elapsed_ns >= 0
            else None
        )
        if observed_events is None:
            self._issue("Independent encoder event count is unknown", invalid=False)
        elif (
            isinstance(observed_events, bool)
            or not isinstance(observed_events, Integral)
            or observed_events < 0
        ):
            self._issue("Independent encoder event count is malformed", invalid=True)
        else:
            self._observed_events = int(observed_events)
            if (
                observed_events != self.spec.expected_events
                or observed_events != self._sample_count
            ):
                self._issue(
                    "Encoder count and captured timestamp count disagree", invalid=True
                )
        if self._sample_count != self.spec.expected_events:
            self._issue(
                "Missing or extra encoder timestamps at final drain", invalid=True
            )
        if drained is None:
            self._issue("Final timestamp drain is unconfirmed", invalid=False)
        elif drained is not True:
            self._issue("Final timestamp drain failed", invalid=True)
        if elapsed_ns is None:
            self._issue(
                "Independent arm-to-drain elapsed bound is unknown", invalid=False
            )
        elif (
            isinstance(elapsed_ns, bool)
            or not isinstance(elapsed_ns, Integral)
            or not 0 <= elapsed_ns <= self.spec.max_duration_ns
        ):
            self._issue(
                "Arm-to-drain elapsed time exceeds the safe bound", invalid=True
            )
        elif (
            self._ticks
            and self._ticks[-1] * 1_000_000_000
            > elapsed_ns * self.spec.timebase_rate_hz
        ):
            self._issue(
                "Encoder timestamp exceeds the independent elapsed bound", invalid=True
            )
        return self.snapshot(include_ticks=True)

    def snapshot(self, *, include_ticks: bool = False) -> EncoderMonitorSnapshot:
        """Return a cheap summary, optionally copying the bounded raw capture."""
        if not isinstance(include_ticks, bool):
            raise TypeError("include_ticks must be boolean")
        quality = (
            "invalid"
            if self._invalid
            else "valid"
            if self._finalized and not self._issues
            else "incomplete"
        )
        rate = self.spec.timebase_rate_hz
        return EncoderMonitorSnapshot(
            quality=quality,
            expected_events=self.spec.expected_events,
            sample_count=self._sample_count,
            observed_events=self._observed_events,
            raw_ticks=tuple(self._ticks) if include_ticks else (),
            timestamps_included=include_ticks,
            finalized=self._finalized,
            issues=tuple(self._issues),
            first_edge_error_ns=(
                self._first_error / rate if self._first_error is not None else None
            ),
            max_abs_phase_error_ns=(
                self._max_phase_error / rate
                if self._max_phase_error is not None
                else None
            ),
            max_abs_interval_error_ns=(
                self._max_interval_error / rate
                if self._max_interval_error is not None
                else None
            ),
            arm_elapsed_ns=self._arm_elapsed_ns,
            drained=self._drained,
        )
