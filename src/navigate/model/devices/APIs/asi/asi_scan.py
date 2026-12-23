# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Checked ASI motor scanning on an existing shared serial connection.

Discovery is opt-in and read-only. Firmware reports cannot establish physical
encoder wiring. The managed lifecycle intentionally requires Tiger >= 3.20:
MS2000 has different axis-role commands and no documented scan-state readback.
Legacy MS2000 configuration/toggle commands remain available, but are not
presented as a qualified deterministic acquisition lifecycle.
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import serial

from navigate.model.devices.APIs.asi.scan_protocol import (
    ScanCapabilities,
    ScanError,
    ScanProgram,
    firmware_modules,
    format_number,
    number_assignment,
    parse_assignment,
    parse_build,
)


@dataclass(frozen=True)
class ScanSettings:
    """Runtime values changed or used for bounds; never saved to flash."""

    speed: float
    acceleration: float
    scan: tuple[tuple[str, float], ...]
    scanr: tuple[tuple[str, float], ...]
    scanv: tuple[tuple[str, float], ...]
    ttl_input: float | None
    backlash_mm: float


class ASIScanMixin:
    """Motor-scan interfaces sharing the controller's existing transaction lock."""

    scan_family: str = "unsupported"

    def __init__(self, serial_port: serial.Serial) -> None:
        self.serial = serial_port
        self._scan_transaction_thread: int | None = None
        self._scan_sessions: dict[str, PreparedScan] = {}
        self._scan_card_addresses: set[str] = set()

    def _begin_transaction(self) -> None:
        raise NotImplementedError

    def _end_transaction(self) -> None:
        raise NotImplementedError

    def _guard_scan_mutation(self, command: str) -> None:
        """Prevent legacy owners from changing a reserved card's motion settings.

        Emergency HALT remains available. Read-only traffic and other cards can
        still use the shared connection between scan transactions. PreparedScan
        uses its checked exchange path for its own authorized mutations.
        """
        text = command.strip().upper()
        # A command for another explicitly addressed card can reuse pseudoaxis
        # names X/Y/Z without changing any of this card's motor settings.
        explicit_address = None
        for address in self._scan_card_addresses:
            if text.startswith(address):
                tail = text[len(address) :].lstrip()
                if tail and tail.split()[0] in {
                    "SCAN",
                    "SCANR",
                    "SCANV",
                    "SN",
                    "NR",
                    "NV",
                    "SPEED",
                    "S",
                    "ACCEL",
                    "AC",
                    "TTL",
                    "ES",
                    "ENSYNC",
                    "MOVE",
                    "M",
                    "MOVREL",
                    "R",
                    "CCA",
                    "CCB",
                    "HALT",
                    "CNTS",
                    "HOME",
                    "HM",
                    "HERE",
                    "H",
                    "ZERO",
                }:
                    explicit_address = address
                    break
        for session in self._scan_sessions.values():
            caps = session.capabilities
            if explicit_address is not None and explicit_address != caps.card_address:
                continue
            addressed = bool(caps.card_address and text.startswith(caps.card_address))
            body = text[len(caps.card_address or "") :].lstrip() if addressed else text
            verb = body.split()[0] if body else ""
            if verb in ("HALT", "\\"):
                continue
            scan_toggle = verb in ("SCAN", "SN") and "?" not in body
            assignments = re.findall(r"\b([A-Z])\s*=", body)
            if verb in ("ENSYNC", "ES"):
                # The force-low form (ES X-) mutates SYNC without an '='.
                assignments.extend(re.findall(r"\b([A-Z])\s*-(?=\s|$)", body))
            motion = verb in (
                "MOVE",
                "M",
                "MOVREL",
                "R",
                "HOME",
                "HM",
                "HERE",
                "H",
                "ZERO",
            )
            bare_axes = set(body.split()[1:]).intersection(caps.card_axes)
            bare_motion = motion and (addressed or bare_axes or len(body.split()) == 1)
            broadcast_setting = (
                explicit_address is None
                and verb in ("SCANR", "SCANV", "NR", "NV", "TTL")
                and bool(assignments)
            )
            if (
                (addressed and (assignments or scan_toggle))
                or (
                    not addressed
                    and (
                        scan_toggle
                        or any(axis in caps.card_axes for axis in assignments)
                    )
                )
                or bare_motion
                or broadcast_setting
            ):
                raise ScanError(
                    "Motion settings belong to an active prepared scan; "
                    "restore it first"
                )

    @contextmanager
    def scan_transaction(self) -> Iterator[None]:
        """Keep discovery, mutation and verification indivisible across owners.

        Nested scan operations reuse the reservation. This path performs its
        own checked exchanges; it must not call the legacy send/read pair while
        holding the non-reentrant controller transaction lock.
        """
        ident = threading.get_ident()
        if self._scan_transaction_thread == ident:
            yield
            return
        self._begin_transaction()
        self._scan_transaction_thread = ident
        try:
            yield
        finally:
            self._scan_transaction_thread = None
            self._end_transaction()

    def resynchronize_scan_replies(self, *, timeout_s: float = 2.0) -> None:
        """Discard uncertain traffic during exclusive stop/recovery ownership.

        Parameters
        ----------
        timeout_s : float
            Maximum time to drain serial traffic to a quiet interval. No command
            is sent and discarded replies never supply motion evidence. Callers
            must subsequently request and verify fresh state/position responses.
        """
        if not math.isfinite(timeout_s) or timeout_s < 0.1:
            raise ScanError("Serial resynchronization deadline expired")
        with self.scan_transaction():
            port = self.serial
            previous = port.timeout
            if not isinstance(previous, (int, float)) or not 0 < previous <= 5:
                raise ScanError("Resynchronization requires bounded serial timeout")
            deadline = time.monotonic() + timeout_s
            port.timeout = min(max(float(previous), 0.05), timeout_s / 2)
            try:
                for _ in range(128):
                    raw = port.read_until(b"\n", 65536)
                    if not raw:
                        return
                    remaining = deadline - time.monotonic()
                    if remaining < 0.1:
                        raise ScanError("Serial resynchronization deadline expired")
                    port.timeout = min(float(port.timeout), remaining / 2)
                raise ScanError("Excessive pending replies during stop recovery")
            finally:
                port.timeout = previous

    def _scan_exchange(self, command: str, *, multiline: bool = False) -> str:
        """Exchange a bounded ASCII reply, checking short writes and framing.

        BUILD replies can contain embedded CRs or multiple CRLF lines. Read
        until a bounded quiet interval for BUILD only, preserving serial timeout
        settings. Other commands must return one complete CRLF-terminated reply.
        """
        with self.scan_transaction():
            for value in (self.serial.timeout, self.serial.write_timeout):
                if not isinstance(value, (int, float)) or not 0 < value <= 5:
                    raise ScanError(
                        "Checked scanning requires bounded serial timeouts <= 5 s"
                    )
            if "\n" in command or "\r" in command:
                raise ValueError("Scan command must be a single unterminated line")
            self.serial.reset_input_buffer()
            payload = (command + "\r").encode("ascii")
            if self.serial.write(payload) != len(payload):
                raise ScanError("Incomplete ASI scan command write")
            # Retain the MS2000 inter-command delay of the existing adapter.
            if self.scan_family == "ms2000":
                time.sleep(0.1)
            chunks = []
            assert self.serial.timeout is not None
            deadline = time.monotonic() + 2 * float(self.serial.timeout) + 1
            for _ in range(128):
                raw = self.serial.read_until(b"\n", 65536)
                if not raw:
                    if multiline and chunks:
                        break
                    raise ScanError("Missing ASI scan reply")
                if not raw.endswith(b"\n"):
                    raise ScanError("Incomplete ASI scan reply")
                try:
                    text = raw.decode("ascii").strip()
                except UnicodeDecodeError as error:
                    raise ScanError("Non-ASCII ASI scan reply") from error
                if re.search(r":N\s*-?\d+", text):
                    raise ScanError(text)
                chunks.append(text)
                if not multiline:
                    break
                if time.monotonic() >= deadline or sum(map(len, chunks)) > 65536:
                    raise ScanError("ASI BUILD reply exceeded its bounded read")
            else:
                raise ScanError("ASI BUILD reply has too many lines")
            return "\n".join(chunks)

    def _scan_ack(self, command: str) -> None:
        reply = self._scan_exchange(command)
        # Tiger reply syntax acknowledges success with an empty CRLF frame.
        # _scan_exchange rejects a timeout (no bytes) before this point.
        if reply != ":A" and not (self.scan_family == "tiger" and reply == ""):
            raise ScanError(f"Missing ASI acknowledgement for {command}: {reply!r}")

    def _scan_values(
        self,
        caps: ScanCapabilities,
        command: str,
        keys: str,
        *,
        addressed: bool = True,
    ) -> tuple[tuple[str, float], ...]:
        """Read numeric settings, including Tiger's unlabeled SCAN replies.

        Query SCAN selectors individually: firmware can omit axis labels, so a
        single requested selector establishes its identity without assuming the
        order of a multi-value response. Other commands retain labeled parsing.
        """
        prefix = (caps.card_address or "") if addressed else ""
        if caps.family == "tiger" and command == "SCAN":
            values = []
            for key in keys:
                reply = self._scan_exchange(f"{prefix}{command} {key}?")
                if re.fullmatch(r":A\s+[-+]?(?:\d+(?:\.\d*)?|\.\d+)", reply):
                    value = float(reply.split()[1])
                    if not math.isfinite(value):
                        raise ScanError("Nonfinite SCAN selector")
                else:
                    value = number_assignment(reply, key)
                values.append((key, value))
            return tuple(values)
        reply = self._scan_exchange(
            f"{prefix}{command} " + " ".join(f"{key}?" for key in keys)
        )
        return tuple((key, number_assignment(reply, key)) for key in keys)

    def discover_scan_capabilities(
        self,
        axis: str,
        *,
        encoder_output: str | None = None,
        encoder_axis: str | None = None,
    ) -> ScanCapabilities:
        """Read family, card, motor identity, modules, version and encoder scale.

        Parameters
        ----------
        axis : str
            Physical controller axis, not a Navigate logical role.
        encoder_output, encoder_axis : str, optional
            Explicit installed encoder-output modification and its wired physical
            axis. These declarations are retained separately from firmware facts.
        """
        if self.scan_family not in ("tiger", "ms2000"):
            raise ScanError(
                "This controller family has no qualified motor-scan interface"
            )
        if not isinstance(axis, str) or not re.fullmatch("[A-Z]", axis):
            raise ValueError("Scan axis must be one uppercase physical axis letter")
        with self.scan_transaction():
            build = self._scan_exchange("BU X", multiline=True)
            axes = parse_build(build, self.scan_family)
            self._scan_card_addresses.update(
                item.card_address for item in axes if item.card_address is not None
            )
            selected = next((item for item in axes if item.name == axis), None)
            if selected is None:
                raise ScanError(f"Physical scan axis {axis} is absent from BUILD")
            address = selected.card_address
            if self.scan_family == "tiger":
                card_build = self._scan_exchange(f"{address}BU X", multiline=True)
                card_axes = parse_build(card_build, self.scan_family)
                expected_axes = tuple(
                    item for item in axes if item.card_address == address
                )
                expected = tuple(item.name for item in expected_axes)
                if (
                    tuple(item.name for item in card_axes) != expected
                    or any(item.card_address != address for item in card_axes)
                    or card_axes != expected_axes
                ):
                    raise ScanError(
                        "Card BUILD disagrees with controller axis addresses"
                    )
                index = number_assignment(self._scan_exchange(f"Z2B {axis}?"), axis)
                if not index.is_integer() or not 0 <= index < len(card_axes):
                    raise ScanError("Invalid card-local scan axis index")
                axis_id = int(index)
                if card_axes[axis_id].name != axis:
                    raise ScanError("Card-local axis index disagrees with BUILD order")
            else:
                card_build, card_axes, axis_id = build, axes, None
            version = self._scan_exchange(f"{address or ''}V")
            counts = None
            if selected.axis_type in ("x", "z", "l"):
                counts = number_assignment(self._scan_exchange(f"CNTS {axis}?"), axis)
                if counts <= 0:
                    raise ScanError(
                        "Encoder scale must be positive counts per millimeter"
                    )
            return ScanCapabilities(
                family=self.scan_family,
                fast_axis=axis,
                card_address=address,
                axis_id=axis_id,
                card_axes=tuple(item.name for item in card_axes),
                firmware_modules=firmware_modules(card_build),
                firmware_version=version,
                encoder_counts_per_mm=counts,
                encoder_output=encoder_output,
                encoder_axis=encoder_axis,
                axis_type=selected.axis_type,
            )

    def _legacy_scan_target(self, axis: str | None) -> ScanCapabilities:
        if axis is None:
            if self.scan_family not in ("tiger", "ms2000"):
                raise ScanError("Unsupported scan controller family")
            axes = parse_build(
                self._scan_exchange("BU X", multiline=True), self.scan_family
            )
            motors = [item for item in axes if item.axis_type in ("x", "z", "l")]
            if not motors or len({item.card_address for item in motors}) != 1:
                raise ScanError("Specify a physical axis for an unambiguous scan stop")
            axis = motors[0].name
        caps = self.discover_scan_capabilities(axis)
        if not caps.supports_scan:
            raise ScanError("Selected axis does not have motor SCAN firmware")
        self._require_unreserved(caps)
        return caps

    def _require_unreserved(self, caps: ScanCapabilities) -> None:
        if (caps.card_address or "ms2000") in self._scan_sessions:
            raise ScanError("This scan card already has an owned prepared session")

    def scanr(
        self,
        start_position_mm: float,
        end_position_mm: float,
        enc_divide: float = 0,
        axis: str = "X",
    ) -> None:
        """Configure a legacy scan range; ``enc_divide`` remains distance in mm.

        Zero retains the historical one-millimeter pitch. Quantization is now
        explicit and verified; negative/nonfinite distances are rejected.
        """
        start, end = format_number(start_position_mm), format_number(end_position_mm)
        if not math.isfinite(enc_divide) or enc_divide < 0:
            raise ValueError("Encoder pitch must be finite and nonnegative")
        with self.scan_transaction():
            caps = self._legacy_scan_target(axis)
            counts = caps.encoder_counts_per_mm
            if counts is None:
                raise ScanError("No encoder scale for selected scan axis")
            ratio = (enc_divide or 1.0) * counts
            if not math.isfinite(ratio):
                raise ValueError("Encoder pitch exceeds the numeric command range")
            divider = (
                round(ratio)
                if math.isclose(ratio, round(ratio), rel_tol=0, abs_tol=1e-9)
                else math.floor(ratio)
            )
            self._validate_divider(caps, divider)
            self._scan_ack(
                f"{caps.card_address or ''}SCANR X={start} Y={end} Z={divider}"
            )
            actual = dict(self._scan_values(caps, "SCANR", "XYZ"))
            self._check_values(
                actual,
                {"X": float(start), "Y": float(end), "Z": float(divider)},
                command="SCANR",
            )

    def scanv(
        self,
        start_position_mm: float,
        end_position_mm: float,
        number_of_lines: float,
        overshoot: float = 1.0,
        axis: str = "X",
    ) -> None:
        """Configure slow lines on the selected fast-axis card.

        Overshoot is settling milliseconds on Tiger and a distance factor on
        MS2000. Integral line counts are serialized as integers, with separated
        Z and F arguments. No conversion between the two overshoot meanings is
        performed implicitly.
        """
        if (
            isinstance(number_of_lines, bool)
            or not math.isfinite(number_of_lines)
            or number_of_lines != int(number_of_lines)
            or number_of_lines < 1
        ):
            raise ValueError("Number of scan lines must be a positive integer")
        if not math.isfinite(overshoot) or overshoot < 0:
            raise ValueError("Scan overshoot must be finite and nonnegative")
        values = {
            "X": start_position_mm,
            "Y": end_position_mm,
            "Z": int(number_of_lines),
            "F": overshoot,
        }
        fields = " ".join(
            f"{key}={format_number(value)}" for key, value in values.items()
        )
        with self.scan_transaction():
            caps = self._legacy_scan_target(axis)
            self._scan_ack(f"{caps.card_address or ''}SCANV {fields}")
            self._check_values(
                dict(self._scan_values(caps, "SCANV", "XYZF")),
                values,
                command="SCANV",
            )

    def start_scan(self, axis: str, is_single_axis_scan: bool | None = True) -> None:
        """Select the actual fast axis and start using family-specific syntax.

        Tiger starts explicitly from idle. MS2000 retains its documented toggle
        semantics; use only with an externally established stopped/idle state.
        For multi-axis legacy scans, the existing slow-axis selection is kept.
        ``None`` starts the previously configured scan without changing any roles
        or SCANV settings; the legacy stage wrapper uses this mode.
        """
        with self.scan_transaction():
            caps = self._legacy_scan_target(axis)
            prefix = caps.card_address or ""
            if is_single_axis_scan is None:
                # The stage wrapper already configured SCANR/SCANV and roles.
                # Start without overwriting its slow axis, line count or pattern.
                if caps.family == "tiger" and self.scan_state(caps) != "I":
                    raise ScanError("Cannot start a scan that is not idle")
                self._scan_ack(
                    f"{prefix}SCAN X=83" if caps.family == "tiger" else "SCAN"
                )
                return
            if caps.family == "tiger":
                if self.scan_state(caps) != "I":
                    raise ScanError("Cannot start a scan that is not idle")
                slow = " Z=9" if is_single_axis_scan else ""
                self._scan_ack(f"{prefix}SCAN Y={caps.axis_id}{slow} F=0")
            else:
                if not is_single_axis_scan:
                    raise ScanError(
                        "Explicit MS2000 multi-axis role configuration is required"
                    )
                self._scan_ack(
                    "SCAN " + " ".join(f"{name}=0" for name in caps.card_axes)
                )
                self._scan_ack(f"SCAN {axis}=1 F=0")
            if is_single_axis_scan:
                self._scan_ack(f"{prefix}SCANV X=0 Y=0 Z=1")
            self._scan_ack(f"{prefix}SCAN X=83" if caps.family == "tiger" else "SCAN")

    def stop_scan(self, axis: str | None = None) -> None:
        """Stop the selected Tiger scan, or all MS2000 actuators with HALT."""
        with self.scan_transaction():
            caps = self._legacy_scan_target(axis)
            if caps.family == "tiger":
                self._scan_ack(f"{caps.card_address}SCAN X=80")
            else:
                try:
                    self._scan_ack("HALT")
                except ScanError as error:
                    if str(error).replace(" ", "") != ":N-21":
                        raise

    def scan_state(self, caps: ScanCapabilities) -> str:
        """Return an actual Tiger scan-state character, never motor busy status."""
        if not caps.supports_state_query:
            raise ScanError("Controller has no documented scan-state query")
        reply = self._scan_exchange(f"{caps.card_address}SCAN X?")
        try:
            state = parse_assignment(reply, "X")
        except ScanError:
            state = reply.removeprefix(":A").strip()
        if state not in tuple("ISPabc defght".replace(" ", "")) or len(state) != 1:
            raise ScanError(f"Invalid scan state: {reply!r}")
        return state

    @staticmethod
    def _check_values(
        actual: dict[str, float],
        expected: dict[str, float],
        *,
        command: str | None = None,
    ) -> None:
        """Verify settings while allowing scan endpoint reporting roundoff.

        SCANR/SCANV X and Y are millimeters. Allow half of the observed
        five-decimal-place readback increment (0.005 micrometers), plus a
        floating-point boundary allowance. Use an absolute bound so moving
        farther from zero cannot hide larger errors. This is a reporting
        tolerance, not a stage positioning tolerance or a change to the plan.
        Other fields retain their existing checks.
        """
        for key, value in expected.items():
            endpoint = command in ("SCANR", "SCANV") and key in ("X", "Y")
            if key not in actual or not math.isclose(
                actual[key],
                value,
                rel_tol=0.0 if endpoint else 1e-8,
                abs_tol=5e-6 + 1e-12 if endpoint else 1e-9,
            ):
                raise ScanError(
                    f"ASI readback mismatch for {key}: expected {value}, "
                    f"got {actual.get(key)}"
                )

    @staticmethod
    def _validate_divider(caps: ScanCapabilities, divider: int) -> None:
        limits = caps.divider_limits
        if limits is None or not limits[0] <= divider <= limits[1]:
            raise ScanError("Encoder divider is unsupported or outside firmware limits")
        if "ENC_INT" in caps.firmware_modules and divider != 1 and divider % 4:
            raise ScanError("Legacy ENC_INT requires a multiple-of-four divider")

    def _snapshot_scan(self, caps: ScanCapabilities) -> ScanSettings:
        if self.scan_state(caps) != "I":
            raise ScanError("Scan settings may only be prepared while idle")
        axis = caps.fast_axis
        status = self._scan_exchange(f"RS {axis}?")
        try:
            motion = parse_assignment(status, axis)
        except ScanError:
            motion = status.removeprefix(":A").strip()
        if motion != "N":
            raise ScanError("Scan axis must be stationary before preparation")
        settings = ScanSettings(
            number_assignment(self._scan_exchange(f"SPEED {axis}?"), axis),
            number_assignment(self._scan_exchange(f"ACCEL {axis}?"), axis),
            self._scan_values(caps, "SCAN", "YZF"),
            self._scan_values(caps, "SCANR", "XYZ"),
            self._scan_values(caps, "SCANV", "XYZFT"),
            number_assignment(self._scan_exchange(f"{caps.card_address}TTL X?"), "X"),
            number_assignment(self._scan_exchange(f"BACKLASH {axis}?"), axis),
        )
        if settings.speed <= 0 or settings.acceleration < 0:
            raise ScanError("Invalid saved speed or acceleration")
        sn, nv = dict(settings.scan), dict(settings.scanv)
        if sn["Y"] not in (0, 1) or sn["Z"] not in (0, 1, 9) or sn["F"] not in (0, 1):
            raise ScanError("Invalid saved scan axis or pattern")
        if nv["Z"] < 1 or not nv["Z"].is_integer() or nv["F"] < 0 or nv["T"] < 0:
            raise ScanError("Invalid saved slow-scan settings")
        if (
            settings.ttl_input is None
            or settings.ttl_input < 0
            or not settings.ttl_input.is_integer()
        ):
            raise ScanError("Invalid saved TTL input mode")
        return settings

    def prepare_scan(
        self, capabilities: ScanCapabilities, program: ScanProgram
    ) -> PreparedScan:
        """Snapshot, configure and verify one Tiger sweep without initiating motion.

        Parameters
        ----------
        capabilities : ScanCapabilities
            Read-only discovery result with explicit encoder wiring declarations.
        program : ScanProgram
            Physical millimeter targets, speed, settling and full travel limits.
            Encoder pulse endpoints remain distinct from planner frame counts.
        """
        with self.scan_transaction():
            fresh = self.discover_scan_capabilities(
                capabilities.fast_axis,
                encoder_output=capabilities.encoder_output,
                encoder_axis=capabilities.encoder_axis,
            )
            if fresh != capabilities:
                raise ScanError("Scan capabilities changed since discovery")
            if not fresh.supports_managed_scan:
                raise ScanError(
                    "Managed scan sessions require Tiger >= 3.20 "
                    "with motor SCAN firmware"
                )
            if fresh.axis_id not in (0, 1):
                raise ScanError("Selected motor index has no qualified SCAN selector")
            self._require_unreserved(fresh)
            encoder = any(
                name in fresh.firmware_modules for name in ("ENC_INT", "ENC_INT_2")
            )
            if encoder:
                if (
                    fresh.encoder_axis != fresh.fast_axis
                    or fresh.encoder_output not in fresh.firmware_modules
                ):
                    raise ScanError(
                        "Declare the installed encoder output and its wired fast axis"
                    )
                if program.encoder_divider is None:
                    raise ScanError(
                        "Encoder firmware requires an explicit divider, "
                        "even for cyclic timing"
                    )
                self._validate_divider(fresh, program.encoder_divider)
                counts = fresh.encoder_counts_per_mm
                if counts is None:
                    raise ScanError("Missing encoder scale")
                pulses = (
                    abs(program.stop_mm - program.start_mm)
                    * counts
                    / program.encoder_divider
                )
                maximum = fresh.divider_limits[1] if fresh.divider_limits else 0
                if (
                    program.expected_encoder_pulses is not None
                    and program.expected_encoder_pulses > maximum
                ):
                    raise ScanError(
                        "Expected encoder pulse count exceeds firmware limit"
                    )
                if pulses < 1 or pulses > maximum:
                    raise ScanError(
                        "Scan interval count is outside firmware line-length limits"
                    )
                rate = program.speed_mm_s * counts / program.encoder_divider
                if (
                    fresh.max_pulse_rate_hz is not None
                    and rate > fresh.max_pulse_rate_hz
                ):
                    raise ScanError(
                        "Requested encoder output rate exceeds firmware limit"
                    )
            elif program.encoder_divider is not None:
                raise ScanError("Selected firmware has no encoder-divided output")
            snapshot = self._snapshot_scan(fresh)
            acceleration = (
                snapshot.acceleration
                if program.acceleration_ms is None
                else program.acceleration_ms
            )
            # This envelope uses a conservative full-speed acceleration interval
            # plus settling and caller margin. NV T is explicitly disabled.
            margin = (
                program.speed_mm_s * (acceleration + program.settling_ms) / 1000
                + program.extra_margin_mm
                + abs(snapshot.backlash_mm)
            )
            low, high = (
                min(program.start_mm, program.stop_mm) - margin,
                max(program.start_mm, program.stop_mm) + margin,
            )
            if (
                not all(math.isfinite(v) for v in (margin, low, high))
                or low < program.travel_limits_mm[0]
                or high > program.travel_limits_mm[1]
            ):
                raise ScanError(
                    "Scan acceleration/settling envelope exceeds travel limits"
                )
            if encoder and snapshot.ttl_input not in (0, 1, 100):
                raise ScanError("Unqualified encoder interrupt mode")
            if not encoder and snapshot.ttl_input == 100:
                raise ScanError("IN0 input could not be disabled before programming")
            handle = PreparedScan(
                self, fresh, program, snapshot, acceleration, (low, high)
            )
            self._scan_sessions[fresh.card_address or "ms2000"] = handle
            try:
                handle._configure()
            except BaseException as error:
                try:
                    handle.restore()
                except Exception as cleanup:  # noqa: BLE001
                    raise ScanError(
                        "Scan preparation failed; restoration also failed: "
                        f"{cleanup}. Retry restore_scan(axis)."
                    ) from error
                raise
            return handle

    def restore_scan(self, axis: str) -> None:
        """Retry restoration of an owned session after a configuration failure."""
        with self.scan_transaction():
            sessions = [
                session
                for session in self._scan_sessions.values()
                if session.capabilities.fast_axis == axis
            ]
            if len(sessions) != 1:
                raise ScanError("No unique prepared session for this physical axis")
            sessions[0].restore()


