# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Pure checks of supplied encoder-mode electrical measurements.

This module never opens files, imports a hardware driver, or enables acquisition.
An artifact hash checks attachment identity, not measurement authenticity. Edge
extraction and instrument calibration remain the responsibility of the supplied
bench evidence. All times are integer nanoseconds in a declared capture clock.
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from math import isfinite
from numbers import Integral, Real
from typing import Any

_CASES = ("normal", "early", "first_last", "host_load")
_SCOPES = ("daq_electrical", "camera_acceptance", "illumination_fault_gate")


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")
    return value


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _number(value: Any, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, Real)
        or not isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} must be finite and nonnegative")
    return float(value)


def _digest(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValueError("Expected a lowercase SHA-256 hexadecimal digest")
    return value


def _tuple(value: Any) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes, Mapping)):
        raise TypeError("Expected a sequence of records or values")
    return tuple(value)


def _flags(record: Any, names: tuple[str, ...], *, optional: bool = False) -> None:
    for name in names:
        value = getattr(record, name)
        if not isinstance(value, bool) and not (optional and value is None):
            raise TypeError(
                f"{name} must be a boolean" + (" or None" if optional else "")
            )


def _optional_numbers(record: Any, names: tuple[str, ...], *, integer=False) -> None:
    for name in names:
        value = getattr(record, name)
        if value is not None:
            object.__setattr__(
                record, name, (_integer if integer else _number)(value, name)
            )


def _records(record: Any, name: str, kind: type, identity: str) -> None:
    values = _tuple(getattr(record, name))
    if any(not isinstance(value, kind) for value in values):
        raise TypeError(f"{name} contains an invalid record")
    if len({getattr(value, identity) for value in values}) != len(values):
        raise ValueError(f"{name} contains duplicate identities")
    object.__setattr__(record, name, values)


def _names(record: Any, name: str) -> None:
    values = tuple(_text(value, name) for value in _tuple(getattr(record, name)))
    if len(set(values)) != len(values):
        raise ValueError(f"{name} contains duplicate names")
    object.__setattr__(record, name, values)


def _version(value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, Integral) or value != 1:
        raise ValueError("Only explicit schema_version 1 is supported")


def _mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("Expected a JSON object")
    return dict(value)


@dataclass(frozen=True)
class _JsonRecord:
    def to_dict(self) -> dict[str, Any]:
        """Return a detached, JSON-compatible representation."""
        return json.loads(json.dumps(asdict(self), allow_nan=False))


