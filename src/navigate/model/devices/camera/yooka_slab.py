# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Installed Yooka settings and software checks, separate from physical acceptance.

Feature names follow the Yooka camera manual v5.0.0. The live frame-rate upper
bound is a mode-dependent software ceiling, not a measured external-trigger
acceptance interval. The adapter does not substitute advertised rates for it.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from numbers import Real
from typing import Any, Union

from navigate.tools.yooka_throughput import YookaThroughputBudget

Scalar = Union[str, int, float, bool, None]


class YookaReadinessError(RuntimeError):
    """Preserve shared ownership when a selector query cannot restore its state."""

    def __init__(
        self,
        message: str,
        *,
        recovery_required: bool,
        recover: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(message)
        self.recovery_required = recovery_required
        self.recover = recover


YOOKA_PROPERTIES = (
    "DeviceVendorName",
    "DeviceModelName",
    "DeviceSerialNumber",
    "DeviceFirmwareVersion",
    "SensorWidth",
    "SensorHeight",
    "Width",
    "Height",
    "OffsetX",
    "OffsetY",
    "BinningHorizontal",
    "BinningVertical",
    "PixelFormat",
    "AcquisitionMode",
    "TriggerSelector",
    "TriggerMode",
    "TriggerSource",
    "TriggerActivation",
    "TriggerOverlap",
    "TriggerDelay",
    "ExposureMode",
    "ExposureTime",
    "ptDeviceState",
    "ptImageSource",
)

PENDING_EVIDENCE = (
    (
        "Installed camera, both Apollo cards, firmware/driver/producer versions and "
        "complete logical-stream topology, including deliberate link/card faults."
    ),
    (
        "Correlated accepted DAQ launches, camera triggers and exposure traces at "
        "the selected format, exposure, overlap, rate and endpoints."
    ),
    (
        "Sustained full-frame pixel integrity, exact saved counts, buffer high-water "
        "marks and storage throughput with deliberate overrun and recovery tests."
    ),
    (
        "Moving-bead/PSF, overlap and global-shutter illumination calibration for "
        "each view, motion direction and height; qualified physical sweep adapter."
    ),
)


def _entries(value: Any, label: str) -> tuple[tuple[str, Scalar], ...]:
    entries = tuple(tuple(pair) for pair in value)
    if any(len(pair) != 2 for pair in entries):
        raise ValueError(f"{label} entries require names and scalar values")
    names = [pair[0] for pair in entries]
    if any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError(f"{label} names must be nonempty strings")
    if len(set(names)) != len(names):
        raise ValueError(f"{label} names must be unique")
    for _, item in entries:
        if item is not None and not isinstance(item, (str, int, float, bool)):
            raise TypeError(f"{label} values must be JSON scalars")
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError(f"{label} numeric values must be finite")
    return entries


@dataclass(frozen=True)
class YookaReadbacks:
    """Immutable idle-camera evidence; missing readings remain explicitly absent.

    Parameters
    ----------
    properties : tuple
        Exact named GenICam readings. Exposure and trigger delay use microseconds.
    transport : tuple
        Installed producer/consumer identifiers and stream/buffer limits.
    frame_rate_max_hz : float, optional
        Live ``AcquisitionFrameRate.maximum`` for the current camera settings.
    stable_copy : bool
        Software ownership support, independent of measured copy throughput.
    errors : tuple
        Missing or failed readings; never replaced with configuration defaults.
    """

    properties: tuple[tuple[str, Scalar], ...]
    transport: tuple[tuple[str, Scalar], ...]
    frame_rate_max_hz: float | None = None
    stable_copy: bool = False
    errors: tuple[str, ...] = ()
    acquisition_start_trigger_mode: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "properties", _entries(self.properties, "Property"))
        object.__setattr__(self, "transport", _entries(self.transport, "Transport"))
        rate = self.frame_rate_max_hz
        if rate is not None and (
            isinstance(rate, bool)
            or not isinstance(rate, Real)
            or not math.isfinite(rate)
            or rate <= 0
        ):
            raise ValueError("The installed frame-rate ceiling must be positive")
        if type(self.stable_copy) is not bool:
            raise TypeError("Stable-copy support must be boolean")
        errors = tuple(self.errors)
        if any(not isinstance(item, str) for item in errors):
            raise TypeError("Readback errors must contain text")
        object.__setattr__(self, "errors", errors)
        if self.acquisition_start_trigger_mode is not None and not isinstance(
            self.acquisition_start_trigger_mode, str
        ):
            raise TypeError("AcquisitionStart trigger mode must be text or missing")

    def to_dict(self) -> dict[str, Any]:
        """Return detached JSON-compatible evidence."""
        value = asdict(self)
        value["property_units"] = {"ExposureTime": "us", "TriggerDelay": "us"}
        return value

    def fingerprint(self) -> str:
        """Bind installed identity, mode, geometry, timing and transport settings."""
        value = self.to_dict()
        value["properties"] = sorted(self.properties)
        value["transport"] = sorted(self.transport)
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, allow_nan=False).encode("utf-8")
        ).hexdigest()


