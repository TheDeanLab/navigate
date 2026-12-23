# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Pure ASI motor-scan protocol records and strict reply parsers.

No serial connection is opened here. Firmware observations and user-declared
encoder wiring remain separate. Command definitions are documented at
https://docs.asiimaging.com/commands/build and
https://docs.asiimaging.com/scan_module; synthetic fixtures are not evidence of
the physical wiring, accepted triggers, or achieved stage velocity.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from math import isfinite
from numbers import Integral, Real

#: Tiger ENC_INT_2 position events per continuous line, independent of divider.
ENC_INT_2_MAX_FRAMES = 65_534


class ScanError(RuntimeError):
    """An ASI scan capability or protocol response cannot be trusted."""


def _family(value: object) -> str:
    if not isinstance(value, str) or value.lower() not in ("tiger", "ms2000"):
        raise ScanError("Scan controller family must be tiger or ms2000")
    return value.lower()


def _axis(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Z0-9]", value) is None:
        raise ScanError(
            "Physical axis identifiers must be one uppercase letter or digit"
        )
    return value


def _address(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 1
        or not value.isascii()
        or not value.isprintable()
        or value.isspace()
    ):
        raise ScanError("Tiger card addresses must be one printable ASCII character")
    return value


def _reply(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScanError("Empty or non-text ASI response")
    if re.search(r":\s*N(?:\s*-\s*\d+)?(?:\s|$)", value):
        raise ScanError(f"ASI rejected scan command: {value.strip()}")
    return value


def _module(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScanError("Firmware module names must be nonempty strings")
    return re.sub(r"[\s_]+", "_", value.strip().upper())


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite real number")  # noqa: TRY004
    result = float(value)
    if not isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


@dataclass(frozen=True)
class ScanAxis:
    """One observed physical axis from a BUILD response.

    Parameters
    ----------
    name : str
        Physical controller axis identifier, including filterwheel digits.
    axis_type : str
        ASI axis-type character; this record does not imply scan support.
    card_address : str or None
        Tiger's address character, or None for an MS2000 axis.
    """

    name: str
    axis_type: str
    card_address: str | None

    def __post_init__(self) -> None:
        _axis(self.name)
        if (
            not isinstance(self.axis_type, str)
            or re.fullmatch(r"[a-z]", self.axis_type) is None
        ):
            raise ScanError("Axis type must be one lowercase ASI type character")
        if self.card_address is not None:
            _address(self.card_address)


def parse_build(reply: str, family: str) -> tuple[ScanAxis, ...]:
    """Parse axis identity without guessing missing addresses or list entries.

    Parameters
    ----------
    reply : str
        Complete multiline ``BU X`` response. CR, LF, and CRLF line breaks are
        accepted after transport-level framing has established completeness.
    family : {'tiger', 'ms2000'}
        Protocol family; Tiger requires the address-character list. If present,
        its hexadecimal list must agree byte-for-byte with those characters.

    Returns
    -------
    tuple of ScanAxis
        Unique axes in the reported hardware order. Nonmotor axes are retained.
    """
    family = _family(family)
    fields: dict[str, tuple[str, ...]] = {}
    pattern = re.compile(
        r"^\s*(Motor Axes|Axis Types|Axis Addr|Hex Addr|Axis Props)\s*:\s*(.*?)\s*$"
    )
    for line in _reply(reply).splitlines():
        match = pattern.fullmatch(line)
        if match:
            label, values = match.groups()
            if label in fields:
                raise ScanError(f"Duplicate BUILD field: {label}")
            fields[label] = tuple(values.split())
    names = fields.get("Motor Axes", ())
    types = fields.get("Axis Types", ())
    if not names or not types or len(types) != len(names):
        raise ScanError("BUILD requires matching nonempty axis and type lists")
    if len(set(names)) != len(names):
        raise ScanError("BUILD contains ambiguous duplicate axis identifiers")
    for label, values in fields.items():
        if len(values) != len(names):
            raise ScanError(f"BUILD {label} length does not match axes")
    if "Axis Props" in fields:
        try:
            properties = tuple(int(v) for v in fields["Axis Props"])
        except ValueError as error:
            raise ScanError("Invalid BUILD axis properties") from error
        if any(v < 0 or v > 255 for v in properties):
            raise ScanError("BUILD axis properties must fit one byte")
    if family == "ms2000":
        if "Axis Addr" in fields or "Hex Addr" in fields:
            raise ScanError("MS2000 BUILD unexpectedly contains Tiger addresses")
        return tuple(ScanAxis(name, kind, None) for name, kind in zip(names, types))
    addresses = fields.get("Axis Addr")
    if addresses is None:
        raise ScanError("Tiger BUILD requires an axis-address list")
    for address in addresses:
        _address(address)
    if "Hex Addr" in fields:
        try:
            hexadecimal = tuple(int(v, 16) for v in fields["Hex Addr"])
        except ValueError as error:
            raise ScanError("Invalid BUILD hexadecimal addresses") from error
        if any(
            number != ord(address) for number, address in zip(hexadecimal, addresses)
        ):
            raise ScanError("BUILD character and hexadecimal addresses disagree")
    return tuple(
        ScanAxis(name, kind, address)
        for name, kind, address in zip(names, types, addresses)
    )


def firmware_modules(reply: str) -> tuple[str, ...]:
    """Extract known scan firmware names from complete module-list lines.

    Parameters
    ----------
    reply : str
        Complete BUILD response or its module-list portion. Names separated by
        spaces or underscores normalize identically. Prefix/suffix lookalikes
        and metadata lines are never treated as modules.
    """
    known = {"SCAN_MODULE", "IN0_INT", "ENC_INT", "ENC_INT_2", "SPIM", "MM_SPIM"}
    result = []
    for line in _reply(reply).splitlines():
        name = _module(line) if line.strip() else ""
        if name in known and name not in result:
            result.append(name)
    return tuple(result)


def parse_assignment(reply: str, key: str) -> str:
    """Read exactly one named assignment, independent of ACK position.

    Parameters
    ----------
    reply : str
        Reply such as ``:A X=1`` or ``:X=1 A``. Other assignments may be present.
    key : str
        One physical or pseudo-axis letter. Missing, repeated, empty or negative
        acknowledgment responses raise ``ScanError``.
    """
    if not isinstance(key, str) or re.fullmatch(r"[A-Z]", key) is None:
        raise ScanError("Assignment key must be one uppercase axis letter")
    reply = _reply(reply)
    matches = tuple(re.finditer(rf"(?<![A-Za-z0-9_]){key}\s*=", reply))
    if len(matches) != 1:
        raise ScanError(f"Expected one {key} assignment in ASI reply")
    tail = reply[matches[0].end() :]
    value = re.match(r"\s*([^\s:=]+)(?=\s|$)", tail)
    if value is None or "=" in value.group(1):
        raise ScanError(f"Missing value for ASI {key} assignment")
    return value.group(1)


def number_assignment(reply: str, key: str) -> float:
    """Return one finite numeric assignment or raise ``ScanError``."""
    value = parse_assignment(reply, key)
    try:
        number = float(value)
    except ValueError as error:
        raise ScanError(f"ASI {key} assignment is not numeric") from error
    if not isfinite(number):
        raise ScanError(f"ASI {key} assignment is not finite")
    return number


def parse_version(reply: str) -> tuple[int, int] | None:
    """Parse modern numeric Tiger or MS2000 versions conservatively.

    Parameters
    ----------
    reply : str
        A numeric version, ``:A v3.45``, or ``:A Version: USB-9.52``. Legacy
        suffix versions (e.g. 9.2m), malformed or error responses return None
        because a two-integer tuple cannot preserve their version ordering.
    """
    if not isinstance(reply, str):
        return None
    match = re.fullmatch(
        r"\s*(?::A\s*)?(?:Version:\s*)?(?:USB-|v)?(\d+)\.(\d+)\s*", reply, re.IGNORECASE
    )
    return (int(match.group(1)), int(match.group(2))) if match else None


def format_number(value: float) -> str:
    """Format a finite value without scientific notation, to nine decimals.

    Nonzero values that would round to zero are rejected. Callers must still
    validate the command against their required precision and hardware readback.
    """
    value = _finite(value, "ASI command value")
    result = f"{value:.9f}".rstrip("0").rstrip(".")
    result = "0" if result == "-0" else result
    if value != 0 and result == "0":
        raise ValueError("ASI command value rounds to zero at supported precision")
    return result


@dataclass(frozen=True)
class ScanCapabilities:
    """Observed scan support plus separately declared external encoder wiring.

    Parameters
    ----------
    family, fast_axis, card_address, axis_id, card_axes : str or tuple
        Controller family and observed physical/card-local axis identities.
    firmware_modules : tuple of str
        Reported module names; contradictory interrupt modules disable support.
    firmware_version : str
        Raw version reply retained for provenance and conservative feature gates.
    encoder_counts_per_mm : float or None
        Queried CNTS value; None denotes unavailable resolution.
    encoder_output : {'ENC_INT', 'ENC_INT_2'} or None
        Explicit caller declaration of installed output wiring, never inferred
        from module presence.
    encoder_axis : str or None
        Explicit caller declaration of which physical axis is wired.
    axis_type : str, optional
        Observed ASI type. Only translational motor types x/z/l use this protocol.
    """

    family: str
    fast_axis: str
    card_address: str | None
    axis_id: int | None
    card_axes: tuple[str, ...]
    firmware_modules: tuple[str, ...]
    firmware_version: str
    encoder_counts_per_mm: float | None
    encoder_output: str | None = None
    encoder_axis: str | None = None
    axis_type: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "family", _family(self.family))
        _axis(self.fast_axis)
        if isinstance(self.card_axes, (str, bytes)) or isinstance(
            self.firmware_modules, (str, bytes)
        ):
            raise ScanError("Axis and module collections must be sequences")
        axes = tuple(_axis(name) for name in self.card_axes)
        modules = tuple(dict.fromkeys(_module(name) for name in self.firmware_modules))
        if not axes or len(set(axes)) != len(axes) or self.fast_axis not in axes:
            raise ScanError("Fast axis must belong to an unambiguous card-axis list")
        if self.family == "tiger":
            _address(self.card_address)
        elif self.card_address is not None:
            raise ScanError("MS2000 capabilities must not specify a card address")
        if self.axis_id is not None and (
            isinstance(self.axis_id, bool)
            or not isinstance(self.axis_id, Integral)
            or not 0 <= self.axis_id < len(axes)
        ):
            raise ScanError("Card-local axis index is invalid")
        if not isinstance(self.firmware_version, str):
            raise ScanError("Firmware version must retain a text reply")
        if not isinstance(self.axis_type, str) or (
            self.axis_type and re.fullmatch(r"[a-z]", self.axis_type) is None
        ):
            raise ScanError("Invalid ASI axis type")
        if self.encoder_output not in (None, "ENC_INT", "ENC_INT_2"):
            raise ScanError(
                "Encoder output must be an explicit ENC_INT/ENC_INT_2 declaration"
            )
        if self.encoder_axis is not None and self.encoder_axis not in axes:
            raise ScanError("Declared encoder axis must belong to the selected card")
        if self.encoder_counts_per_mm is not None:
            try:
                counts = _finite(self.encoder_counts_per_mm, "Encoder counts per mm")
            except ValueError as error:
                raise ScanError(str(error)) from error
            if counts <= 0:
                raise ScanError("Encoder counts per mm must be positive")
            object.__setattr__(self, "encoder_counts_per_mm", counts)
        object.__setattr__(self, "card_axes", axes)
        object.__setattr__(self, "firmware_modules", modules)
        if self.axis_id is not None:
            object.__setattr__(self, "axis_id", int(self.axis_id))

    @property
    def supports_scan(self) -> bool:
        """Return motor scan support, independently of external wiring claims."""
        interrupts = {"IN0_INT", "ENC_INT", "ENC_INT_2"}.intersection(
            self.firmware_modules
        )
        return (
            self.axis_type in ("x", "z", "l")
            and "SCAN_MODULE" in self.firmware_modules
            and len(interrupts) == 1
        )

    @property
    def supports_state_query(self) -> bool:
        """Return whether the motor SCAN X state query is documented."""
        return self.family == "tiger" and self.supports_scan

    @property
    def scan_patterns(self) -> tuple[str, ...]:
        """Return documented patterns only for supported motor-scan firmware."""
        return ("raster", "serpentine") if self.supports_scan else ()

    @property
    def synchronization_signals(self) -> tuple[str, ...]:
        """Return logical firmware signals, without claiming external routing.

        Connector availability and the encoder-wired physical axis require
        separate declarations and hardware qualification.
        """
        if not self.supports_scan:
            return ()
        if "IN0_INT" in self.firmware_modules:
            return ("scan_sync",)
        return ("scan_sync", "encoder_divided")

    @property
    def stop_scope(self) -> str:
        """Return the scope of Tiger SCAN stop or the MS2000 HALT fallback."""
        return "card" if self.family == "tiger" else "controller"

    @property
    def supports_overshoot_distance(self) -> bool:
        """Return whether Tiger's SCANV T field is supported by its version."""
        version = parse_version(self.firmware_version)
        return self.family == "tiger" and version is not None and version >= (3, 20)

    @property
    def supports_managed_scan(self) -> bool:
        """Return support for the initial state-queried, restorable scan path."""
        return self.supports_scan and self.supports_overshoot_distance

    @property
    def overshoot_units(self) -> str:
        """Return units of motor SCANV F; never interpret this as distance."""
        return "ms" if self.family == "tiger" else "factor"

    @property
    def divider_limits(self) -> tuple[int, int] | None:
        """Return firmware divider bounds, independent of installed wiring."""
        modules = set(self.firmware_modules).intersection(
            {"IN0_INT", "ENC_INT", "ENC_INT_2"}
        )
        if modules == {"ENC_INT_2"}:
            return 1, 65534
        if modules == {"ENC_INT"}:
            return 1, 32767
        return None

    @property
    def max_pulse_rate_hz(self) -> int | None:
        """Return the documented ENC_INT_2 ceiling, not measured performance."""
        return 4000 if self.divider_limits == (1, 65534) else None


@dataclass(frozen=True)
class ScanProgram:
    """Requested single fast sweep before hardware-dependent validation.

    Parameters
    ----------
    start_mm, stop_mm : float
        Distinct scan-region boundaries in absolute physical-axis millimeters.
    speed_mm_s : float
        Positive requested speed. Actual speed must be read back by the caller.
    travel_limits_mm : tuple of float
        Ordered absolute limits used by the caller's full travel-envelope check.
    encoder_divider : int or None, optional
        Positive integer count; firmware range and pixel-rate checks occur later.
    acceleration_ms : float or None, optional
        Requested nonnegative ramp time; None preserves the current setting.
    settling_ms : float, optional
        Requested nonnegative Tiger settling time, not MS2000's overshoot factor.
    extra_margin_mm : float, optional
        Additional nonnegative travel margin for the caller's envelope check.
    expected_encoder_pulses : int or None, optional
        Require an exact SCANR F pulse-count readback after configuration and
        before starting. This does not derive a count from geometric endpoints
        or write F, which can change the stop position on some firmware.
    """

    start_mm: float
    stop_mm: float
    speed_mm_s: float
    travel_limits_mm: tuple[float, float]
    encoder_divider: int | None = None
    acceleration_ms: float | None = None
    settling_ms: float = 0.0
    extra_margin_mm: float = 0.0
    expected_encoder_pulses: int | None = None

    def __post_init__(self) -> None:
        for name in (
            "start_mm",
            "stop_mm",
            "speed_mm_s",
            "settling_ms",
            "extra_margin_mm",
        ):
            object.__setattr__(self, name, _finite(getattr(self, name), name))
        if self.start_mm == self.stop_mm:
            raise ValueError("Scan start and stop must be distinct")
        if self.speed_mm_s <= 0:
            raise ValueError("Scan speed must be positive")
        if format_number(self.start_mm) == format_number(self.stop_mm):
            raise ValueError("Scan start and stop coincide at command precision")
        if float(format_number(self.speed_mm_s)) <= 0:
            raise ValueError("Scan speed must remain positive at command precision")
        if self.settling_ms < 0 or self.extra_margin_mm < 0:
            raise ValueError("Settling time and travel margin must be nonnegative")
        if isinstance(self.travel_limits_mm, (str, bytes)):
            raise ValueError("Travel limits must be a numeric pair")  # noqa: TRY004
        limits = tuple(
            _finite(value, "Travel limit") for value in self.travel_limits_mm
        )
        if len(limits) != 2 or limits[0] > limits[1]:
            raise ValueError("Travel limits must be an ordered pair")
        object.__setattr__(self, "travel_limits_mm", limits)
        if self.encoder_divider is not None:
            if (
                isinstance(self.encoder_divider, bool)
                or not isinstance(self.encoder_divider, Integral)
                or self.encoder_divider <= 0
            ):
                raise ValueError("Encoder divider must be a positive integer")
            object.__setattr__(self, "encoder_divider", int(self.encoder_divider))
        if self.expected_encoder_pulses is not None:
            if (
                isinstance(self.expected_encoder_pulses, bool)
                or not isinstance(self.expected_encoder_pulses, Integral)
                or self.expected_encoder_pulses <= 0
                or self.encoder_divider is None
            ):
                raise ValueError(
                    "Expected encoder pulses require a positive integer count and divider"
                )
            object.__setattr__(
                self, "expected_encoder_pulses", int(self.expected_encoder_pulses)
            )
        if self.acceleration_ms is not None:
            acceleration = _finite(self.acceleration_ms, "Acceleration time")
            if acceleration < 0:
                raise ValueError("Acceleration time must be nonnegative")
            object.__setattr__(self, "acceleration_ms", acceleration)
