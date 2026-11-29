# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Pure selected-mode throughput arithmetic and bounded acquisition evidence.

The Yooka manual's Mono10p/Mono12p pixels are contiguous packed data; Mono10 and
Mono12 transfer 16-bit values. PixelSize describes meaningful sensor bits, not
wire occupancy. None of these calculations establishes a supported frame rate,
installed link capacity, stable copying, or physical acquisition readiness.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
from numbers import Integral
from typing import Any, cast

from navigate.model.frame_pipeline import FrameStream

_FORMATS = {
    "Mono8": (8, 8),
    "Mono10": (10, 16),
    "Mono10p": (10, 10),
    "Mono12": (12, 16),
    "Mono12p": (12, 12),
}
_DTYPE_BYTES = {"uint8": 1, "uint16": 2}
_MAX_INTEGER = 2**63 - 1
_MAX_STREAMS = 1024
_MAX_ISSUES = 256


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError(f"{name} must be an integer")
    value = int(value)
    if not minimum <= value <= _MAX_INTEGER:
        raise ValueError(f"{name} must be between {minimum} and {_MAX_INTEGER}")
    return int(value)


def _fingerprint(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError("Settings fingerprint must be a lowercase SHA256 digest")
    return value


def _ratio(value: Fraction) -> dict[str, int | float]:
    return {
        "numerator": value.numerator,
        "denominator": value.denominator,
        "value": float(value),
    }


@dataclass(frozen=True)
class YookaThroughputBudget:
    """One explicit image mode, cadence, and per-camera buffer allocation.

    Parameters
    ----------
    width_px, height_px : int
        Selected image dimensions; this calculator does not qualify sensor ROIs.
    pixel_format : {'Mono8', 'Mono10', 'Mono10p', 'Mono12', 'Mono12p'}
        Exact manual format. Legacy ``Packed`` names are not aliases for ``p``.
    wire_bits_per_pixel : int
        Explicit wire occupancy: 8, 16, 10, 16, or 12 respectively. No rate or
        occupancy is inferred from meaningful sensor depth alone.
    storage_dtype : {'uint8', 'uint16'}
        Unpacked host/storage dtype. It must hold every meaningful pixel bit;
        explicit Mono8-to-uint16 expansion is accounted for rather than ignored.
    frame_period_ns, camera_count : int
        Requested period and simultaneous identical image streams. The period
        is a user input, not a claimed camera capability or measured interval.
    ring_capacity, owned_capacity, writer_capacity : int
        Per-camera frame capacities. Writer entries retain owned-pool leases;
        they are not additional image allocations. Headrooms are independent
        upper bounds and must not be added to claim a combined stall tolerance.
    max_buffer_bytes : int
        Aggregate image-buffer bound. An excessive budget remains inspectable
        through ``fits_memory=False``; this is not an allocation request.
    wire_row_stride_bytes, host_row_stride_bytes : int, optional
        Explicit known padding. Without a wire stride, contiguous packed pixels
        occupy ``ceil(width * height * wire_bits / 8)`` bytes per frame. Host
        buffers default to tightly packed rows of the unpacked storage dtype.
    wire_frame_payload_bytes : int, optional
        Known frame payload size including any payload padding, at least the
        pixel/row-stride size. Link framing and filesystem overhead are otherwise
        excluded; this calculator never guesses a CLHS line efficiency.
    wire_capacity_bytes_per_s : int, optional
        Explicit aggregate payload capacity. Omission means unknown capacity,
        not unlimited bandwidth. No card count or link bandwidth is inferred.
    """

    width_px: int
    height_px: int
    pixel_format: str
    wire_bits_per_pixel: int
    storage_dtype: str
    frame_period_ns: int
    camera_count: int
    ring_capacity: int
    owned_capacity: int
    writer_capacity: int
    max_buffer_bytes: int
    wire_row_stride_bytes: int | None = None
    host_row_stride_bytes: int | None = None
    wire_frame_payload_bytes: int | None = None
    wire_capacity_bytes_per_s: int | None = None
    schema_version: int = 1

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("Unsupported Yooka throughput budget version")
        if not isinstance(self.pixel_format, str) or self.pixel_format not in _FORMATS:
            raise ValueError("Unsupported Yooka pixel format")
        if (
            not isinstance(self.storage_dtype, str)
            or self.storage_dtype not in _DTYPE_BYTES
        ):
            raise ValueError("Storage dtype must be unpacked uint8 or uint16")
        for name in (
            "width_px",
            "height_px",
            "wire_bits_per_pixel",
            "frame_period_ns",
            "camera_count",
            "ring_capacity",
            "owned_capacity",
            "writer_capacity",
            "max_buffer_bytes",
        ):
            object.__setattr__(self, name, _integer(getattr(self, name), name, 1))
        for name in (
            "wire_row_stride_bytes",
            "host_row_stride_bytes",
            "wire_frame_payload_bytes",
            "wire_capacity_bytes_per_s",
        ):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _integer(value, name, 1))
        meaningful_bits, wire_bits = _FORMATS[self.pixel_format]
        if self.wire_bits_per_pixel != wire_bits:
            raise ValueError("Wire occupancy disagrees with the exact pixel format")
        if 8 * _DTYPE_BYTES[self.storage_dtype] < meaningful_bits:
            raise ValueError("Storage dtype cannot represent the selected pixel depth")
        if self.camera_count > _MAX_STREAMS:
            raise ValueError("Camera count exceeds the bounded evidence stream limit")
        if self.writer_capacity > self.owned_capacity:
            raise ValueError("Writer leases exceed the owned image pool")
        minimum_wire_row = (self.width_px * wire_bits + 7) // 8
        if (
            self.wire_row_stride_bytes is not None
            and self.wire_row_stride_bytes < minimum_wire_row
        ):
            raise ValueError("Wire row stride is smaller than its pixel payload")
        minimum_host_row = self.width_px * _DTYPE_BYTES[self.storage_dtype]
        if (
            self.host_row_stride_bytes is not None
            and self.host_row_stride_bytes < minimum_host_row
        ):
            raise ValueError("Host row stride is smaller than its unpacked pixels")
        if (
            self.wire_frame_payload_bytes is not None
            and self.wire_frame_payload_bytes < self.minimum_wire_bytes_per_frame
        ):
            raise ValueError("Wire frame payload is smaller than its declared layout")
        if (
            max(
                self.wire_bytes_per_frame,
                self.host_bytes_per_frame,
                self.stored_bytes_per_frame,
                self.memory_bytes,
            )
            > _MAX_INTEGER
        ):
            raise ValueError("Selected image allocation exceeds signed 64-bit sizes")

    @property
    def meaningful_bits(self) -> int:
        """Return sensor bit depth, independently of wire byte alignment."""
        return _FORMATS[self.pixel_format][0]

    @property
    def minimum_wire_bytes_per_frame(self) -> int:
        """Return pixel and declared row-padding bytes before frame padding."""
        if self.wire_row_stride_bytes is not None:
            return self.wire_row_stride_bytes * self.height_px
        return (self.width_px * self.height_px * self.wire_bits_per_pixel + 7) // 8

    @property
    def wire_bytes_per_frame(self) -> int:
        """Return selected per-camera wire payload bytes, excluding unknown framing."""
        return self.wire_frame_payload_bytes or self.minimum_wire_bytes_per_frame

    @property
    def host_bytes_per_frame(self) -> int:
        """Return unpacked per-camera DMA buffer bytes including declared row stride."""
        return self.height_px * (
            self.host_row_stride_bytes
            or self.width_px * _DTYPE_BYTES[self.storage_dtype]
        )

    @property
    def stored_bytes_per_frame(self) -> int:
        """Return tight unpacked pixel bytes written per camera frame."""
        return self.width_px * self.height_px * _DTYPE_BYTES[self.storage_dtype]

    def _rate(self, frame_bytes: int) -> Fraction:
        return Fraction(
            frame_bytes * self.camera_count * 1_000_000_000, self.frame_period_ns
        )

    @property
    def wire_bytes_per_second(self) -> Fraction:
        """Return exact aggregate selected payload demand, not protocol line rate."""
        return self._rate(self.wire_bytes_per_frame)

    @property
    def host_bytes_per_second(self) -> Fraction:
        """Return exact aggregate unpacked host-buffer input demand."""
        return self._rate(self.host_bytes_per_frame)

    @property
    def write_bytes_per_second(self) -> Fraction:
        """Return exact aggregate uncompressed pixel write demand."""
        return self._rate(self.stored_bytes_per_frame)

    @property
    def minimum_copy_bytes_per_second(self) -> Fraction:
        """Return one full host read plus one owned-buffer write per frame."""
        return self.host_bytes_per_second + self.write_bytes_per_second

    @property
    def memory_bytes(self) -> int:
        """Return aggregate ring plus owned pixels; writer leases do not add copies."""
        return self.camera_count * (
            self.ring_capacity * self.host_bytes_per_frame
            + self.owned_capacity * self.stored_bytes_per_frame
        )

    @property
    def fits_memory(self) -> bool:
        """Whether the selected image allocations fit their explicit bound."""
        return self.memory_bytes <= self.max_buffer_bytes

    @property
    def wire_capacity_ok(self) -> bool | None:
        """Compare demand with explicit aggregate payload capacity, when supplied."""
        return (
            None
            if self.wire_capacity_bytes_per_s is None
            else self.wire_bytes_per_second <= self.wire_capacity_bytes_per_s
        )

    @property
    def ring_headroom_ns(self) -> int:
        """Upper bound on full empty-ring capacity at the selected cadence."""
        return self.ring_capacity * self.frame_period_ns

    @property
    def owned_headroom_ns(self) -> int:
        """Upper bound on empty owned-pool capacity at the selected cadence."""
        return self.owned_capacity * self.frame_period_ns

    @property
    def writer_headroom_ns(self) -> int:
        """Upper bound on empty writer-queue capacity; it shares the owned pool."""
        return self.writer_capacity * self.frame_period_ns

    def fingerprint(self) -> str:
        """Bind evidence to every selected representation, cadence and buffer bound."""
        return hashlib.sha256(
            json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe inputs and exact ratio numerators/denominators."""
        return {
            "settings": asdict(self),
            "settings_fingerprint": self.fingerprint(),
            "meaningful_bits": self.meaningful_bits,
            "wire_bytes_per_frame": self.wire_bytes_per_frame,
            "host_bytes_per_frame": self.host_bytes_per_frame,
            "stored_bytes_per_frame": self.stored_bytes_per_frame,
            "wire_bytes_per_second": _ratio(self.wire_bytes_per_second),
            "host_bytes_per_second": _ratio(self.host_bytes_per_second),
            "write_bytes_per_second": _ratio(self.write_bytes_per_second),
            "minimum_copy_bytes_per_second": _ratio(self.minimum_copy_bytes_per_second),
            "memory_bytes": self.memory_bytes,
            "fits_memory": self.fits_memory,
            "wire_capacity_ok": self.wire_capacity_ok,
            "ring_headroom_ns": self.ring_headroom_ns,
            "owned_headroom_ns": self.owned_headroom_ns,
            "writer_headroom_ns": self.writer_headroom_ns,
            "physical_ready": False,
            "limits": (
                "Payload/image buffers only; unknown link framing, filesystem "
                "overhead, library memory and measured camera capabilities "
                "are excluded."
            ),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> YookaThroughputBudget:
        """Load only the strict selected-settings schema, not derived report fields."""
        if not isinstance(value, Mapping) or set(value) != set(
            cls.__dataclass_fields__
        ):
            raise ValueError("Invalid Yooka throughput settings fields")
        return cls(**dict(value))


@dataclass(frozen=True)
class YookaStreamEvidence:
    """Bounded independent counts and buffer maxima for one camera epoch.

    Unknown independent observations remain ``None``. Counts must describe the
    same measurement window and unique received/written frames, never reused
    ring-slot numbers. Highwater values include every owned or active buffer.
    """

    stream: FrameStream
    expected_frames: int
    received_frames: int
    written_frames: int
    position_events: int | None = None
    frame_launches: int | None = None
    camera_frames: int | None = None
    ring_highwater: int | None = None
    owned_highwater: int | None = None
    writer_highwater: int | None = None
    missing_frames: int = 0
    rejected_triggers: int = 0
    duplicate_frames: int = 0
    overwritten_frames: int = 0
    corrupt_frames: int = 0
    checkpointed: bool = False
    cleanup_complete: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.stream, FrameStream):
            raise TypeError("Evidence requires an explicit FrameStream")
        if any(
            len(getattr(self.stream, name)) > 512
            for name in ("acquisition_id", "sweep_id", "camera_id")
        ):
            raise ValueError("Evidence stream identifier exceeds its bounded length")
        _integer(self.stream.attempt_id, "attempt_id")
        for name in (
            "expected_frames",
            "received_frames",
            "written_frames",
            "missing_frames",
            "rejected_triggers",
            "duplicate_frames",
            "overwritten_frames",
            "corrupt_frames",
        ):
            object.__setattr__(
                self,
                name,
                _integer(
                    getattr(self, name), name, 1 if name == "expected_frames" else 0
                ),
            )
        for name in (
            "position_events",
            "frame_launches",
            "camera_frames",
            "ring_highwater",
            "owned_highwater",
            "writer_highwater",
        ):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _integer(value, name))
        for name in ("checkpointed", "cleanup_complete"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be boolean")


@dataclass(frozen=True)
class YookaThroughputEvidence:
    """One common elapsed window for a bounded set of simultaneous camera streams.

    ``capture_elapsed_ns`` and ``storage_elapsed_ns`` are wall intervals covering
    the entire respective measurement, including the last accepted frame or
    durable checkpoint. They are not sums of active callback time. Observed
    rates are average payload rates over those windows, not a cadence proof.
    """

    settings_fingerprint: str
    streams: tuple[YookaStreamEvidence, ...]
    capture_elapsed_ns: int
    storage_elapsed_ns: int
    stored_pixel_bytes: int
    provenance: str = "synthetic"
    evidence_reference: str | None = None
    schema_version: int = 1

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("Unsupported Yooka throughput evidence version")
        _fingerprint(self.settings_fingerprint)
        if (
            not isinstance(self.streams, (tuple, list))
            or not 1 <= len(self.streams) <= _MAX_STREAMS
        ):
            raise ValueError("Evidence requires a bounded nonempty stream sequence")
        streams = tuple(self.streams)
        if any(not isinstance(stream, YookaStreamEvidence) for stream in streams):
            raise TypeError("Invalid per-camera throughput evidence")
        if len({stream.stream for stream in streams}) != len(streams) or len(
            {stream.stream.camera_id for stream in streams}
        ) != len(streams):
            raise ValueError("Evidence requires distinct camera stream identities")
        object.__setattr__(self, "streams", streams)
        for name in ("capture_elapsed_ns", "storage_elapsed_ns", "stored_pixel_bytes"):
            object.__setattr__(
                self,
                name,
                _integer(
                    getattr(self, name), name, 0 if name == "stored_pixel_bytes" else 1
                ),
            )
        if self.provenance not in ("synthetic", "physical"):
            raise ValueError("Evidence provenance must be synthetic or physical")
        if self.evidence_reference is not None and (
            not isinstance(self.evidence_reference, str)
            or not self.evidence_reference.strip()
            or len(self.evidence_reference) > 4096
        ):
            raise ValueError("Evidence reference must be bounded nonempty text")

    def to_dict(self) -> dict[str, Any]:
        """Return detached counters and identities suitable for JSON storage."""
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> YookaThroughputEvidence:
        """Load a strict bounded record without reconstructing per-frame arrays."""
        if not isinstance(value, Mapping) or set(value) != set(
            cls.__dataclass_fields__
        ):
            raise ValueError("Invalid Yooka throughput evidence fields")
        raw_streams = value["streams"]
        if not isinstance(raw_streams, (list, tuple)) or not (
            1 <= len(raw_streams) <= _MAX_STREAMS
        ):
            raise ValueError("Evidence requires a bounded nonempty stream sequence")
        streams = []
        for raw_stream in raw_streams:
            if not isinstance(raw_stream, Mapping) or set(raw_stream) != set(
                YookaStreamEvidence.__dataclass_fields__
            ):
                raise ValueError("Invalid per-camera throughput evidence fields")
            raw_identity = raw_stream["stream"]
            if not isinstance(raw_identity, Mapping) or set(raw_identity) != set(
                FrameStream.__dataclass_fields__
            ):
                raise ValueError("Invalid throughput stream identity fields")
            item: dict[str, Any] = dict(cast(Mapping[str, Any], raw_stream))
            identity: dict[str, Any] = dict(cast(Mapping[str, Any], raw_identity))
            item["stream"] = FrameStream(**identity)
            streams.append(YookaStreamEvidence(**item))
        selected = dict(value)
        selected["streams"] = tuple(streams)
        return cls(**selected)


@dataclass(frozen=True)
class YookaThroughputRequirements:
    """Explicit software evidence thresholds, never camera specification limits."""

    minimum_capture_ns: int = 60_000_000_000
    minimum_frames_per_camera: int = 1000
    minimum_free_slots: int = 1

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            object.__setattr__(
                self,
                name,
                _integer(
                    getattr(self, name), name, 0 if name == "minimum_free_slots" else 1
                ),
            )


@dataclass(frozen=True)
class YookaThroughputReport:
    """Software-only accounting and capacity findings; no execution authorization."""

    settings_fingerprint: str
    evidence_complete: bool
    issues: tuple[str, ...]
    omitted_issue_count: int
    observed_host_bytes_per_second: Fraction
    observed_write_bytes_per_second: Fraction
    free_headroom_ns: tuple[tuple[str, int | None, int | None, int | None], ...]

    @property
    def physical_ready(self) -> bool:
        """Electrical, image-quality and installed-driver acceptance remain separate."""
        return False

    def to_dict(self) -> dict[str, Any]:
        """Return detached machine-readable evidence findings and exact rates."""
        return {
            "schema_version": 1,
            "settings_fingerprint": self.settings_fingerprint,
            "evidence_complete": self.evidence_complete,
            "physical_ready": False,
            "issues": list(self.issues),
            "omitted_issue_count": self.omitted_issue_count,
            "observed_host_bytes_per_second": _ratio(
                self.observed_host_bytes_per_second
            ),
            "observed_write_bytes_per_second": _ratio(
                self.observed_write_bytes_per_second
            ),
            "free_headroom_ns": [
                {"camera_id": camera, "ring": ring, "owned": owned, "writer": writer}
                for camera, ring, owned, writer in self.free_headroom_ns
            ],
        }


def evaluate_yooka_throughput(
    budget: YookaThroughputBudget,
    evidence: YookaThroughputEvidence,
    requirements: YookaThroughputRequirements | None = None,
) -> YookaThroughputReport:
    """Check selected settings, loss accounting, sustained rates and spare capacity.

    All evidence is supplied explicitly; this pure evaluator opens no camera,
    infers no missing counters, and reads no purported measurement files. Even
    complete evidence marked physical cannot enable physical acquisition here.
    """
    if not isinstance(budget, YookaThroughputBudget) or not isinstance(
        evidence, YookaThroughputEvidence
    ):
        raise TypeError("Expected a throughput budget and bounded evidence")
    requirements = (
        YookaThroughputRequirements() if requirements is None else requirements
    )
    if not isinstance(requirements, YookaThroughputRequirements):
        raise TypeError("Expected explicit throughput requirements")
    issues: list[str] = []
    issue_count = 0

    def issue(message: str) -> None:
        nonlocal issue_count
        issue_count += 1
        if len(issues) < _MAX_ISSUES:
            issues.append(message)

    if evidence.settings_fingerprint != budget.fingerprint():
        issue("Selected settings fingerprint does not match the evidence")
    if len(evidence.streams) != budget.camera_count:
        issue("Evidence does not cover the selected simultaneous camera count")
    if (
        len({item.stream.acquisition_id for item in evidence.streams}) != 1
        or len({item.stream.attempt_id for item in evidence.streams}) != 1
    ):
        issue("Camera observations do not belong to one common acquisition attempt")
    if not budget.fits_memory:
        issue("Image buffers exceed the selected memory bound")
    if budget.wire_capacity_ok is False:
        issue("Selected payload demand exceeds the declared wire capacity")
    if evidence.capture_elapsed_ns < requirements.minimum_capture_ns:
        issue("Capture duration is shorter than the explicit qualification requirement")
    if evidence.provenance == "physical" and evidence.evidence_reference is None:
        issue("Physical-labelled evidence lacks a measurement reference")
    heads = []
    expected_pixel_bytes = 0
    received_host_bytes = 0
    expected_counts = {item.expected_frames for item in evidence.streams}
    if len(expected_counts) != 1:
        issue("Simultaneous cameras have inconsistent expected frame counts")
    for item in evidence.streams:
        camera = item.stream.camera_id
        if item.expected_frames < requirements.minimum_frames_per_camera:
            issue(f"{camera}: too few expected frames for the explicit requirement")
        if (
            evidence.capture_elapsed_ns
            < (item.expected_frames - 1) * budget.frame_period_ns
        ):
            issue(f"{camera}: capture window cannot contain the selected frame cadence")
        for name in (
            "position_events",
            "frame_launches",
            "camera_frames",
            "received_frames",
            "written_frames",
        ):
            if getattr(item, name) != item.expected_frames:
                issue(f"{camera}: {name} does not reconcile with expected frames")
        for name in (
            "missing_frames",
            "rejected_triggers",
            "duplicate_frames",
            "overwritten_frames",
            "corrupt_frames",
        ):
            if getattr(item, name):
                issue(f"{camera}: nonzero {name}")
        if not item.checkpointed:
            issue(f"{camera}: durable writer checkpoint is missing")
        if not item.cleanup_complete:
            issue(f"{camera}: device/buffer cleanup is incomplete")
        if (
            item.writer_highwater is not None
            and item.owned_highwater is not None
            and item.writer_highwater > item.owned_highwater
        ):
            issue(f"{camera}: writer highwater exceeds its shared owned-pool highwater")
        free = []
        for name, capacity in (
            ("ring", budget.ring_capacity),
            ("owned", budget.owned_capacity),
            ("writer", budget.writer_capacity),
        ):
            highwater = getattr(item, name + "_highwater")
            if highwater is None:
                issue(f"{camera}: {name} buffer highwater is unknown")
                free.append(None)
            else:
                available = capacity - highwater
                if highwater == 0 and item.received_frames:
                    issue(f"{camera}: {name} highwater contradicts received images")
                if highwater > capacity:
                    issue(f"{camera}: {name} buffer highwater exceeds capacity")
                if available < requirements.minimum_free_slots:
                    issue(f"{camera}: {name} buffer has insufficient spare slots")
                free.append(max(0, available) * budget.frame_period_ns)
        heads.append((camera, free[0], free[1], free[2]))
        expected_pixel_bytes += item.written_frames * budget.stored_bytes_per_frame
        received_host_bytes += item.received_frames * budget.host_bytes_per_frame
    if evidence.stored_pixel_bytes != expected_pixel_bytes:
        issue("Stored pixel bytes do not match acknowledged frame payloads")
    host_rate = Fraction(
        received_host_bytes * 1_000_000_000, evidence.capture_elapsed_ns
    )
    write_rate = Fraction(
        evidence.stored_pixel_bytes * 1_000_000_000, evidence.storage_elapsed_ns
    )
    if host_rate < budget.host_bytes_per_second:
        issue("Observed average host payload rate is below selected demand")
    if write_rate < budget.write_bytes_per_second:
        issue("Observed average pixel write rate is below selected demand")
    return YookaThroughputReport(
        budget.fingerprint(),
        not issue_count,
        tuple(issues),
        max(0, issue_count - _MAX_ISSUES),
        host_rate,
        write_rate,
        tuple(heads),
    )
