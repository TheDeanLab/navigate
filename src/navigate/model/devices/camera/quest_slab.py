# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Read-only Quest 2 slab checks; software validation is not bench qualification."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from numbers import Real
from typing import Any


class DCAMRestartRefused(RuntimeError):
    """The shared DCAM runtime was left untouched before a restart."""


QUEST_PROPERTIES = (
    "sensor_mode",
    "readout_speed",
    "readout_direction",
    "binning",
    "subarray_mode",
    "subarray_hpos",
    "subarray_vpos",
    "subarray_hsize",
    "subarray_vsize",
    "image_width",
    "image_height",
    "image_pixel_type",
    "bits_per_channel",
    "image_row_bytes",
    "image_frame_bytes",
    "buffer_pixel_type",
    "buffer_row_bytes",
    "buffer_frame_bytes",
    "buffer_top_offset",
    "exposure_time",
    "readout_time",
    "trigger_source",
    "trigger_active",
    "trigger_mode",
    "trigger_polarity",
    "trigger_delay",
    "minimum_trigger_interval",
    "minimum_trigger_blank",
    "cyclic_trigger_period",
)

PHYSICAL_EVIDENCE = (
    (
        "Correlated encoder, accepted DAQ launch, camera trigger and exposure traces "
        "at the requested settings and interval, including endpoint and busy tests."
    ),
    (
        "Full-frame sustained capture and writer stress test with exact frame counts, "
        "pixel integrity, deliberate overrun detection and recovery."
    ),
    (
        "Measured rolling-row timing, illumination overlap, motion blur and affine "
        "calibration for each view, speed, direction and sample height."
    ),
    "Qualified ASI/NI electrical routing and an implemented physical sweep adapter.",
)


@dataclass(frozen=True)
class QuestReadbacks:
    """Installed identity and checked property values from an existing connection.

    Missing or failed values remain ``None`` with an error; configuration defaults
    and published camera rates are never substituted. Values use DCAM units
    (seconds for timing). ``stable_copy`` describes software adapter support only.
    """

    camera_model: str | None
    camera_id: str | None
    transport: str | None
    api_version: str | None
    driver_version: str | None
    camera_version: str | None
    properties: tuple[tuple[str, float | None], ...]
    errors: tuple[str, ...] = ()
    stable_copy: bool = False
    copy_method: str | None = None

    def __post_init__(self) -> None:
        entries = tuple(tuple(pair) for pair in self.properties)
        if len({pair[0] for pair in entries}) != len(entries):
            raise ValueError("Camera readbacks contain duplicate property names.")
        for name, value in entries:
            if not isinstance(name, str) or not name:
                raise ValueError("Camera property names must be nonempty strings.")
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, Real)
                or not math.isfinite(value)
            ):
                raise ValueError(f"Camera property {name} must be finite or missing.")
        object.__setattr__(self, "properties", entries)
        object.__setattr__(self, "errors", tuple(self.errors))
        if not isinstance(self.stable_copy, bool):
            raise TypeError("Stable-copy support must be explicit boolean evidence.")
        if any(not isinstance(error, str) for error in self.errors):
            raise TypeError("Camera readback errors must be immutable text.")
        for name in (
            "camera_model",
            "camera_id",
            "transport",
            "api_version",
            "driver_version",
            "camera_version",
            "copy_method",
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be text or missing.")

    def to_dict(self) -> dict[str, Any]:
        """Return a detached, JSON-compatible evidence record."""
        return asdict(self)

    def fingerprint(self) -> str:
        """Bind installed identity, every readback and adapter copy semantics."""
        payload = self.to_dict()
        payload["properties"] = sorted(self.properties)
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, allow_nan=False).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True)
class QuestSlabReadiness:
    """Exact-setting software result, with physical acceptance still pending."""

    readbacks: QuestReadbacks
    settings_digest: str
    software_ready: bool
    physical_ready: bool
    blockers: tuple[str, ...]
    pending_evidence: tuple[str, ...]
    requested_period_ns: int
    required_min_interval_ns: int | None

    def __post_init__(self) -> None:
        if self.physical_ready is not False:
            raise ValueError("This software report cannot certify physical readiness.")

    def to_dict(self) -> dict[str, Any]:
        """Return a detached report suitable for a preview or acquisition manifest."""
        return asdict(self)