def read_yooka_readbacks(
    connection: Any,
    *,
    timing_nodes: Mapping[str, str] | None = None,
    acquisition_start_trigger_mode: str | None = None,
) -> YookaReadbacks:
    """Read an existing transport under its shared lock without changing nodes.

    ``timing_nodes`` is reserved for future verified vendor extensions. Unknown
    mappings are rejected rather than interpreting configuration as evidence.
    """
    if timing_nodes:
        raise ValueError("No Yooka timing-node extensions have been verified")
    with connection.lock:
        if connection.running:
            raise RuntimeError("Stop camera acquisition before reading slab settings")
        values, errors = connection.read_nodes(YOOKA_PROPERTIES)
        errors = (
            [f"{name}: {detail}" for name, detail in errors.items()]
            if isinstance(errors, Mapping)
            else list(errors)
        )
        rate = None
        try:
            description = connection.describe_node("AcquisitionFrameRate")
            rate = description.get("maximum")
            if isinstance(rate, bool) or not isinstance(rate, Real) or rate <= 0:
                raise ValueError("Missing positive AcquisitionFrameRate maximum")
            if not math.isfinite(rate):
                raise ValueError("Invalid AcquisitionFrameRate maximum")
            rate = float(rate)
        except Exception as exc:  # noqa: BLE001 - preserve failed vendor readbacks
            errors.append(f"AcquisitionFrameRate maximum: {exc}")
            rate = None
        info = dict(connection.transport_info)
        return YookaReadbacks(
            properties=tuple((name, values.get(name)) for name in YOOKA_PROPERTIES),
            transport=tuple(info.items()),
            frame_rate_max_hz=rate,
            stable_copy=info.get("stable_copy") is True,
            errors=tuple(errors),
            acquisition_start_trigger_mode=acquisition_start_trigger_mode,
        )


