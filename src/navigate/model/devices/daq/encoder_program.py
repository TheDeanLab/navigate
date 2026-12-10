# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Immutable, single-board encoder waveform programs with no NI dependency.

One retriggerable AO timing engine accepts position edges. Finite digital output
uses that engine's sample clock, so camera and illumination pulses share its
accepted events. This specification is not an electrical qualification result.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
from math import ceil, isfinite
from numbers import Integral, Real
from typing import Any


def _integer(value: object, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
        raise ValueError(f"{name} must be finite")
    return float(value)


def _resource(value: object, suffix: str, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a physical resource name")
    result = value.removeprefix("/")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*/" + suffix, result) is None:
        raise ValueError(f"Invalid or ambiguous {name}: {value!r}")
    return result


def canonical_resource(value: str) -> str:
    """Normalize case and a leading slash for physical-resource comparisons."""
    return value.removeprefix("/").lower()


@dataclass(frozen=True)
class AnalogOutput:
    """One physical AO channel, its finite frame, and its explicit safe value."""

    channel: str
    samples: tuple[float, ...]
    safe_voltage: float = 0.0
    min_voltage: float = -10.0
    max_voltage: float = 10.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "channel", _resource(self.channel, r"ao\d+", "AO channel")
        )
        for name in ("safe_voltage", "min_voltage", "max_voltage"):
            object.__setattr__(self, name, _number(getattr(self, name), name))
        values = tuple(_number(value, "AO sample") for value in self.samples)
        if self.min_voltage >= self.max_voltage:
            raise ValueError("AO voltage range must have positive width")
        if not self.min_voltage <= self.safe_voltage <= self.max_voltage:
            raise ValueError("AO safe voltage is outside its output range")
        if len(values) < 4 or any(
            not self.min_voltage <= value <= self.max_voltage for value in values
        ):
            raise ValueError("AO frame needs at least four in-range samples")
        if values[0] != self.safe_voltage or values[-1] != self.safe_voltage:
            raise ValueError("AO frame must begin and end at its declared safe voltage")
        object.__setattr__(self, "samples", values)


@dataclass(frozen=True)
class DigitalPulse:
    """One active-high camera or illumination pulse in AO sample coordinates.

    start_sample is inclusive; stop_sample is exclusive. Pulse polarity is
    intentionally fixed for this backend. Physical active-low conversion needs
    a separately specified and qualified interface.
    """

    line: str
    role: str
    start_sample: int
    stop_sample: int

    def __post_init__(self) -> None:
        line = _resource(self.line, r"port0/line\d+", "waveform digital line")
        if int(line.rsplit("line", 1)[1]) > 31:
            raise ValueError("Digital line exceeds the supported 32-bit port")
        object.__setattr__(self, "line", line)
        if self.role not in ("camera", "illumination"):
            raise ValueError("Digital pulse role must be camera or illumination")
        for name in ("start_sample", "stop_sample"):
            object.__setattr__(self, name, _integer(getattr(self, name), name, 1))
        if self.stop_sample <= self.start_sample:
            raise ValueError("Digital pulse must have positive width")


@dataclass(frozen=True)
class EdgeCounter:
    """An independent physical edge counter and its explicitly wired input."""

    role: str
    counter: str
    terminal: str

    def __post_init__(self) -> None:
        if self.role not in ("position", "frame_launch", "camera_exposure"):
            raise ValueError("Unsupported observed counter role")
        counter = _resource(self.counter, r"ctr\d+", "counter")
        terminal = _resource(self.terminal, r"(?:PFI|PXI_Trig)\d+", "counter input")
        if (
            canonical_resource(counter).split("/")[0]
            != canonical_resource(terminal).split("/")[0]
        ):
            raise ValueError("Counter input must name a terminal on its counter device")
        object.__setattr__(self, "counter", counter)
        object.__setattr__(self, "terminal", "/" + terminal)


@dataclass(frozen=True)
class QuadratureFrameSource:
    """Finite position events from a PXIe-6612 quadrature input.

    The X1 counter reloads on its own terminal-count pulse, at the fixed
    A-high/B-low phase of a forward count. A finite tick counter divides those
    events by ``pulse_divisor``. The independent X4 counter latches position
    at every resulting rising edge. ``cycle_um`` describes one complete A/B
    cycle, not one X4 count. Swapping A/B implements reverse scans.

    ``first_distance_um`` is bound after stage positioning; profiles leave it
    null. The first edge has up to one cycle of phase uncertainty relative to
    the host-read encoder anchor. This does not accumulate between frames.
    """

    encoder_counter: str
    position_counter: str
    pulse_counter: str
    pulse_counter_partner: str
    a_terminal: str
    b_terminal: str
    output_terminal: str
    cycle_um: float
    spacing_um: float
    input_filter_ns: int
    anchor_tolerance_um: float
    pulse_divisor: int = 5
    first_distance_um: float | None = None
    direction: int = 1

    def __post_init__(self) -> None:
        counters = []
        for name in (
            "encoder_counter",
            "position_counter",
            "pulse_counter",
            "pulse_counter_partner",
        ):
            value = _resource(getattr(self, name), r"ctr[0-7]", name)
            object.__setattr__(self, name, value)
            counters.append(canonical_resource(value))
        if len(set(counters)) != 4:
            raise ValueError("Quadrature source requires four distinct counters")
        board = counters[0].split("/")[0]
        if any(v.split("/")[0] != board for v in counters):
            raise ValueError("Quadrature source counters must share one PXIe-6612")
        n = int(self.pulse_counter[-1])
        if int(self.pulse_counter_partner[-1]) != n ^ 1:
            raise ValueError("Reserve the adjacent finite-pulse counter partner")
        for name, pattern in (
            ("a_terminal", r"PFI\d+"),
            ("b_terminal", r"PFI\d+"),
            ("output_terminal", r"PXI_Trig[0-7]"),
        ):
            value = _resource(getattr(self, name), pattern, name)
            if canonical_resource(value).split("/")[0] != board:
                raise ValueError("Quadrature source terminals must share its device")
            object.__setattr__(self, name, "/" + value)
        if canonical_resource(self.a_terminal) == canonical_resource(self.b_terminal):
            raise ValueError("Quadrature A and B must be distinct inputs")
        for name in ("cycle_um", "spacing_um", "anchor_tolerance_um"):
            value = _number(getattr(self, name), name)
            if value <= 0:
                raise ValueError(f"{name} must be positive")
            object.__setattr__(self, name, value)
        object.__setattr__(
            self, "pulse_divisor", _integer(self.pulse_divisor, "pulse_divisor", 4)
        )
        if self.pulse_divisor >= 2**32:
            raise ValueError("Finite pulse divider exceeds the counter range")
        cycles = self.spacing_um / self.cycle_um / self.pulse_divisor
        if not 2 <= cycles < 2**31 or abs(cycles - round(cycles)) > 1e-8:
            raise ValueError("Frame spacing must contain equal integer cycle groups")
        if (
            self.cycle_um >= self.anchor_tolerance_um
            or self.anchor_tolerance_um >= self.spacing_um / 2
        ):
            raise ValueError(
                "Anchor tolerance must cover one cycle and remain below half a frame"
            )
        if type(self.direction) is not int or self.direction not in (-1, 1):
            raise ValueError("Quadrature direction must be +1 or -1")
        object.__setattr__(
            self,
            "input_filter_ns",
            _integer(self.input_filter_ns, "quadrature input_filter_ns", 1),
        )
        if self.first_distance_um is not None:
            value = _number(self.first_distance_um, "first_distance_um")
            object.__setattr__(self, "first_distance_um", value)
            if not 2 <= self.initial_cycles < 2**31:
                raise ValueError(
                    "First image needs enough run-in for the finite counter"
                )

    @property
    def device(self) -> str:
        """Return the source counter board."""
        return self.encoder_counter.split("/")[0]

    @property
    def cycles_per_tick(self) -> int:
        """Return the spatial divider before the finite pulse counter."""
        return round(self.spacing_um / self.cycle_um / self.pulse_divisor)

    @property
    def initial_cycles(self) -> int:
        """Preload the first terminal event; pulse output rises on event two."""
        if self.first_distance_um is None:
            raise ValueError("Bind the encoder anchor before preparing NI tasks")
        # The first terminal-count pulse occurs at UINT32_MAX, before wrap.
        # Subsequent Z reloads have the full configured period. Include that
        # first-count offset; ceil bounds the unknown starting A/B phase to
        # one cycle without accumulating any inter-frame rounding.
        return (
            ceil(self.first_distance_um / self.cycle_um - 1e-9)
            - self.cycles_per_tick
            + 1
        )

    @property
    def resources(self) -> tuple[str, ...]:
        """Include implicit finite-counter ownership and both input pin aliases."""
        pins = (self.a_terminal, self.b_terminal)
        lines = tuple(
            f"{self.device}/port{int(p.rsplit('PFI', 1)[1]) // 32}/line{int(p.rsplit('PFI', 1)[1]) % 32}"
            for p in pins
        )
        return tuple(
            canonical_resource(v)
            for v in (
                self.encoder_counter,
                self.position_counter,
                self.pulse_counter,
                self.pulse_counter_partner,
                *pins,
                *lines,
                self.output_terminal,
            )
        )


@dataclass(frozen=True)
class EncoderProgram:
    """One preloaded frame and its bounded sweep, independent of GUI waveforms.

    Parameters
    ----------
    ao_channels : tuple of AnalogOutput
        All channels belong to one AO timing engine and have equal frame lengths.
    pulses : tuple of DigitalPulse
        Exactly one camera pulse and at least one illumination pulse. All lines
        belong to the AO device's port 0, which this task reserves in its entirety.
    encoder_terminal : str
        Rising-edge position trigger input on the AO device.
    inhibit_line : str
        Separate static digital line wired to an independent output inhibit.
        Wiring and host-fault behavior must be electrically qualified.
    inhibit_level : bool
        Physical level that inhibits illumination and new camera triggers.
    counters : tuple of EdgeCounter
        Position and physical frame-launch loopback counters are mandatory.
        A camera exposure-output counter is optional for DAQ-only bench work.
    sample_rate_hz : float
        Fixed AO clock rate; DO receives the AO clock directly.
    expected_frames : int
        Finite digital sample budget divided by samples per frame. AO remains
        retriggerable until the source is inhibited and the tasks are stopped.
    minimum_trigger_interval_ns : int
        Shortest allowed source interval, not an average frame period.
    rearm_margin_ns : int
        Positive interval reserved after waveform playback; measurement must
        establish that this margin is sufficient for the installed hardware.
    camera_min_interval_ns : int
        Minimum camera trigger interval for the selected mode/readout settings.
    input_filter_ns : int, optional
        Hardware debounce width for encoder start and feedback counters; zero
        leaves filtering disabled. Qualify both high and low pulse widths on
        the installed wiring before enabling. Filtered counts are not raw counts.
    """

    ao_channels: tuple[AnalogOutput, ...]
    pulses: tuple[DigitalPulse, ...]
    encoder_terminal: str
    inhibit_line: str
    inhibit_level: bool
    counters: tuple[EdgeCounter, ...]
    sample_rate_hz: float
    expected_frames: int
    minimum_trigger_interval_ns: int
    rearm_margin_ns: int
    camera_min_interval_ns: int
    input_filter_ns: int = 0
    quadrature_source: QuadratureFrameSource | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "input_filter_ns",
            _integer(self.input_filter_ns, "input_filter_ns", 0),
        )
        for name, kind in (
            ("ao_channels", AnalogOutput),
            ("pulses", DigitalPulse),
            ("counters", EdgeCounter),
        ):
            values = tuple(getattr(self, name))
            if not values or any(not isinstance(item, kind) for item in values):
                raise TypeError(f"{name} requires nonempty {kind.__name__} records")
            object.__setattr__(self, name, values)
        rate = _number(self.sample_rate_hz, "sample_rate_hz")
        if rate <= 0:
            raise ValueError("Sample rate must be positive")
        object.__setattr__(self, "sample_rate_hz", rate)
        for name in (
            "expected_frames",
            "minimum_trigger_interval_ns",
            "rearm_margin_ns",
            "camera_min_interval_ns",
        ):
            object.__setattr__(self, name, _integer(getattr(self, name), name, 1))
        if self.input_filter_ns >= self.minimum_trigger_interval_ns:
            raise ValueError("Input filter must be shorter than the trigger interval")
        if self.expected_frames >= 2**32:
            raise ValueError("Sweep count exceeds the unwrapped 32-bit counter range")
        if not isinstance(self.inhibit_level, bool):
            raise TypeError("Inhibit polarity must be explicitly boolean")
        source = _resource(
            self.encoder_terminal, r"(?:PFI|PXI_Trig)\d+", "encoder input"
        )
        inhibit = _resource(self.inhibit_line, r"port\d+/line\d+", "inhibit line")
        object.__setattr__(self, "encoder_terminal", "/" + source)
        object.__setattr__(self, "inhibit_line", inhibit)
        channels = [canonical_resource(item.channel) for item in self.ao_channels]
        if len(set(channels)) != len(channels):
            raise ValueError("AO channel aliases must not repeat")
        board = canonical_resource(self.device)
        if any(channel.split("/")[0] != board for channel in channels):
            raise ValueError("Encoder output requires one AO timing engine")
        if canonical_resource(source).split("/")[0] != board:
            raise ValueError("Encoder input must belong to the AO device")
        if len({len(item.samples) for item in self.ao_channels}) != 1:
            raise ValueError("Every AO channel must have the same frame length")
        lines = [canonical_resource(item.line) for item in self.pulses]
        if len(set(lines)) != len(lines):
            raise ValueError("Each output line must have one unambiguous pulse")
        if any(line.rsplit("/", 1)[0] != board + "/port0" for line in lines):
            raise ValueError("Digital outputs must use the AO device's port 0")
        if sum(item.role == "camera" for item in self.pulses) != 1 or not any(
            item.role == "illumination" for item in self.pulses
        ):
            raise ValueError("A camera pulse and an illumination gate are required")
        camera_pulse = next(pulse for pulse in self.pulses if pulse.role == "camera")
        camera_width_ns = (
            (camera_pulse.stop_sample - camera_pulse.start_sample) * 1e9 / rate
        )
        if self.input_filter_ns >= camera_width_ns:
            raise ValueError("Input filter must preserve the camera feedback pulse")
        if any(item.stop_sample >= self.samples_per_frame for item in self.pulses):
            raise ValueError("Digital pulses must leave a dark final sample")
        if canonical_resource(inhibit).rsplit("/", 1)[0] == board + "/port0":
            raise ValueError("Static inhibit cannot share the waveform output port")
        roles = [item.role for item in self.counters]
        inputs = [canonical_resource(item.terminal) for item in self.counters]
        counter_names = [canonical_resource(item.counter) for item in self.counters]
        if (
            len(set(roles)) != len(roles)
            or len(set(counter_names)) != len(counter_names)
            or len(set(inputs)) != len(inputs)
            or not {"position", "frame_launch"}.issubset(roles)
        ):
            raise ValueError(
                "Independent position and launch counter inputs are required"
            )
        if self.minimum_trigger_interval_ns < max(
            self.frame_duration_ns + self.rearm_margin_ns, self.camera_min_interval_ns
        ):
            raise ValueError(
                "Trigger interval violates waveform/rearm or camera timing"
            )
        if self.samples_per_frame * self.expected_frames > 2**63 - 1:
            raise ValueError("Finite digital sample budget is too large")
        source = self.quadrature_source
        if source is not None:
            if not isinstance(source, QuadratureFrameSource):
                raise TypeError("quadrature_source requires a QuadratureFrameSource")
            if any(
                canonical_resource(c.counter) in source.resources for c in self.counters
            ):
                raise ValueError(
                    "Frame source counters cannot double as feedback monitors"
                )
            bus = source.output_terminal.rsplit("/", 1)[1].lower()
            position = next(c for c in self.counters if c.role == "position")
            if any(
                t.rsplit("/", 1)[1].lower() != bus
                for t in (self.encoder_terminal, position.terminal)
            ):
                raise ValueError(
                    "Position monitor and AO input must receive the source PXI line"
                )
            if self.expected_frames > 1_000_000:
                raise ValueError(
                    "Quadrature position evidence is bounded to one million frames"
                )
            if (
                source.first_distance_um is not None
                and 4
                * (source.first_distance_um + self.expected_frames * source.spacing_um)
                / source.cycle_um
                >= 2**31
            ):
                raise ValueError(
                    "Quadrature position evidence would exceed its signed counter range"
                )

    @property
    def device(self) -> str:
        """Return the single analog/digital waveform device name."""
        return self.ao_channels[0].channel.split("/")[0]

    @property
    def do_port(self) -> str:
        """Return the entire digital port reserved by the waveform task."""
        return self.device + "/port0"

    @property
    def samples_per_frame(self) -> int:
        """Return the common AO and DO frame length."""
        return len(self.ao_channels[0].samples)

    @property
    def frame_duration_ns(self) -> int:
        """Round playback duration upward, never discarding fractional time."""
        return ceil(
            Fraction(self.samples_per_frame * 1_000_000_000)
            / Fraction(str(self.sample_rate_hz))
        )

    @property
    def digital_samples(self) -> tuple[int, ...]:
        """Pack physical port-bit positions into one immutable frame."""
        values = [0] * self.samples_per_frame
        for pulse in self.pulses:
            mask = 1 << int(pulse.line.rsplit("line", 1)[1])
            for sample in range(pulse.start_sample, pulse.stop_sample):
                values[sample] |= mask
        return tuple(values)

    @property
    def resources(self) -> tuple[str, ...]:
        """Return canonical channel/port/counter/terminal ownership requests."""
        names = [
            *(item.channel for item in self.ao_channels),
            self.do_port,
            self.inhibit_line,
            self.encoder_terminal,
            *(item.counter for item in self.counters),
            *(item.terminal for item in self.counters),
            *(self.quadrature_source.resources if self.quadrature_source else ()),
        ]
        return tuple(dict.fromkeys(canonical_resource(name) for name in names))

    def to_dict(self) -> dict[str, Any]:
        """Return a versioned specification suitable for a bench-run artifact."""
        fields = asdict(self)
        if not self.input_filter_ns:
            fields.pop("input_filter_ns")  # Preserve existing unfiltered identities.
        if self.quadrature_source is None:
            fields.pop("quadrature_source")
        return {"schema_version": 1, **fields}

    def fingerprint(self) -> str:
        """Bind channel order, wiring, samples, safe states, and timing by SHA-256."""
        payload = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> EncoderProgram:
        """Load schema version 1 and reject missing, extra, or malformed fields."""
        fields = dict(value)
        version = fields.pop("schema_version", None)
        if isinstance(version, bool) or not isinstance(version, int) or version != 1:
            raise ValueError("Unsupported encoder program schema version")
        for name, constructor in (
            ("ao_channels", AnalogOutput),
            ("pulses", DigitalPulse),
            ("counters", EdgeCounter),
        ):
            fields[name] = tuple(constructor(**entry) for entry in fields[name])
        if fields.get("quadrature_source") is not None:
            fields["quadrature_source"] = QuadratureFrameSource(
                **fields["quadrature_source"]
            )
        return cls(**fields)