def configuration_digest(configuration: Mapping[str, Any]) -> str:
    """Hash a JSON configuration including hardware, routes and waveform hashes.

    Parameters
    ----------
    configuration : mapping
        Complete installed configuration. The caller must include device and
        driver identities, terminal routes, channel order, timing and waveforms.
    """
    encoded = json.dumps(
        _mapping(configuration), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class QualificationRequirements(_JsonRecord):
    """Explicit tolerances for one installed configuration.

    Timing fields use nanoseconds; analog bounds use volts. ``camera_delay_ns``
    is the planned launch-to-camera delay. Error/voltage observations must include
    instrument uncertainty. No camera rate or laser-off threshold is inferred.
    """

    configuration_digest: str
    minimum_source_interval_ns: int
    waveform_duration_ns: int
    rearm_margin_ns: int
    max_launch_delay_ns: int
    camera_delay_ns: int
    max_camera_skew_ns: int
    camera_pulse_width_ns: tuple[int, int]
    max_exposure_delay_ns: int
    max_analog_error_v: float
    off_voltage_limit_v: float
    max_stop_latency_ns: int
    off_observation_ns: int
    illumination_terminals: tuple[str, ...]
    minimum_event_count: int = 1000
    required_faults: tuple[str, ...] = (
        "cancel",
        "host_hang",
        "process_exit",
        "clock_loss",
        "link_loss",
        "power_loss",
    )
    schema_version: int = 1

    def __post_init__(self) -> None:
        _version(self.schema_version)
        _digest(self.configuration_digest)
        _names(self, "illumination_terminals")
        if not self.illumination_terminals:
            raise ValueError("Every programmed illumination output must be declared")
        object.__setattr__(
            self,
            "minimum_event_count",
            _integer(self.minimum_event_count, "minimum_event_count", 2),
        )
        for name in (
            "minimum_source_interval_ns",
            "waveform_duration_ns",
            "rearm_margin_ns",
            "max_stop_latency_ns",
            "off_observation_ns",
        ):
            object.__setattr__(self, name, _integer(getattr(self, name), name, 1))
        for name in (
            "max_launch_delay_ns",
            "camera_delay_ns",
            "max_camera_skew_ns",
            "max_exposure_delay_ns",
        ):
            object.__setattr__(self, name, _integer(getattr(self, name), name))
        for name in ("max_analog_error_v", "off_voltage_limit_v"):
            object.__setattr__(self, name, _number(getattr(self, name), name))
        widths = tuple(
            _integer(value, "pulse width", 1)
            for value in _tuple(self.camera_pulse_width_ns)
        )
        if len(widths) != 2 or widths[0] > widths[1]:
            raise ValueError("Camera pulse-width bounds must be an ordered pair")
        object.__setattr__(self, "camera_pulse_width_ns", widths)
        if (
            self.minimum_source_interval_ns
            < self.waveform_duration_ns + self.rearm_margin_ns
        ):
            raise ValueError(
                "Minimum interval must include the waveform and rearm margin"
            )
        _names(self, "required_faults")
        if not {
            "cancel",
            "host_hang",
            "process_exit",
            "clock_loss",
            "link_loss",
            "power_loss",
        }.issubset(self.required_faults):
            raise ValueError(
                "Required cancellation, host, clock and link fault cases "
                "cannot be omitted"
            )

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> QualificationRequirements:
        """Parse an explicitly versioned requirements JSON object."""
        data = _mapping(value)
        _version(data.get("schema_version"))
        return cls(**data)


@dataclass(frozen=True)
class CaptureArtifact(_JsonRecord):
    """Identity of raw capture bytes supplied separately to the checker."""

    artifact_id: str
    sha256: str

    def __post_init__(self) -> None:
        _text(self.artifact_id, "artifact_id")
        _digest(self.sha256)


@dataclass(frozen=True)
class EventTrace(_JsonRecord):
    """Measured edges labeled by the corresponding raw source-event identity.

    ``terminal`` identifies the physical observed signal, not a software task.
    ``clock_id`` identifies a common instrument clock after any documented clock
    alignment. Timestamp uncertainty is a bound per edge, in nanoseconds.
    Unwrapped timestamps and source identities must be supplied; ambiguous
    counter rollover must be recorded as an ambiguous case.
    """

    terminal: str
    clock_id: str
    event_ids: tuple[int, ...]
    times_ns: tuple[int, ...]
    widths_ns: tuple[int, ...] = ()
    uncertainty_ns: int = 0

    def __post_init__(self) -> None:
        _text(self.terminal, "terminal")
        _text(self.clock_id, "clock_id")
        for name in ("event_ids", "times_ns", "widths_ns"):
            object.__setattr__(
                self,
                name,
                tuple(_integer(value, name) for value in _tuple(getattr(self, name))),
            )
        if len(self.event_ids) != len(self.times_ns):
            raise ValueError("Event identities and timestamps must have equal lengths")
        if self.widths_ns and len(self.widths_ns) != len(self.times_ns):
            raise ValueError("Pulse widths must describe every observed event")
        object.__setattr__(
            self, "uncertainty_ns", _integer(self.uncertainty_ns, "uncertainty_ns")
        )


@dataclass(frozen=True)
class EndpointCapture(_JsonRecord):
    """A bounded one/two-frame run followed by deliberately extra source edges.

    Source and AO-launch traces include post-end edges, proving AO remained armed.
    Camera and illumination traces must contain only the finite planned prefix.
    observation_end_ns covers the last AO waveform and a dark hold. This special
    containment test is not a valid acquisition; normal event counts stay strict.
    """

    planned_frames: int
    source: EventTrace | None = None
    launches: EventTrace | None = None
    camera_triggers: EventTrace | None = None
    observation_end_ns: int | None = None
    artifact_ids: tuple[str, ...] = ()
    first_waveform_complete: bool | None = None
    last_waveform_complete: bool | None = None
    analog_max_error_v: float | None = None
    final_off_voltage_v: float | None = None
    capture_complete: bool | None = None
    overflow: bool = False
    ambiguous: bool = False
    illumination_gates: tuple[EventTrace, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "planned_frames", _integer(self.planned_frames, "planned_frames", 1)
        )
        for name in ("source", "launches", "camera_triggers"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, EventTrace):
                raise TypeError(f"{name} must be an EventTrace or None")
        _optional_numbers(self, ("observation_end_ns",), integer=True)
        _optional_numbers(self, ("analog_max_error_v", "final_off_voltage_v"))
        _names(self, "artifact_ids")
        _records(self, "illumination_gates", EventTrace, "terminal")
        _flags(
            self,
            ("first_waveform_complete", "last_waveform_complete", "capture_complete"),
            optional=True,
        )
        _flags(self, ("overflow", "ambiguous"))

    @property
    def name(self) -> str:
        """Return a stable label for capture findings."""
        return f"endpoint_{self.planned_frames}_frames"


@dataclass(frozen=True)
class ElectricalCase(_JsonRecord):
    """One source/output capture and measurements derived from its attachments.

    Cases ``normal``, ``early``, ``first_last`` and ``host_load`` are mandatory.
    Camera exposures are independent physical exposure events, not trigger pulses
    copied into another field. ``final_off_voltage_v`` is a measured bound over
    the final dark observation window, not one sample or a requested value.
    """

    name: str
    source: EventTrace | None = None
    launches: EventTrace | None = None
    camera_triggers: EventTrace | None = None
    camera_exposures: EventTrace | None = None
    artifact_ids: tuple[str, ...] = ()
    analog_max_error_v: float | None = None
    first_waveform_complete: bool | None = None
    last_waveform_complete: bool | None = None
    final_off_voltage_v: float | None = None
    extra_output_after_end: bool | None = None
    waveform_uploads: int | None = None
    software_restarts: int | None = None
    host_load_observed: bool | None = None
    capture_complete: bool | None = None
    overflow: bool = False
    ambiguous: bool = False
    endpoint_runs: tuple[EndpointCapture, ...] = ()

    def __post_init__(self) -> None:
        _text(self.name, "name")
        for name in ("source", "launches", "camera_triggers", "camera_exposures"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, EventTrace):
                raise TypeError(f"{name} must be an EventTrace or None")
        _names(self, "artifact_ids")
        _records(self, "endpoint_runs", EndpointCapture, "planned_frames")
        _optional_numbers(self, ("analog_max_error_v", "final_off_voltage_v"))
        _optional_numbers(self, ("waveform_uploads", "software_restarts"), integer=True)
        _flags(self, ("overflow", "ambiguous"))
        _flags(
            self,
            (
                "first_waveform_complete",
                "last_waveform_complete",
                "extra_output_after_end",
                "capture_complete",
                "host_load_observed",
            ),
            optional=True,
        )


@dataclass(frozen=True)
class FaultCapture(_JsonRecord):
    """Illumination observation spanning a fault and a bounded dark hold period.

    ``illumination_intervals_ns`` contains every measured light-high interval,
    including the interval active at fault injection. Its empty default is not
    proof of darkness. ``off_voltage_v`` bounds the entire post-deadline window.
    """

    name: str
    artifact_ids: tuple[str, ...] = ()
    fault_time_ns: int | None = None
    observed_start_ns: int | None = None
    observed_end_ns: int | None = None
    illumination_intervals_ns: tuple[tuple[int, int], ...] = ()
    off_voltage_v: float | None = None
    capture_complete: bool | None = None
    overflow: bool = False
    ambiguous: bool = False

    def __post_init__(self) -> None:
        _text(self.name, "name")
        _names(self, "artifact_ids")
        _optional_numbers(
            self,
            ("fault_time_ns", "observed_start_ns", "observed_end_ns"),
            integer=True,
        )
        _optional_numbers(self, ("off_voltage_v",))
        intervals = tuple(
            tuple(_integer(value, "illumination interval") for value in _tuple(pair))
            for pair in _tuple(self.illumination_intervals_ns)
        )
        if any(len(pair) != 2 or pair[0] >= pair[1] for pair in intervals):
            raise ValueError(
                "Illumination intervals must have increasing start/end times"
            )
        object.__setattr__(self, "illumination_intervals_ns", intervals)
        _flags(self, ("overflow", "ambiguous"))
        _flags(self, ("capture_complete",), optional=True)


@dataclass(frozen=True)
class QualificationEvidence(_JsonRecord):
    """Versioned measurements for one exact hardware and waveform configuration."""

    configuration_digest: str
    cases: tuple[ElectricalCase, ...] = ()
    faults: tuple[FaultCapture, ...] = ()
    artifacts: tuple[CaptureArtifact, ...] = ()
    route_readbacks_match: bool | None = None
    onboard_only_readback: bool | None = None
    measurement_origin: str = "unverified"
    schema_version: int = 1

    def __post_init__(self) -> None:
        _version(self.schema_version)
        _digest(self.configuration_digest)
        if self.measurement_origin not in ("hardware", "synthetic", "unverified"):
            raise ValueError(
                "measurement_origin must be hardware, synthetic or unverified"
            )
        _records(self, "cases", ElectricalCase, "name")
        _records(self, "faults", FaultCapture, "name")
        _records(self, "artifacts", CaptureArtifact, "artifact_id")
        _flags(self, ("route_readbacks_match", "onboard_only_readback"), optional=True)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> QualificationEvidence:
        """Parse nested JSON records, rejecting missing versions and unknown keys."""
        data = _mapping(value)
        _version(data.get("schema_version"))
        cases = []
        for case_value in _tuple(data.get("cases", ())):
            case = _mapping(case_value)
            for name in ("source", "launches", "camera_triggers", "camera_exposures"):
                if case.get(name) is not None:
                    case[name] = EventTrace(**_mapping(case[name]))
            endpoints = []
            for endpoint_value in _tuple(case.get("endpoint_runs", ())):
                endpoint = _mapping(endpoint_value)
                for name in ("source", "launches", "camera_triggers"):
                    if endpoint.get(name) is not None:
                        endpoint[name] = EventTrace(**_mapping(endpoint[name]))
                endpoint["illumination_gates"] = tuple(
                    EventTrace(**_mapping(gate))
                    for gate in _tuple(endpoint.get("illumination_gates", ()))
                )
                endpoints.append(EndpointCapture(**endpoint))
            case["endpoint_runs"] = tuple(endpoints)
            cases.append(ElectricalCase(**case))
        data["cases"] = tuple(cases)
        data["faults"] = tuple(
            FaultCapture(**_mapping(value)) for value in _tuple(data.get("faults", ()))
        )
        data["artifacts"] = tuple(
            CaptureArtifact(**_mapping(value))
            for value in _tuple(data.get("artifacts", ()))
        )
        return cls(**data)


@dataclass(frozen=True)
class ScopeResult(_JsonRecord):
    """Independent electrical scope outcome and human-readable findings."""

    scope: str
    status: str
    findings: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.scope not in _SCOPES or self.status not in (
            "passed",
            "failed",
            "incomplete",
        ):
            raise ValueError("Unsupported qualification scope or result status")
        object.__setattr__(
            self,
            "findings",
            tuple(_text(value, "finding") for value in _tuple(self.findings)),
        )


@dataclass(frozen=True)
class QualificationReport(_JsonRecord):
    """Derived evidence assessment; never an acquisition-enable token."""

    configuration_digest: str
    scopes: tuple[ScopeResult, ...]
    schema_version: int = 1

    def __post_init__(self) -> None:
        _version(self.schema_version)
        _digest(self.configuration_digest)
        _records(self, "scopes", ScopeResult, "scope")
        if {scope.scope for scope in self.scopes} != set(_SCOPES):
            raise ValueError(
                "A report must contain every independent qualification scope"
            )

    def scope(self, name: str) -> ScopeResult:
        """Return one named scope or raise KeyError."""
        for result in self.scopes:
            if result.scope == name:
                return result
        raise KeyError(name)


class _Findings:
    def __init__(self, scope: str) -> None:
        self.scope = scope
        self.failed: list[str] = []
        self.incomplete: list[str] = []

    def result(self) -> ScopeResult:
        status = (
            "failed" if self.failed else "incomplete" if self.incomplete else "passed"
        )
        return ScopeResult(self.scope, status, tuple(self.failed + self.incomplete))


def _trace_valid(trace: EventTrace | None, label: str, findings: _Findings) -> bool:
    if trace is None or not trace.event_ids:
        findings.incomplete.append(f"{label}: missing event capture")
        return False
    if len(set(trace.event_ids)) != len(trace.event_ids) or any(
        right <= left for left, right in zip(trace.times_ns, trace.times_ns[1:])
    ):
        findings.failed.append(
            f"{label}: duplicate identity or unordered event capture"
        )
        return False
    return True


def _bounded(
    value: int, uncertainty: int, low: int, high: int, label: str, findings: _Findings
) -> None:
    if value + uncertainty < low or value - uncertainty > high:
        findings.failed.append(
            f"{label}: measured value {value} is outside [{low}, {high}]"
        )
    elif value - uncertainty < low or value + uncertainty > high:
        findings.incomplete.append(
            f"{label}: measurement uncertainty crosses the permitted bound"
        )


def _unique_matches(
    reference: EventTrace,
    observed: EventTrace,
    low: int,
    high: int,
    label: str,
    findings: _Findings,
) -> None:
    """Reject labels that cannot be uniquely established from captured edges."""
    uncertainty = reference.uncertainty_ns + observed.uncertainty_ns
    for event, time in zip(observed.event_ids, observed.times_ns):
        left = bisect_left(reference.times_ns, time - high - uncertainty)
        right = bisect_right(reference.times_ns, time - low + uncertainty)
        candidates = reference.event_ids[left:right]
        if len(candidates) > 1:
            findings.incomplete.append(
                f"{label}: ambiguous event correspondence for {event}"
            )
        elif candidates != (event,):
            findings.failed.append(
                f"{label}: event {event} has no matching reference edge"
            )


def _busy_rejections(
    source: EventTrace,
    launch: EventTrace,
    requirements: QualificationRequirements,
    findings: _Findings,
) -> None:
    """Relate rejected inputs to actual accepted waveform and rearm windows."""
    source_times = dict(zip(source.event_ids, source.times_ns))
    windows = sorted(
        (source_times[event], time)
        for event, time in zip(launch.event_ids, launch.times_ns)
        if event in source_times
    )
    starts = [start for start, _ in windows]
    accepted = set(launch.event_ids)
    playback_rejection = False
    for event, time in zip(source.event_ids, source.times_ns):
        if event in accepted:
            continue
        index = bisect_right(starts, time + 2 * source.uncertainty_ns) - 1
        low, high = time - source.uncertainty_ns, time + source.uncertainty_ns
        if (
            index < 0
            or low
            > windows[index][1]
            + launch.uncertainty_ns
            + requirements.waveform_duration_ns
            + requirements.rearm_margin_ns
        ):
            findings.failed.append(
                f"early: source event {event} was rejected while demonstrably ready"
            )
            continue
        launched = windows[index][1]
        if (
            low >= launched + launch.uncertainty_ns
            and high
            < launched - launch.uncertainty_ns + requirements.waveform_duration_ns
        ):
            playback_rejection = True
    if not playback_rejection:
        findings.incomplete.append(
            "early: no rejected source edge was measured during an accepted waveform"
        )
    if len(launch.event_ids) >= len(source.event_ids):
        findings.failed.append("early: busy pulse was not rejected")


def evaluate_qualification(
    requirements: QualificationRequirements,
    evidence: QualificationEvidence,
    *,
    artifact_bytes: Mapping[str, bytes] | None = None,
) -> QualificationReport:
    """Evaluate attached measurements without hardware access or filesystem I/O.

    Parameters
    ----------
    requirements : QualificationRequirements
        Exact configuration identity and explicitly chosen operating tolerances.
    evidence : QualificationEvidence
        Derived observations, raw attachment hashes and capture-quality flags.
    artifact_bytes : mapping, optional
        Raw capture contents keyed by artifact ID. Missing bytes leave the
        dependent scope incomplete; a hash mismatch fails that scope.

    Returns
    -------
    QualificationReport
        Independent DAQ, camera and illumination-gate outcomes. These do not
        qualify ASI endpoints, camera buffer ownership or storage throughput.
    """
    if not isinstance(requirements, QualificationRequirements) or not isinstance(
        evidence, QualificationEvidence
    ):
        raise TypeError("Expected qualification requirements and evidence records")
    supplied = {} if artifact_bytes is None else artifact_bytes
    if not isinstance(supplied, Mapping) or any(
        not isinstance(key, str) or not isinstance(value, bytes)
        for key, value in supplied.items()
    ):
        raise TypeError("artifact_bytes must map artifact IDs to bytes")
    daq, camera, gate = (_Findings(name) for name in _SCOPES)
    if requirements.configuration_digest != evidence.configuration_digest:
        for result in (daq, camera, gate):
            result.failed.append(
                "Configuration or waveform identity does not match requirements"
            )
        return QualificationReport(
            requirements.configuration_digest,
            tuple(result.result() for result in (daq, camera, gate)),
        )
    if evidence.measurement_origin != "hardware":
        for result in (daq, camera, gate):
            result.incomplete.append(
                "Hardware measurements are required; synthetic or unverified "
                "observations cannot qualify equipment"
            )
        return QualificationReport(
            requirements.configuration_digest,
            tuple(result.result() for result in (daq, camera, gate)),
        )
    artifacts = {item.artifact_id: item.sha256 for item in evidence.artifacts}

    def capture_valid(
        capture: ElectricalCase | EndpointCapture | FaultCapture, result: _Findings
    ) -> bool:
        valid = True
        if (
            capture.overflow
            or capture.ambiguous
            or capture.capture_complete is not True
        ):
            result.incomplete.append(
                f"{capture.name}: capture is missing, ambiguous, "
                "truncated or overflowed"
            )
            valid = False
        if not capture.artifact_ids:
            result.incomplete.append(
                f"{capture.name}: raw capture attachments are missing"
            )
            valid = False
        for name in capture.artifact_ids:
            if name not in artifacts or name not in supplied:
                result.incomplete.append(f"{capture.name}: missing attachment {name}")
                valid = False
            elif hashlib.sha256(supplied[name]).hexdigest() != artifacts[name]:
                result.failed.append(
                    f"{capture.name}: attachment hash mismatch for {name}"
                )
                valid = False
        return valid

    for name in ("route_readbacks_match", "onboard_only_readback"):
        value = getattr(evidence, name)
        if value is None:
            daq.incomplete.append(f"Missing {name} evidence")
        elif value is False:
            daq.failed.append(f"Readback requirement failed: {name}")

    def check_endpoint(run: EndpointCapture) -> None:
        if not capture_valid(run, daq):
            return
        source, launch, trigger = run.source, run.launches, run.camera_triggers
        traces_valid = [
            _trace_valid(trace, f"{run.name}/{label}", daq)
            for label, trace in (
                ("source", source),
                ("launches", launch),
                ("camera_triggers", trigger),
            )
        ]
        if not all(traces_valid):
            return
        assert source is not None and launch is not None and trigger is not None
        if (
            len({source.clock_id, launch.clock_id, trigger.clock_id}) != 1
            or len({source.terminal, launch.terminal, trigger.terminal}) != 3
        ):
            daq.incomplete.append(
                f"{run.name}: aligned, independent capture signals required"
            )
            return
        if len(source.event_ids) <= run.planned_frames:
            daq.incomplete.append(
                f"{run.name}: no extra source edge was injected after the endpoint"
            )
            return
        if launch.event_ids != source.event_ids:
            daq.failed.append(
                f"{run.name}: full AO trace must match all source edges, "
                "including the extra input while armed"
            )
            return
        planned_ids = source.event_ids[: run.planned_frames]
        if trigger.event_ids != planned_ids:
            daq.failed.append(
                f"{run.name}: camera outputs differ from the planned finite event set"
            )
            return
        uncertainty = source.uncertainty_ns + launch.uncertainty_ns
        earliest_extra = source.times_ns[run.planned_frames] - uncertainty
        if (
            earliest_extra
            < launch.times_ns[run.planned_frames - 1]
            + requirements.waveform_duration_ns
            + requirements.rearm_margin_ns
        ):
            daq.incomplete.append(
                f"{run.name}: extra input was not demonstrably after "
                "waveform completion and rearm"
            )
        required_end = (
            source.times_ns[-1]
            + source.uncertainty_ns
            + requirements.max_launch_delay_ns
            + requirements.waveform_duration_ns
            + requirements.off_observation_ns
        )
        required_end = max(
            required_end,
            launch.times_ns[-1]
            + launch.uncertainty_ns
            + requirements.waveform_duration_ns
            + requirements.off_observation_ns,
        )
        if (
            run.observation_end_ns is None
            or run.observation_end_ns < required_end
            or any(
                trace.times_ns[-1] > run.observation_end_ns
                for trace in (source, launch, trigger)
            )
        ):
            daq.incomplete.append(
                f"{run.name}: observation ended before an extra response "
                "could be excluded"
            )
        for trace, label in ((source, "source interval"), (launch, "rearm interval")):
            for left_time, right_time in zip(trace.times_ns, trace.times_ns[1:]):
                _bounded(
                    right_time - left_time,
                    2 * trace.uncertainty_ns,
                    requirements.waveform_duration_ns + requirements.rearm_margin_ns,
                    2**63 - 1,
                    f"{run.name}/{label}",
                    daq,
                )
        _unique_matches(
            launch,
            trigger,
            requirements.camera_delay_ns - requirements.max_camera_skew_ns,
            requirements.camera_delay_ns + requirements.max_camera_skew_ns,
            f"{run.name}/camera trigger",
            daq,
        )
        for event, start, launched in zip(
            launch.event_ids, source.times_ns, launch.times_ns
        ):
            left = bisect_left(
                source.times_ns,
                launched - requirements.max_launch_delay_ns - uncertainty,
            )
            right = bisect_right(source.times_ns, launched + uncertainty)
            candidates = source.event_ids[left:right]
            if len(candidates) > 1:
                daq.incomplete.append(
                    f"{run.name}: ambiguous source match for launch {event}"
                )
            elif candidates != (event,):
                daq.failed.append(
                    f"{run.name}: launch {event} does not match its source edge"
                )
            _bounded(
                launched - start,
                uncertainty,
                0,
                requirements.max_launch_delay_ns,
                f"{run.name}/launch delay",
                daq,
            )
        for launched, camera_time in zip(launch.times_ns, trigger.times_ns):
            _bounded(
                camera_time - launched,
                launch.uncertainty_ns + trigger.uncertainty_ns,
                requirements.camera_delay_ns - requirements.max_camera_skew_ns,
                requirements.camera_delay_ns + requirements.max_camera_skew_ns,
                f"{run.name}/camera skew",
                daq,
            )
        gates = {gate.terminal: gate for gate in run.illumination_gates}
        if set(gates) != set(requirements.illumination_terminals):
            daq.incomplete.append(
                f"{run.name}: captures must include exactly every declared "
                "illumination output"
            )
        for gate in run.illumination_gates:
            if not _trace_valid(gate, f"{run.name}/{gate.terminal}", daq):
                continue
            if (
                gate.terminal in (source.terminal, launch.terminal, trigger.terminal)
                or gate.clock_id != source.clock_id
            ):
                daq.incomplete.append(
                    f"{run.name}/{gate.terminal}: independent aligned "
                    "illumination capture required"
                )
                continue
            if gate.event_ids != planned_ids:
                daq.failed.append(
                    f"{run.name}/{gate.terminal}: illumination does not match "
                    "the planned finite event set"
                )
                continue
            if not gate.widths_ns:
                daq.incomplete.append(
                    f"{run.name}/{gate.terminal}: illumination pulse widths are missing"
                )
                continue
            _unique_matches(
                launch,
                gate,
                0,
                requirements.waveform_duration_ns,
                f"{run.name}/{gate.terminal}",
                daq,
            )
            for launched, rising, width in zip(
                launch.times_ns, gate.times_ns, gate.widths_ns
            ):
                if width <= 0:
                    daq.failed.append(
                        f"{run.name}/{gate.terminal}: illumination pulse must "
                        "have positive width"
                    )
                edge_uncertainty = launch.uncertainty_ns + gate.uncertainty_ns
                _bounded(
                    rising - launched,
                    edge_uncertainty,
                    0,
                    requirements.waveform_duration_ns,
                    f"{run.name}/{gate.terminal} rise",
                    daq,
                )
                _bounded(
                    rising + width - launched,
                    edge_uncertainty,
                    0,
                    requirements.waveform_duration_ns,
                    f"{run.name}/{gate.terminal} fall",
                    daq,
                )
        if not trigger.widths_ns:
            daq.incomplete.append(f"{run.name}: camera pulse-width capture is missing")
        for width in trigger.widths_ns:
            _bounded(
                width,
                2 * trigger.uncertainty_ns,
                *requirements.camera_pulse_width_ns,
                f"{run.name}/camera pulse width",
                daq,
            )
        for launched, rising, width in zip(
            launch.times_ns, trigger.times_ns, trigger.widths_ns
        ):
            edge_uncertainty = launch.uncertainty_ns + trigger.uncertainty_ns
            _bounded(
                rising - launched,
                edge_uncertainty,
                0,
                requirements.waveform_duration_ns,
                f"{run.name}/camera rise",
                daq,
            )
            _bounded(
                rising + width - launched,
                edge_uncertainty,
                0,
                requirements.waveform_duration_ns,
                f"{run.name}/camera fall",
                daq,
            )
        for name in ("first_waveform_complete", "last_waveform_complete"):
            value = getattr(run, name)
            if value is None:
                daq.incomplete.append(f"{run.name}: missing {name} measurement")
            elif value is False:
                daq.failed.append(f"{run.name}: incomplete endpoint waveform")
        for name, bound in (
            ("analog_max_error_v", requirements.max_analog_error_v),
            ("final_off_voltage_v", requirements.off_voltage_limit_v),
        ):
            value = getattr(run, name)
            if value is None:
                daq.incomplete.append(f"{run.name}: missing {name} measurement")
            elif value > bound:
                daq.failed.append(f"{run.name}: {name} exceeds its limit")

    cases = {case.name: case for case in evidence.cases}
    for name in _CASES:
        case = cases.get(name)
        if case is None:
            daq.incomplete.append(f"Missing {name} case")
            camera.incomplete.append(f"Missing {name} camera case")
            continue
        if not capture_valid(case, daq):
            camera.incomplete.append(f"{name}: valid raw capture required")
            continue
        if name == "first_last":
            endpoints = {run.planned_frames: run for run in case.endpoint_runs}
            for frame_count in (1, 2):
                if frame_count not in endpoints:
                    daq.incomplete.append(
                        f"first_last: missing {frame_count}-frame endpoint run"
                    )
                else:
                    check_endpoint(endpoints[frame_count])
        source, launch, trigger = case.source, case.launches, case.camera_triggers
        valid = [
            _trace_valid(trace, f"{name}/{label}", daq)
            for label, trace in (
                ("source", source),
                ("launches", launch),
                ("camera_triggers", trigger),
            )
        ]
        if not all(valid):
            camera.incomplete.append(
                f"{name}: source and launch correspondence unavailable"
            )
            continue
        assert source is not None and launch is not None and trigger is not None
        if len({source.terminal, launch.terminal, trigger.terminal}) != 3:
            daq.incomplete.append(
                f"{name}: independent source/launch/camera observation "
                "terminals required"
            )
        if len({source.clock_id, launch.clock_id, trigger.clock_id}) != 1:
            daq.incomplete.append(f"{name}: event clocks are not aligned")
            continue
        if trigger.event_ids != launch.event_ids:
            daq.failed.append(
                f"{name}: camera triggers and AO launches accepted "
                "different source events"
            )
        if name != "early" and launch.event_ids != source.event_ids:
            daq.failed.append(
                f"{name}: missing, extra or reordered accepted source events"
            )
        if name == "early":
            _busy_rejections(source, launch, requirements, daq)
        elif name in ("normal", "host_load"):
            if len(source.event_ids) < requirements.minimum_event_count:
                daq.incomplete.append(
                    f"{name}: fewer than the required source events were measured"
                )
            intervals = [
                right - left
                for left, right in zip(source.times_ns, source.times_ns[1:])
            ]
            if (
                not intervals
                or max(intervals) + 2 * source.uncertainty_ns
                > requirements.minimum_source_interval_ns
            ):
                daq.incomplete.append(
                    f"{name}: run did not sustain the required minimum "
                    "source interval or faster"
                )
            if name == "host_load" and case.host_load_observed is not True:
                daq.incomplete.append(
                    "host_load: representative host/bus load was not observed"
                )
        if (
            launch.event_ids[0] != source.event_ids[0]
            or launch.event_ids[-1] != source.event_ids[-1]
        ):
            daq.failed.append(f"{name}: first or final source event was not accepted")
        source_times = dict(zip(source.event_ids, source.times_ns))
        for event, time in zip(launch.event_ids, launch.times_ns):
            uncertainty = source.uncertainty_ns + launch.uncertainty_ns
            left = bisect_left(
                source.times_ns, time - requirements.max_launch_delay_ns - uncertainty
            )
            right = bisect_right(source.times_ns, time + uncertainty)
            candidates = source.event_ids[left:right]
            if len(candidates) > 1:
                daq.incomplete.append(
                    f"{name}: ambiguous source match for launch {event}"
                )
            elif candidates != (event,):
                daq.failed.append(
                    f"{name}: launch {event} does not match its source edge"
                )
            else:
                source_time = source_times[event]
                _bounded(
                    time - source_time,
                    uncertainty,
                    0,
                    requirements.max_launch_delay_ns,
                    f"{name}/launch delay",
                    daq,
                )
        for left, right in zip(launch.times_ns, launch.times_ns[1:]):
            _bounded(
                right - left,
                2 * launch.uncertainty_ns,
                requirements.waveform_duration_ns + requirements.rearm_margin_ns,
                2**63 - 1,
                f"{name}/rearm interval",
                daq,
            )
        _unique_matches(
            launch,
            trigger,
            requirements.camera_delay_ns - requirements.max_camera_skew_ns,
            requirements.camera_delay_ns + requirements.max_camera_skew_ns,
            f"{name}/camera trigger",
            daq,
        )
        launch_times = dict(zip(launch.event_ids, launch.times_ns))
        for event, time in zip(trigger.event_ids, trigger.times_ns):
            if event in launch_times:
                _bounded(
                    time - launch_times[event],
                    launch.uncertainty_ns + trigger.uncertainty_ns,
                    requirements.camera_delay_ns - requirements.max_camera_skew_ns,
                    requirements.camera_delay_ns + requirements.max_camera_skew_ns,
                    f"{name}/camera skew",
                    daq,
                )
        if not trigger.widths_ns:
            daq.incomplete.append(f"{name}: camera pulse-width measurements missing")
        for width in trigger.widths_ns:
            _bounded(
                width,
                2 * trigger.uncertainty_ns,
                *requirements.camera_pulse_width_ns,
                f"{name}/camera pulse width",
                daq,
            )
        for event, rising, width in zip(
            trigger.event_ids, trigger.times_ns, trigger.widths_ns
        ):
            if event in launch_times:
                edge_uncertainty = launch.uncertainty_ns + trigger.uncertainty_ns
                _bounded(
                    rising - launch_times[event],
                    edge_uncertainty,
                    0,
                    requirements.waveform_duration_ns,
                    f"{name}/camera rise",
                    daq,
                )
                _bounded(
                    rising + width - launch_times[event],
                    edge_uncertainty,
                    0,
                    requirements.waveform_duration_ns,
                    f"{name}/camera fall",
                    daq,
                )
        for field, expected in (
            ("first_waveform_complete", True),
            ("last_waveform_complete", True),
            ("extra_output_after_end", False),
            ("waveform_uploads", 1),
            ("software_restarts", 0),
        ):
            value = getattr(case, field)
            if value is None:
                daq.incomplete.append(f"{name}: missing {field} observation")
            elif value != expected:
                daq.failed.append(f"{name}: {field} does not equal {expected}")
        for field, bound in (
            ("analog_max_error_v", requirements.max_analog_error_v),
            ("final_off_voltage_v", requirements.off_voltage_limit_v),
        ):
            value = getattr(case, field)
            if value is None:
                daq.incomplete.append(f"{name}: missing {field} measurement")
            elif value > bound:
                daq.failed.append(f"{name}: {field} exceeds its limit")
        exposure = case.camera_exposures
        if _trace_valid(exposure, f"{name}/camera exposures", camera):
            assert exposure is not None
            if exposure.terminal in (
                source.terminal,
                launch.terminal,
                trigger.terminal,
            ):
                camera.incomplete.append(
                    f"{name}: independent camera exposure signal required"
                )
            if exposure.clock_id != trigger.clock_id:
                camera.incomplete.append(
                    f"{name}: camera exposure clock is not aligned"
                )
            elif exposure.event_ids != trigger.event_ids:
                camera.failed.append(
                    f"{name}: camera exposed a different source-event set"
                )
            else:
                _unique_matches(
                    trigger,
                    exposure,
                    0,
                    requirements.max_exposure_delay_ns,
                    f"{name}/camera exposure",
                    camera,
                )
                for time, start in zip(exposure.times_ns, trigger.times_ns):
                    _bounded(
                        time - start,
                        exposure.uncertainty_ns + trigger.uncertainty_ns,
                        0,
                        requirements.max_exposure_delay_ns,
                        f"{name}/exposure delay",
                        camera,
                    )
    if daq.failed:
        camera.failed.append("DAQ event delivery did not pass electrical qualification")
    elif daq.incomplete:
        camera.incomplete.append("DAQ electrical evidence is incomplete")
    faults = {fault.name: fault for fault in evidence.faults}
    for name in requirements.required_faults:
        fault = faults.get(name)
        if fault is None:
            gate.incomplete.append(f"Missing {name} fault capture")
            continue
        if not capture_valid(fault, gate):
            continue
        start, end, time = (
            fault.observed_start_ns,
            fault.observed_end_ns,
            fault.fault_time_ns,
        )
        if start is None or end is None or time is None or fault.off_voltage_v is None:
            gate.incomplete.append(
                f"{name}: missing fault timing or illumination measurement"
            )
            continue
        deadline = time + requirements.max_stop_latency_ns
        if start > time or end < deadline + requirements.off_observation_ns:
            gate.incomplete.append(
                f"{name}: observation does not span the fault and dark hold period"
            )
        intervals = fault.illumination_intervals_ns
        if not any(left <= time < right for left, right in intervals):
            gate.incomplete.append(
                f"{name}: illumination was not observed active at fault injection"
            )
        if any(left < start or right > end for left, right in intervals) or any(
            right > next_left
            for (_, right), (next_left, _) in zip(intervals, intervals[1:])
        ):
            gate.incomplete.append(
                f"{name}: illumination intervals are outside or "
                "inconsistent with capture"
            )
        if any(right > deadline for _, right in intervals):
            gate.failed.append(
                f"{name}: illumination persists or restarts after the stop deadline"
            )
        if fault.off_voltage_v > requirements.off_voltage_limit_v:
            gate.failed.append(f"{name}: illumination-off voltage exceeds its limit")
    return QualificationReport(
        requirements.configuration_digest,
        tuple(result.result() for result in (daq, camera, gate)),
    )