class PreparedScan:
    """Owned runtime settings for one card, with explicit start/stop/restoration.

    The handle keeps its reservation after failed restoration so another owner
    cannot overwrite an unresolved configuration. It does not close the shared
    serial connection or control illumination. Call from a hardware worker.
    """

    def __init__(
        self,
        controller: ASIScanMixin,
        capabilities: ScanCapabilities,
        program: ScanProgram,
        snapshot: ScanSettings,
        acceleration_ms: float,
        travel_envelope_mm: tuple[float, float],
    ) -> None:
        self.controller = controller
        self.capabilities = capabilities
        self.program = program
        self.snapshot = snapshot
        self.acceleration_ms = acceleration_ms
        self.travel_envelope_mm = travel_envelope_mm
        self.closed = False
        self.started = False
        self.cleanup_errors: tuple[str, ...] = ()
        self._expected: dict[str, dict[str, float]] = {}

    def _require_owner(self) -> None:
        if (
            self.closed
            or self.controller._scan_sessions.get(
                self.capabilities.card_address or "ms2000"
            )
            is not self
        ):
            raise ScanError("Prepared scan is closed or no longer owns its card")

    def _write_values(
        self, command: str, values: dict[str, float], *, addressed: bool = True
    ) -> None:
        prefix = (self.capabilities.card_address or "") if addressed else ""
        fields = " ".join(
            f"{key}={format_number(value)}" for key, value in values.items()
        )
        self.controller._scan_ack(f"{prefix}{command} {fields}")
        self.controller._check_values(
            dict(
                self.controller._scan_values(
                    self.capabilities, command, "".join(values), addressed=addressed
                )
            ),
            values,
            command=command,
        )

    def _configure(self) -> None:
        caps, program = self.capabilities, self.program
        assert caps.axis_id is not None
        self._expected = {
            "SPEED": {caps.fast_axis: program.speed_mm_s},
            "ACCEL": {caps.fast_axis: self.acceleration_ms},
            "SCAN": {"Y": caps.axis_id, "Z": 9, "F": 0},
            "SCANR": {"X": program.start_mm, "Y": program.stop_mm},
            "SCANV": {"X": 0, "Y": 0, "Z": 1, "F": program.settling_ms, "T": 0},
        }
        if program.encoder_divider is not None:
            self._expected["SCANR"]["Z"] = program.encoder_divider
        if self.snapshot.ttl_input != 100:
            mode = 1 if program.encoder_divider is not None else 0
            # Disable IN0 triggering before changing any motion configuration.
            self._expected = {"TTL": {"X": mode}, **self._expected}
        for command, values in self._expected.items():
            self._write_values(
                command, values, addressed=command not in ("SPEED", "ACCEL")
            )
            if command == "TTL" and "IN0_INT" in caps.firmware_modules:
                if self.controller.scan_state(caps) != "I":
                    raise ScanError("Scan started externally during preparation")
                reply = self.controller._scan_exchange(f"RS {caps.fast_axis}?")
                try:
                    motion = parse_assignment(reply, caps.fast_axis)
                except ScanError:
                    motion = reply.removeprefix(":A").strip()
                if motion != "N":
                    raise ScanError("Scan axis moved during preparation")
        self._verify_encoder_pulse_count()

    def _verify_encoder_pulse_count(self) -> None:
        """Reject a mismatched firmware pulse budget without changing endpoints."""
        expected = self.program.expected_encoder_pulses
        if expected is None:
            return
        actual = dict(self.controller._scan_values(self.capabilities, "SCANR", "F"))[
            "F"
        ]
        if not actual.is_integer() or actual != expected:
            raise ScanError(
                f"Encoder pulse count mismatch: requested {expected}, "
                f"firmware SCANR F reports {actual:g}; adjust scan endpoints "
                "before arming the acquisition"
            )

    def start(self) -> None:
        """Start once, after checking that the prepared settings remain intact."""
        with self.controller.scan_transaction():
            self._require_owner()
            if self.started or self.controller.scan_state(self.capabilities) != "I":
                raise ScanError("Prepared scan has already started or is not idle")
            axis = self.capabilities.fast_axis
            backlash = number_assignment(
                self.controller._scan_exchange(f"BACKLASH {axis}?"), axis
            )
            self.controller._check_values(
                {axis: backlash}, {axis: self.snapshot.backlash_mm}
            )
            for command, expected in self._expected.items():
                self.controller._check_values(
                    dict(
                        self.controller._scan_values(
                            self.capabilities,
                            command,
                            "".join(expected),
                            addressed=command not in ("SPEED", "ACCEL"),
                        )
                    ),
                    expected,
                    command=command,
                )
            self._verify_encoder_pulse_count()
            # Mark before the write: a lost acknowledgement must never cause a
            # second start. The caller can stop/restore this same handle.
            self.started = True
            self.controller._scan_ack(f"{self.capabilities.card_address}SCAN X=83")

    @contextmanager
    def _deadline_io(self, deadline: float) -> Iterator[None]:
        """Bound each serial exchange by the remaining motion-check budget."""
        remaining = deadline - time.monotonic()
        if remaining < 0.05:
            # Do not begin a new command with a sub-frame read budget. Cutting
            # a reply at the grace deadline leaves its tail for the next command.
            raise ScanError("Motor stop verification deadline expired")
        port = self.controller.serial
        previous = (port.timeout, port.write_timeout)
        if any(not isinstance(value, (int, float)) or value <= 0 for value in previous):
            raise ScanError("Motor verification requires bounded serial timeouts")
        port.timeout = min(float(previous[0]), remaining / 2)
        port.write_timeout = min(float(previous[1]), remaining / 2)
        try:
            yield
            if time.monotonic() >= deadline:
                raise ScanError("Motor stop verification deadline expired")
        finally:
            port.timeout, port.write_timeout = previous

    def _resynchronize_stop_replies(self, deadline: float) -> None:
        self.controller.resynchronize_scan_replies(
            timeout_s=max(0.0, deadline - time.monotonic())
        )

    def _motion_sample(self, deadline: float) -> tuple[bool, tuple[float, ...]]:
        """Read strict scan/busy states and individual positions in micrometers."""
        with self._deadline_io(deadline):
            idle = self.controller.scan_state(self.capabilities) == "I"
        positions = []
        for axis in self.capabilities.card_axes:
            with self._deadline_io(deadline):
                reply = self.controller._scan_exchange(f"RS {axis}?")
            match = re.fullmatch(rf":A\s+(?:{axis}=)?([BN])", reply)
            if match is None:
                raise ScanError(f"Invalid motor status for {axis}: {reply!r}")
            idle = idle and match[1] == "N"
            with self._deadline_io(deadline):
                reply = self.controller._scan_exchange(f"WHERE {axis}")
            match = re.fullmatch(
                rf":A\s+(?:{axis}=)?([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)",
                reply,
            )
            if match is None or not math.isfinite(float(match[1])):
                raise ScanError(f"Invalid motor position for {axis}: {reply!r}")
            positions.append(float(match[1]) / 10.0)
        return idle, tuple(positions)

    def _wait_until_stopped(
        self, deadline: float, stable_s: float, tolerance_um: float
    ) -> None:
        baseline: tuple[float, ...] | None = None
        since = 0.0
        while True:
            idle, positions = self._motion_sample(deadline)
            now = time.monotonic()
            if not idle:
                baseline = None
            elif baseline is None or any(
                abs(actual - expected) > tolerance_um
                for actual, expected in zip(positions, baseline)
            ):
                baseline, since = positions, now
            elif now - since >= stable_s:
                return
            remaining = deadline - now
            if remaining <= 0:
                raise ScanError("Motor stop verification deadline expired")
            time.sleep(min(0.01, remaining))

    def wait_until_stopped(
        self,
        *,
        timeout_s: float = 5.0,
        stable_s: float = 0.2,
        tolerance_um: float = 0.1,
    ) -> None:
        """Verify stationary motors without issuing any motion command.

        Parameters
        ----------
        timeout_s : float
            Maximum verification time, including bounded serial exchanges.
        stable_s : float
            Required interval of non-busy, stable card-axis positions.
        tolerance_um : float
            Maximum displacement from the interval's initial position.
        """
        for value, name in ((timeout_s, "timeout"), (stable_s, "stable interval")):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"Stop {name} must be finite and positive")
        if not math.isfinite(tolerance_um) or tolerance_um < 0:
            raise ValueError("Position tolerance must be finite and nonnegative")
        if stable_s >= timeout_s:
            raise ValueError("Stable interval must be shorter than stop timeout")
        with self.controller.scan_transaction():
            self._require_owner()
            self._wait_until_stopped(
                time.monotonic() + timeout_s, stable_s, tolerance_um
            )

    def stop(
        self, *, timeout_s: float = 5.0, allow_controller_halt: bool = False
    ) -> None:
        """Stop and verify actual motion, retaining ownership on uncertainty.

        Parameters
        ----------
        timeout_s : float
            Overall stop/verification deadline; must exceed the 0.2 s settling
            observation. Already stopped scans receive no stop command.
        allow_controller_halt : bool
            Permit global HALT after a failed scan stop. The caller must own all
            motion on this controller and exclude other acquisition/move users;
            this flag does not itself acquire that ownership. Other prepared
            sessions prevent escalation. Default is no global HALT.
        """
        if not math.isfinite(timeout_s) or timeout_s <= 0.2:
            raise ValueError("Stop timeout must be finite and greater than 0.2 s")
        if type(allow_controller_halt) is not bool:
            raise ValueError("Controller HALT authorization must be boolean")
        with self.controller.scan_transaction():
            self._require_owner()
            deadline = time.monotonic() + timeout_s
            try:
                idle, _ = self._motion_sample(deadline)
            except Exception:  # Unknown traffic must be drained before another command.
                self._resynchronize_stop_replies(deadline)
                idle = False
            if idle:
                try:
                    self._wait_until_stopped(
                        min(deadline, time.monotonic() + 0.5), 0.2, 0.1
                    )
                    return
                except Exception:
                    self._resynchronize_stop_replies(deadline)
            try:
                with self._deadline_io(deadline):
                    self.controller._scan_ack(
                        f"{self.capabilities.card_address}SCAN X=80"
                    )
            except Exception:
                # A lost ACK cannot prove stopping, but subsequent strict
                # stationary readback can still establish a successful stop.
                pass
            try:
                verify_deadline = (
                    min(deadline, time.monotonic() + 0.5)
                    if allow_controller_halt
                    else deadline
                )
                self._wait_until_stopped(verify_deadline, 0.2, 0.1)
                return
            except Exception as error:
                if not allow_controller_halt:
                    self.cleanup_errors = (str(error),)
                    raise
                if any(
                    session is not self
                    for session in self.controller._scan_sessions.values()
                ):
                    self.cleanup_errors = (
                        "Controller HALT conflicts with another scan",
                    )
                    raise ScanError(self.cleanup_errors[0]) from error
            self._resynchronize_stop_replies(deadline)
            try:
                with self._deadline_io(deadline):
                    self.controller._scan_ack("HALT")
            except Exception:
                # Lost HALT acknowledgements also require actual motion proof.
                pass
            try:
                self._resynchronize_stop_replies(deadline)
                self._wait_until_stopped(deadline, 0.2, 0.1)
            except Exception as error:
                self.cleanup_errors = (str(error),)
                raise

    def restore(self) -> None:
        """Stop, then attempt every saved setting; retain failures for retry."""
        with self.controller.scan_transaction():
            if self.closed:
                return
            self._require_owner()
            caps, saved = self.capabilities, self.snapshot
            input_mode = "IN0_INT" in caps.firmware_modules
            if input_mode:
                try:
                    # Keep external start disabled across every restoration retry.
                    self._write_values("TTL", {"X": 0})
                except Exception as error:
                    self.cleanup_errors = (f"Cannot disable external start: {error}",)
                    self.stop()
                    raise
            # Do not rewrite motion settings while the scan may still be active.
            try:
                self.stop()
            except Exception as error:
                self.cleanup_errors = (str(error),)
                raise
            commands = [
                ("SPEED", {caps.fast_axis: saved.speed}, False),
                ("ACCEL", {caps.fast_axis: saved.acceleration}, False),
                # Tiger forces slow-axis positions to zero while Z=9 disables
                # that axis. Restore its selector before its saved positions.
                ("SCAN", dict(saved.scan), True),
                ("SCANR", dict(saved.scanr), True),
                ("SCANV", dict(saved.scanv), True),
            ]
            errors = []
            for command, values, addressed in commands:
                try:
                    self._write_values(command, values, addressed=addressed)
                except Exception as error:  # noqa: BLE001
                    errors.append(f"{command}: {error}")
            if saved.ttl_input is not None and saved.ttl_input != 100:
                if not errors or not input_mode or saved.ttl_input == 0:
                    try:
                        self._write_values("TTL", {"X": saved.ttl_input})
                    except Exception as error:  # noqa: BLE001
                        errors.append(f"TTL: {error}")
                else:
                    errors.append("TTL rearming deferred until motion settings restore")
            self.cleanup_errors = tuple(errors)
            if errors:
                raise ScanError("Scan restoration incomplete: " + "; ".join(errors))
            del self.controller._scan_sessions[caps.card_address or "ms2000"]
            self.closed = True

    def __enter__(self) -> PreparedScan:  # noqa: PYI034
        self._require_owner()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.restore()