def _nanoseconds(value: int, name: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be integer nanoseconds.")
    if value < 0 or (not allow_zero and value == 0):
        raise ValueError(f"{name} is outside the supported range.")
    return value


def evaluate_quest_slab(
    readbacks: QuestReadbacks,
    *,
    frame_period_ns: int,
    exposure_time_ns: int | None = None,
    safety_margin_ns: int = 0,
    expected_settings_digest: str | None = None,
) -> QuestSlabReadiness:
    """Validate full-chip CoaXPress area settings without modifying a camera.

    The installed minimum trigger interval is authoritative for overlapping
    exposure/readout. Their durations are not blindly added. The maximum of the
    reported minimum interval, readout and exposure is a conservative software
    floor; electrical timing and row overlap require separate measured evidence.
    """
    _nanoseconds(frame_period_ns, "Frame period")
    _nanoseconds(safety_margin_ns, "Safety margin", allow_zero=True)
    if exposure_time_ns is not None:
        _nanoseconds(exposure_time_ns, "Exposure time")
    if not isinstance(readbacks, QuestReadbacks):
        raise TypeError("Quest readiness requires checked QuestReadbacks.")
    blockers = list(readbacks.errors)
    for name in (
        "camera_model",
        "camera_id",
        "transport",
        "api_version",
        "driver_version",
        "camera_version",
    ):
        value = getattr(readbacks, name)
        if not isinstance(value, str) or not value.strip():
            blockers.append(f"Missing installed {name} readback.")
    if (readbacks.camera_model or "").strip().upper() != "C15550-22UP":
        blockers.append("The installed camera model must identify Quest 2 C15550-22UP.")
    bus = (readbacks.transport or "").strip().lower().replace("-", "").replace(" ", "")
    if bus not in ("coaxpress", "cxp"):
        blockers.append("The installed transport must explicitly identify CoaXPress.")
    if not readbacks.stable_copy or readbacks.copy_method != "dcambuf_copyframe":
        blockers.append(
            "Enable the SDK-owned dcambuf_copyframe receipt path while idle."
        )
    values = dict(readbacks.properties)
    for name in QUEST_PROPERTIES:
        if values.get(name) is None:
            blockers.append(f"Missing checked {name} readback.")
    exact = {
        "sensor_mode": 1,
        "readout_speed": 2,
        "binning": 1,
        "subarray_hpos": 0,
        "subarray_vpos": 0,
        "subarray_hsize": 4096,
        "subarray_vsize": 2304,
        "image_width": 4096,
        "image_height": 2304,
        "image_pixel_type": 2,
        "buffer_pixel_type": 2,
        "bits_per_channel": 16,
        "trigger_source": 2,
        "trigger_active": 1,
        "trigger_mode": 1,
        "trigger_polarity": 2,
        "trigger_delay": 0,
    }
    for name, expected in exact.items():
        if values.get(name) is not None and values[name] != expected:
            blockers.append(f"{name} must read back {expected}; got {values[name]}.")
    for name in ("subarray_mode", "readout_direction"):
        if values.get(name) is not None and values[name] not in (1, 2):
            blockers.append(f"Unsupported {name} readback: {values[name]}.")
    for prefix in ("image", "buffer"):
        row, frame = values.get(f"{prefix}_row_bytes"), values.get(
            f"{prefix}_frame_bytes"
        )
        offset = values.get("buffer_top_offset") if prefix == "buffer" else 0
        if row is not None and (row != int(row) or row < 8192):
            blockers.append(f"Invalid {prefix} row-byte layout.")
        if (
            frame is not None
            and row is not None
            and offset is not None
            and (
                frame != int(frame)
                or offset != int(offset)
                or offset < 0
                or frame < offset + 2303 * row + 8192
            )
        ):
            blockers.append(f"Invalid {prefix} frame-byte layout.")
    required = None
    timing = [
        values.get(name)
        for name in ("minimum_trigger_interval", "readout_time", "exposure_time")
    ]
    positive_timing = [value for value in timing if value is not None and value > 0]
    if len(positive_timing) == len(timing):
        required = math.ceil(max(positive_timing) * 1_000_000_000) + safety_margin_ns
        if frame_period_ns < required:
            blockers.append(
                f"Requested frame period is below the {required} ns "
                "installed timing floor."
            )
    else:
        blockers.append(
            "Exposure, readout and minimum trigger interval must be positive."
        )
    for name in ("minimum_trigger_blank", "cyclic_trigger_period"):
        value = values.get(name)
        if value is not None and value < 0:
            blockers.append(f"Invalid negative {name} readback.")
    actual_exposure = values.get("exposure_time")
    if exposure_time_ns is not None and actual_exposure is not None:
        actual_ns = round(actual_exposure * 1_000_000_000)
        if actual_ns != exposure_time_ns:
            blockers.append("Requested exposure differs from the installed readback.")
    digest = readbacks.fingerprint()
    if expected_settings_digest is not None and expected_settings_digest != digest:
        blockers.append("Camera identity/settings changed since the reviewed snapshot.")
    return QuestSlabReadiness(
        readbacks,
        digest,
        not blockers,
        False,
        tuple(blockers),
        PHYSICAL_EVIDENCE,
        frame_period_ns,
        required,
    )