@dataclass(frozen=True)
class YookaSlabReadiness:
    """Exact-setting software result that cannot certify physical acquisition."""

    readbacks: YookaReadbacks
    settings_digest: str
    software_ready: bool
    physical_ready: bool
    blockers: tuple[str, ...]
    pending_evidence: tuple[str, ...]
    requested_period_ns: int
    required_min_interval_ns: int | None
    throughput: YookaThroughputBudget | None = None
    external_trigger_min_interval_ns: None = None
    camera_family: str = "Yooka 21F"

    def __post_init__(self) -> None:
        if self.physical_ready is not False:
            raise ValueError("Software readbacks cannot certify physical readiness")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe report with measured acceptance explicitly absent."""
        value = asdict(self)
        value["readbacks"] = self.readbacks.to_dict()
        value["throughput"] = (
            self.throughput.to_dict() if self.throughput is not None else None
        )
        return value


def _integer(value: Any, name: str, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def evaluate_yooka_slab(
    readbacks: YookaReadbacks,
    *,
    frame_period_ns: int,
    exposure_time_ns: int | None = None,
    safety_margin_ns: int = 0,
    expected_settings_digest: str | None = None,
    ring_capacity: int = 8,
    owned_capacity: int = 8,
    writer_capacity: int = 8,
    max_buffer_bytes: int = 512 * 1024 * 1024,
) -> YookaSlabReadiness:
    """Check full-chip, unpacked, timed-exposure settings without device writes.

    The software period floor uses the installed mode's live rate ceiling and
    exposure. Electrical captures must still establish external trigger acceptance
    and overlap behavior. Full-rate transport is never inferred from a CTI file,
    camera model or expected number of Apollo cards.
    """
    if not isinstance(readbacks, YookaReadbacks):
        raise TypeError("Yooka readiness requires YookaReadbacks")
    _integer(frame_period_ns, "Frame period")
    _integer(safety_margin_ns, "Safety margin", 0)
    if exposure_time_ns is not None:
        _integer(exposure_time_ns, "Exposure time")
    for name, value in (
        ("Ring capacity", ring_capacity),
        ("Owned capacity", owned_capacity),
        ("Writer capacity", writer_capacity),
        ("Buffer budget", max_buffer_bytes),
    ):
        _integer(value, name)
    if writer_capacity > owned_capacity:
        raise ValueError("Writer capacity cannot exceed the owned pool")
    values, transport = dict(readbacks.properties), dict(readbacks.transport)
    blockers = list(readbacks.errors)
    for name in YOOKA_PROPERTIES:
        if values.get(name) is None:
            blockers.append(f"Missing checked {name} readback")
    for name in ("DeviceVendorName", "DeviceSerialNumber", "DeviceFirmwareVersion"):
        if not isinstance(values.get(name), str) or not str(values[name]).strip():
            blockers.append(f"Missing installed {name} identity")
    model = values.get("DeviceModelName")
    if (
        not isinstance(model, str)
        or "".join(character.lower() for character in model if character.isalnum())
        != "yooka21f"
    ):
        blockers.append("Installed model must identify Yooka 21F")
    exact = {
        "SensorWidth": 5120,
        "SensorHeight": 4096,
        "Width": 5120,
        "Height": 4096,
        "OffsetX": 0,
        "OffsetY": 0,
        "BinningHorizontal": 1,
        "BinningVertical": 1,
        "AcquisitionMode": "Continuous",
        "TriggerSelector": "FrameStart",
        "TriggerMode": "On",
        "TriggerActivation": "RisingEdge",
        "TriggerDelay": 0,
        "ExposureMode": "Timed",
        "ptDeviceState": "Idle",
        "ptImageSource": "Sensor",
    }
    for name, expected in exact.items():
        actual = values.get(name)
        if actual != expected or isinstance(actual, bool):
            blockers.append(f"{name} must read back {expected!r}; got {actual!r}")
    if values.get("TriggerSource") not in ("Line0", "LinkTrigger0"):
        blockers.append("FrameStart must use Line0 or LinkTrigger0")
    if values.get("TriggerOverlap") not in ("Off", "Readout"):
        blockers.append("Unsupported TriggerOverlap readback")
    if readbacks.acquisition_start_trigger_mode != "Off":
        blockers.append("AcquisitionStart trigger must be independently confirmed Off")
    if not readbacks.stable_copy:
        blockers.append("The camera requires producer-owned stable-copy support")
    if transport.get("stream_count") != 1 or isinstance(
        transport.get("stream_count"), bool
    ):
        blockers.append("A single complete logical image stream is required")
    for name in ("cti_path", "api_version", "producer_version"):
        if not isinstance(transport.get(name), str) or not str(transport[name]).strip():
            blockers.append(f"Missing installed {name} transport identity")
    minimum_buffers = transport.get("minimum_buffers")
    if type(minimum_buffers) is not int or minimum_buffers < 1:
        blockers.append("Missing valid producer minimum buffer count")
    elif ring_capacity < minimum_buffers:
        blockers.append("Requested ring is smaller than the producer minimum")
    period_floor = None
    exposure = values.get("ExposureTime")
    if (
        isinstance(exposure, bool)
        or not isinstance(exposure, (float, int))
        or exposure <= 0
    ):
        blockers.append("ExposureTime must be positive microseconds")
    elif not math.isfinite(exposure * 1000):
        blockers.append("ExposureTime cannot be represented in nanoseconds")
    else:
        confirmed_ns = math.ceil(exposure * 1000)
        if exposure_time_ns is not None and not math.isclose(
            exposure * 1000, exposure_time_ns, rel_tol=0, abs_tol=0.5
        ):
            blockers.append("Requested exposure differs from installed ExposureTime")
        if readbacks.frame_rate_max_hz is not None and not math.isfinite(
            1e9 / readbacks.frame_rate_max_hz
        ):
            blockers.append("Frame-rate ceiling cannot be represented as a period")
        elif readbacks.frame_rate_max_hz is not None:
            period_floor = (
                max(confirmed_ns, math.ceil(1e9 / readbacks.frame_rate_max_hz))
                + safety_margin_ns
            )
            if frame_period_ns < period_floor:
                blockers.append(
                    "Requested period is below the live software timing floor"
                )
    if readbacks.frame_rate_max_hz is None:
        blockers.append("Missing live AcquisitionFrameRate maximum")
    budget = None
    pixel_format = values.get("PixelFormat")
    formats = {
        "Mono8": (8, "uint8"),
        "Mono10": (16, "uint16"),
        "Mono12": (16, "uint16"),
    }
    if pixel_format not in formats:
        blockers.append(
            "Initial Yooka adapter requires unpacked Mono8, Mono10 or Mono12"
        )
    else:
        wire_bits, dtype = formats[pixel_format]
        try:
            width = _integer(values.get("Width"), "Width")
            height = _integer(values.get("Height"), "Height")
            payload = _integer(transport.get("payload_size"), "Producer payload_size")
            if transport.get("payload_source") not in (
                "GenTL stream payload_size",
                "remote PayloadSize",
            ):
                raise ValueError("Missing checked producer payload source")
            if payload != width * height * (wire_bits // 8):
                raise ValueError(
                    "Producer payload must be exactly one complete unpacked image"
                )
            budget = YookaThroughputBudget(
                width_px=width,
                height_px=height,
                pixel_format=pixel_format,
                wire_bits_per_pixel=wire_bits,
                storage_dtype=dtype,
                frame_period_ns=frame_period_ns,
                camera_count=1,
                ring_capacity=ring_capacity,
                owned_capacity=owned_capacity,
                writer_capacity=writer_capacity,
                max_buffer_bytes=max_buffer_bytes,
                wire_frame_payload_bytes=payload,
            )
            if not budget.fits_memory:
                blockers.append("Camera ring and owned frames exceed the buffer budget")
        except (TypeError, ValueError) as exc:
            blockers.append(str(exc))
    digest = readbacks.fingerprint()
    if expected_settings_digest is not None and expected_settings_digest != digest:
        blockers.append("Installed Yooka settings changed after confirmation")
    return YookaSlabReadiness(
        readbacks=readbacks,
        settings_digest=digest,
        software_ready=not blockers,
        physical_ready=False,
        blockers=tuple(dict.fromkeys(blockers)),
        pending_evidence=PENDING_EVIDENCE,
        requested_period_ns=frame_period_ns,
        required_min_interval_ns=period_floor,
        throughput=budget,
    )
