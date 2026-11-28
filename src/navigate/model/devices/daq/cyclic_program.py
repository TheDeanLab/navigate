# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Pure finite cyclic waveforms and independently clocked encoder monitoring."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
from math import ceil
from typing import Any

from navigate.model.devices.daq.encoder_program import (
    AnalogOutput,
    DigitalPulse,
    EdgeCounter,
    _integer,
    _number,
    _resource,
    canonical_resource,
)

_MAX_MONITOR_SAMPLES = 1_000_000


def _sequence(value: Any, name: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes, Mapping)):
        raise TypeError(f"{name} must be a sequence")
    return tuple(value)


def _versioned(value: Mapping[str, Any], name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a JSON object")
    fields = dict(value)
    version = fields.pop("schema_version", None)
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ValueError(f"Unsupported {name} schema version")
    return fields


@dataclass(frozen=True)
class EncoderMonitorSpec:
    """Bounded timestamp capture relative to a recognized hardware arm trigger.

    Parameters
    ----------
    counter : str
        Dedicated counter on the monitor device, separate from event counters.
    encoder_terminal, start_terminal : str
        External sample-clock and digital arm inputs on that same device.
    timebase_terminal : str
        Counted tick source. Physical adapters may support fewer sources than
        this pure schema; the initial NI adapter requires local 20MHzTimebase.
    timebase_rate_hz : int
        Explicit nominal tick rate, not a measurement of frequency accuracy.
    expected_events : int
        Independent expected encoder count; need not equal the camera count.
    first_edge_ns, interval_ns : int
        Expected first-edge offset from recognized arm and subsequent interval.
        This arm epoch is not assumed to coincide with AO's first sample.
    phase_tolerance_ns, interval_tolerance_ns : int
        Absolute per-event phase and adjacent-interval tolerances. Include
        quantified clock/arm uncertainty when choosing these explicit bounds.
    max_duration_ns : int
        Upper bound from host arming through final drain, including start wait.
        Strictly less than half the nominal uint32 wrap duration. The executor
        must independently enforce this elapsed-time bound; ticks alone cannot.
    buffer_capacity, read_capacity : int
        Bounded hardware/retained capture capacity and maximum samples per read.
        Retain all expected events plus an extra event for fault diagnosis.
    """

    counter: str
    encoder_terminal: str
    start_terminal: str
    timebase_terminal: str
    timebase_rate_hz: int
    expected_events: int
    first_edge_ns: int
    interval_ns: int
    phase_tolerance_ns: int
    interval_tolerance_ns: int
    max_duration_ns: int
    buffer_capacity: int = 4096
    read_capacity: int = 1024

    def __post_init__(self) -> None:
        counter = _resource(self.counter, r"ctr\d+", "monitor counter")
        object.__setattr__(self, "counter", counter)
        for name in ("encoder_terminal", "start_terminal"):
            terminal = _resource(getattr(self, name), r"(?:PFI|PXI_Trig)\d+", name)
            object.__setattr__(self, name, "/" + terminal)
        source = _resource(
            self.timebase_terminal,
            r"(?:(?:20|100)MHzTimebase|100kHzTimebase|PFI\d+|PXI_Trig\d+)",
            "timebase terminal",
        )
        object.__setattr__(self, "timebase_terminal", "/" + source)
        board = canonical_resource(counter).split("/")[0]
        terminals = tuple(
            canonical_resource(getattr(self, name))
            for name in ("encoder_terminal", "start_terminal", "timebase_terminal")
        )
        if any(value.split("/")[0] != board for value in terminals):
            raise ValueError("Monitor inputs must name terminals on its device")
        if len(set(terminals)) != len(terminals):
            raise ValueError("Encoder, arm and tick inputs must be distinct")
        for name in (
            "timebase_rate_hz",
            "expected_events",
            "interval_ns",
            "max_duration_ns",
            "buffer_capacity",
            "read_capacity",
        ):
            object.__setattr__(self, name, _integer(getattr(self, name), name, 1))
        for name in ("first_edge_ns", "phase_tolerance_ns", "interval_tolerance_ns"):
            object.__setattr__(self, name, _integer(getattr(self, name), name))
        local_rates = {
            "20mhztimebase": 20_000_000,
            "100mhztimebase": 100_000_000,
            "100khztimebase": 100_000,
        }
        rate = local_rates.get(terminals[-1].split("/")[1])
        if rate is not None and rate != self.timebase_rate_hz:
            raise ValueError("Declared tick rate disagrees with the local timebase")
        if self.buffer_capacity > _MAX_MONITOR_SAMPLES:
            raise ValueError("Monitor capture exceeds the bounded storage limit")
        if self.buffer_capacity <= self.expected_events:
            raise ValueError("Capture capacity must retain expected events plus one")
        if self.read_capacity > self.buffer_capacity:
            raise ValueError("Read capacity cannot exceed capture capacity")
        if self.max_duration_ns * self.timebase_rate_hz >= 2**31 * 1_000_000_000:
            raise ValueError("Monitor duration must stay below half the tick wrap")
        last = self.first_edge_ns + (self.expected_events - 1) * self.interval_ns
        if last + self.phase_tolerance_ns > self.max_duration_ns:
            raise ValueError("Duration does not cover the final encoder event")
        if self.interval_ns * self.timebase_rate_hz < 1_000_000_000:
            raise ValueError("Encoder interval is shorter than one timestamp tick")
        if 2 * self.phase_tolerance_ns >= self.interval_ns:
            raise ValueError("Phase tolerance must identify an unambiguous event")
        if self.interval_tolerance_ns >= self.interval_ns:
            raise ValueError("Interval tolerance must preserve positive intervals")

    @property
    def resources(self) -> tuple[str, ...]:
        """Return canonical counter and timing-terminal reservations."""
        return tuple(
            canonical_resource(value)
            for value in (
                self.counter,
                self.encoder_terminal,
                self.start_terminal,
                self.timebase_terminal,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        """Return an explicit versioned, detached monitor specification."""
        return {"schema_version": 1, **asdict(self)}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> EncoderMonitorSpec:
        """Parse a monitor record without accepting guessed schema versions."""
        return cls(**_versioned(value, "encoder monitor"))


@dataclass(frozen=True)
class CyclicProgram:
    """One start edge launches a finite number of contiguous frame cycles.

    AO and DO regenerate a single stored frame and both receive a finite total
    sample budget. There is no per-frame trigger or rearm gap. Independent event
    counters and buffered encoder timestamps remain required; clock playback
    alone never establishes specimen coordinates.
    """

    ao_channels: tuple[AnalogOutput, ...]
    pulses: tuple[DigitalPulse, ...]
    start_terminal: str
    inhibit_line: str
    inhibit_level: bool
    counters: tuple[EdgeCounter, ...]
    sample_rate_hz: float
    expected_frames: int
    camera_min_interval_ns: int
    monitor: EncoderMonitorSpec

    def __post_init__(self) -> None:
        for name, kind in (
            ("ao_channels", AnalogOutput),
            ("pulses", DigitalPulse),
            ("counters", EdgeCounter),
        ):
            values = _sequence(getattr(self, name), name)
            if not values or any(not isinstance(value, kind) for value in values):
                raise TypeError(f"{name} requires nonempty {kind.__name__} records")
            object.__setattr__(self, name, values)
        if not isinstance(self.monitor, EncoderMonitorSpec):
            raise TypeError("Cyclic acquisition requires an EncoderMonitorSpec")
        rate = _number(self.sample_rate_hz, "sample_rate_hz")
        if rate <= 0:
            raise ValueError("Sample rate must be positive")
        object.__setattr__(self, "sample_rate_hz", rate)
        for name in ("expected_frames", "camera_min_interval_ns"):
            object.__setattr__(self, name, _integer(getattr(self, name), name, 1))
        if self.expected_frames >= 2**32:
            raise ValueError("Frame count exceeds the unwrapped event-counter range")
        if not isinstance(self.inhibit_level, bool):
            raise TypeError("Inhibit polarity must be explicitly boolean")
        source = _resource(self.start_terminal, r"(?:PFI|PXI_Trig)\d+", "scan start")
        inhibit = _resource(self.inhibit_line, r"port\d+/line\d+", "inhibit line")
        object.__setattr__(self, "start_terminal", "/" + source)
        object.__setattr__(self, "inhibit_line", inhibit)
        board = canonical_resource(self.device)
        channels = tuple(canonical_resource(item.channel) for item in self.ao_channels)
        if len(set(channels)) != len(channels):
            raise ValueError("AO channel aliases must not repeat")
        if any(channel.split("/")[0] != board for channel in channels):
            raise ValueError("Cyclic output requires one AO timing engine")
        if canonical_resource(source).split("/")[0] != board:
            raise ValueError("Scan-start input must belong to the AO device")
        if len({len(item.samples) for item in self.ao_channels}) != 1:
            raise ValueError("AO channels must have the same frame length")
        lines = tuple(canonical_resource(item.line) for item in self.pulses)
        if len(set(lines)) != len(lines):
            raise ValueError("Each output line must have one unambiguous pulse")
        if any(line.rsplit("/", 1)[0] != board + "/port0" for line in lines):
            raise ValueError("Digital outputs must use the AO device's port 0")
        if sum(item.role == "camera" for item in self.pulses) != 1 or not any(
            item.role == "illumination" for item in self.pulses
        ):
            raise ValueError("A camera pulse and illumination gate are required")
        if any(item.stop_sample >= self.samples_per_frame for item in self.pulses):
            raise ValueError("Digital pulses must leave a dark final sample")
        if canonical_resource(inhibit).rsplit("/", 1)[0] == board + "/port0":
            raise ValueError("Static inhibit cannot share the waveform output port")
        roles = tuple(item.role for item in self.counters)
        inputs = tuple(canonical_resource(item.terminal) for item in self.counters)
        names = tuple(canonical_resource(item.counter) for item in self.counters)
        if (
            len(set(roles)) != len(roles)
            or len(set(names)) != len(names)
            or len(set(inputs)) != len(inputs)
            or not {"position", "frame_launch"}.issubset(roles)
        ):
            raise ValueError("Independent position and frame counters are required")
        if canonical_resource(self.monitor.counter) in names:
            raise ValueError("Encoder timestamp counter must be independently reserved")
        if self._frame_period < self.camera_min_interval_ns:
            raise ValueError("Actual cyclic frame period violates camera timing")
        if self.total_samples > 2**63 - 1:
            raise ValueError("Finite cyclic sample budget is too large")
        if self.duration_ns > self.monitor.max_duration_ns:
            raise ValueError("Monitor duration does not cover cyclic output completion")

    @property
    def device(self) -> str:
        """Return the single waveform device."""
        return self.ao_channels[0].channel.split("/")[0]

    @property
    def do_port(self) -> str:
        """Return the whole digital port reserved by waveform output."""
        return self.device + "/port0"

    @property
    def samples_per_frame(self) -> int:
        """Return the size of one repeated AO/DO pattern."""
        return len(self.ao_channels[0].samples)

    @property
    def _frame_period(self) -> Fraction:
        return Fraction(self.samples_per_frame * 1_000_000_000) / Fraction(
            str(self.sample_rate_hz)
        )

    @property
    def frame_duration_ns(self) -> int:
        """Return the frame period rounded up for conservative reporting."""
        return ceil(self._frame_period)

    @property
    def total_samples(self) -> int:
        """Return the same finite sample budget for AO and DO."""
        return self.samples_per_frame * self.expected_frames

    @property
    def duration_ns(self) -> int:
        """Return complete playback duration, rounding only the total upward."""
        return ceil(self._frame_period * self.expected_frames)

    @property
    def digital_samples(self) -> tuple[int, ...]:
        """Return one packed port waveform without expanding the sweep."""
        values = [0] * self.samples_per_frame
        for pulse in self.pulses:
            mask = 1 << int(pulse.line.rsplit("line", 1)[1])
            for index in range(pulse.start_sample, pulse.stop_sample):
                values[index] |= mask
        return tuple(values)

    @property
    def resources(self) -> tuple[str, ...]:
        """Return canonical waveform, event-counter and timestamp resources."""
        names = (
            *(item.channel for item in self.ao_channels),
            self.do_port,
            self.inhibit_line,
            self.start_terminal,
            *(item.counter for item in self.counters),
            *(item.terminal for item in self.counters),
            *self.monitor.resources,
        )
        return tuple(dict.fromkeys(canonical_resource(value) for value in names))

    def to_dict(self) -> dict[str, Any]:
        """Return an explicitly versioned program including monitor version."""
        return {"schema_version": 1, **asdict(self), "monitor": self.monitor.to_dict()}

    def fingerprint(self) -> str:
        """Bind waveform, timing, routing and monitor requirements to SHA-256."""
        payload = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> CyclicProgram:
        """Load the cyclic schema without accepting encoder/rearm properties."""
        fields = _versioned(value, "cyclic program")
        for name, constructor in (
            ("ao_channels", AnalogOutput),
            ("pulses", DigitalPulse),
            ("counters", EdgeCounter),
        ):
            fields[name] = tuple(
                constructor(**entry) for entry in _sequence(fields[name], name)
            )
        fields["monitor"] = EncoderMonitorSpec.from_dict(fields["monitor"])
        return cls(**fields)
