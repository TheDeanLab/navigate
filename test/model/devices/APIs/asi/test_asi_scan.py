"""Stateful serial emulation of ASI scan discovery and owned scan sessions."""

import threading
from collections import deque
from copy import deepcopy
from dataclasses import replace

import pytest
import serial

from navigate.model.devices.APIs.asi.asi_MFC_controller import MFCTwoThousand
from navigate.model.devices.APIs.asi.asi_MS2000_controller import MS2000Controller
from navigate.model.devices.APIs.asi.asi_tiger_controller import (
    ASIException,
    TigerController,
)
from navigate.model.devices.APIs.asi.scan_protocol import ScanError, ScanProgram


class ScanSerial:
    """Model wire framing and runtime settings without mocking checked exchanges."""

    timeout = 0.01
    write_timeout = 0.01
    is_open = True

    def __init__(self, *, ms2000=False, ttl=0, module="ENC_INT_2"):
        self.ms2000 = ms2000
        self.unlabeled_scan = False
        self.mask_disabled_slow_positions = False
        self.scan_endpoint_decimal_places = None
        self.module = module
        self.version = "v3.45" if not ms2000 else "Version: USB-9.52"
        self.commands = []
        self.mutations = []
        self.reply = deque()
        self.overrides = {}
        self.fail_once = {}
        self.short_writes = set()
        self.on_write = None
        self.close_count = 0
        self.motor_busy = set()
        self.positions = {axis: 0.0 for axis in "XYZ"}
        self.settings = {
            ("", "SPEED"): {"X": 0.5, "Y": 0.5, "Z": 0.5},
            ("", "ACCEL"): {"X": 10.0, "Y": 10.0, "Z": 10.0},
            ("", "BACKLASH"): {"X": 0.0, "Y": 0.0, "Z": 0.0},
        }
        for card in ("",) if ms2000 else ("1", "2"):
            self.settings[card, "SCAN"] = {
                "Y": 0.0,
                "Z": 9.0 if card == "2" else 1.0,
                "F": 0.0,
            }
            self.settings[card, "SCANR"] = {"X": 0.0, "Y": 1.0, "Z": 100.0}
            self.settings[card, "SCANV"] = {
                "X": 0.0,
                "Y": 1.0,
                "Z": 3.0,
                "F": 50.0,
                "T": 0.1,
            }
            self.settings[card, "TTL"] = {"X": float(ttl)}
        self.states = {"": "I", "1": "I", "2": "I"}

    def reset_input_buffer(self):
        self.reply.clear()

    def reset_output_buffer(self):
        pass

    def read_all(self):
        return b""

    def close(self):
        self.close_count += 1

    def read_until(self, separator=b"\n", size=65536):
        assert separator == b"\n"
        return self.reply.popleft() if self.reply else b""

    def readline(self):
        return self.read_until()

    def write(self, payload):
        assert payload.endswith(b"\r")
        # The existing WHERE adapter adds its own terminator before the shared
        # legacy sender appends another. Checked scan exchanges use exactly one.
        if not payload.startswith(b"WHERE "):
            assert not payload.endswith(b"\r\r")
        command = payload.rstrip(b"\r").decode("ascii")
        self.commands.append(command)
        if self.on_write:
            self.on_write(command)
        if command in self.short_writes:
            return len(payload) - 1
        override = self.fail_once.pop(command, None)
        if override is None:
            override = self.overrides.get(command)
        if isinstance(override, Exception):
            raise override
        if override is not None:
            self.reply.extend(override if isinstance(override, list) else [override])
        else:
            self.reply.extend(self.respond(command))
        return len(payload)

    def build(self, card):
        axes = ("X", "Y", "Z") if not card else (("X", "Y") if card == "1" else ("Z",))
        types = tuple("z" if axis == "Z" else "x" for axis in axes)
        lines = [
            "TIGER_COMM" if not self.ms2000 else "MS2000",
            "Motor Axes: " + " ".join(axes),
            "Axis Types: " + " ".join(types),
        ]
        if not self.ms2000:
            addresses = tuple("2" if axis == "Z" else "1" for axis in axes)
            lines.extend(
                (
                    "Axis Addr: " + " ".join(addresses),
                    "Hex Addr: "
                    + " ".join(f"{ord(address):02X}" for address in addresses),
                )
            )
        lines.extend(("SCAN_MODULE", self.module))
        return [(line + "\r\n").encode("ascii") for line in lines]

    def respond(self, command):
        card = command[0] if command[0] in "12" else ""
        rest = command[1:] if card else command
        operation, _, arguments = rest.partition(" ")
        if operation == "BU":
            return self.build(card)
        if operation == "V":
            return [(self.version + "\r\n").encode("ascii")]
        if operation == "Z2B":
            axis = arguments[0]
            return [f":A {axis}={1 if axis == 'Y' else 0}\r\n".encode("ascii")]
        if operation == "CNTS":
            return [f":A {arguments[0]}=100000\r\n".encode("ascii")]
        if operation == "INFO":
            return [b":N-1\r\n"]
        if operation == "RS":
            return [
                f":A {arguments[0]}={'B' if arguments[0] in self.motor_busy else 'N'}\r\n".encode(
                    "ascii"
                )
            ]
        if operation == "WHERE":
            return [
                (
                    ":A "
                    + " ".join(str(self.positions[axis]) for axis in arguments.split())
                    + "\r\n"
                ).encode("ascii")
            ]
        if operation in ("MOVE", "HOME", "HERE"):
            self.mutations.append(command)
            return [b":A\r\n"]
        if operation == "HALT":
            self.mutations.append(command)
            self.states[card] = "I"
            self.motor_busy.clear()
            return [b":A\r\n"]
        if operation == "SCAN" and arguments == "X?" and not self.ms2000:
            return [f":A X={self.states[card]}\r\n".encode("ascii")]
        if operation == "SCAN" and arguments in ("X=83", "X=80", ""):
            self.mutations.append(command)
            self.states[card] = "I" if arguments == "X=80" else "S"
            return [b":A\r\n"]
        if operation == "S":
            operation = "SPEED"
        values = self.settings[card, operation]
        if "?" in arguments:
            if (
                operation == "SCANV"
                and self.mask_disabled_slow_positions
                and self.settings[card, "SCAN"]["Z"] == 9
            ):
                values = dict(values, X=0, Y=0)
            if operation == "SCAN" and self.unlabeled_scan:
                return [
                    (
                        ":A "
                        + " ".join(
                            f"{values[token[0]]:g}" for token in arguments.split()
                        )
                        + "\r\n"
                    ).encode("ascii")
                ]
            result = ":A " + " ".join(
                f"{token[0]}="
                + (
                    f"{values[token[0]]:.{self.scan_endpoint_decimal_places}f}"
                    if operation in ("SCANR", "SCANV")
                    and token[0] in ("X", "Y")
                    and self.scan_endpoint_decimal_places is not None
                    else f"{values[token[0]]:g}"
                )
                for token in arguments.split()
            )
            return [(result + "\r\n").encode("ascii")]
        self.mutations.append(command)
        for token in arguments.split():
            key, value = token.split("=")
            values[key] = float(value)
        return [b":A\r\n"]


@pytest.fixture
def tiger():
    controller = TigerController("emulated-port", 115200)
    controller.serial = ScanSerial()
    controller.default_axes_sequence = ["X", "Y", "Z"]
    return controller


def capabilities(controller, axis="Z"):
    return controller.discover_scan_capabilities(
        axis, encoder_output="ENC_INT_2", encoder_axis=axis
    )


def program(**changes):
    return replace(
        ScanProgram(0.25, 0.75, 0.1, (-1, 2), encoder_divider=100, acceleration_ms=20),
        **changes,
    )


def test_discovery_is_opt_in_read_only_and_targets_nondefault_card(tiger):
    assert tiger.serial.commands == []
    caps = capabilities(tiger)
    assert caps.family == "tiger"
    assert (caps.fast_axis, caps.card_address, caps.axis_id, caps.card_axes) == (
        "Z",
        "2",
        0,
        ("Z",),
    )
    assert caps.encoder_counts_per_mm == 100000
    assert caps.supports_managed_scan
    assert tiger.serial.commands == ["BU X", "2BU X", "Z2B Z?", "2V", "CNTS Z?"]
    assert tiger.serial.mutations == []
    assert tiger.serial.close_count == 0
    assert tiger.safe_to_write.is_set()


def test_discovery_uses_card_local_axis_index_not_global_position(tiger):
    caps = capabilities(tiger, "Y")
    assert (caps.axis_id, caps.card_address, caps.card_axes) == (1, "1", ("X", "Y"))


def test_discovery_does_not_infer_installed_output_from_firmware(tiger):
    caps = tiger.discover_scan_capabilities("Z")
    assert "ENC_INT_2" in caps.firmware_modules
    assert caps.encoder_output is None and caps.encoder_axis is None
    with pytest.raises(ScanError, match="Declare"):
        tiger.prepare_scan(caps, program())
    assert not tiger.serial.mutations


def test_embedded_cr_and_crlf_build_framing_both_parse(tiger):
    lines = tiger.serial.build("")
    tiger.serial.overrides["BU X"] = (
        b"\r".join(line.rstrip(b"\r\n") for line in lines) + b"\r\n"
    )
    assert capabilities(tiger).fast_axis == "Z"


@pytest.mark.parametrize("reply", [b"", b":N-5\r\n", b":A X=0\r", b"\xff\r\n"])
def test_bad_framed_replies_fail_and_release_shared_transaction(tiger, reply):
    tiger.serial.overrides["BU X"] = reply
    with pytest.raises(ScanError):
        capabilities(tiger)
    assert tiger.safe_to_write.is_set()
    assert tiger._scan_transaction_thread is None
    tiger.serial.overrides.clear()
    assert capabilities(tiger).supports_scan


@pytest.mark.parametrize(
    "failure",
    [serial.SerialException("lost port"), serial.SerialTimeoutException("timeout")],
)
def test_serial_write_exception_releases_transaction(tiger, failure):
    tiger.serial.overrides["BU X"] = failure
    with pytest.raises(type(failure)):
        capabilities(tiger)
    assert tiger.safe_to_write.is_set()
    tiger.serial.overrides.clear()
    assert capabilities(tiger).supports_scan


def test_short_write_fails_without_consuming_a_response(tiger):
    tiger.serial.short_writes.add("BU X")
    with pytest.raises(ScanError, match="Incomplete.*write"):
        capabilities(tiger)
    assert not tiger.serial.reply
    assert tiger.safe_to_write.is_set()


def test_tiger_accepts_a_framed_empty_ack_but_not_a_missing_reply(tiger):
    tiger.serial.overrides["2SCAN X=80"] = b"\r\n"
    tiger.stop_scan("Z")
    tiger.serial.overrides["2SCAN X=80"] = b""
    with pytest.raises(ScanError, match="Missing"):
        tiger.stop_scan("Z")
    assert tiger.safe_to_write.is_set()


@pytest.mark.parametrize("timeout", [None, 0, -1, 6])
@pytest.mark.parametrize("attribute", ["timeout", "write_timeout"])
def test_unbounded_serial_timeout_is_rejected_before_write(tiger, timeout, attribute):
    setattr(tiger.serial, attribute, timeout)
    with pytest.raises(ScanError, match="bounded"):
        capabilities(tiger)
    assert not tiger.serial.commands
    assert tiger.safe_to_write.is_set()


@pytest.mark.parametrize(
    "query,reply",
    [
        ("Z2B Z?", b":A Z=1\r\n"),
        ("Z2B Z?", b":A Z=0.5\r\n"),
        ("CNTS Z?", b":A Z=nan\r\n"),
        ("CNTS Z?", b":A Z=-100\r\n"),
    ],
)
def test_invalid_axis_index_or_encoder_scale_is_not_accepted(tiger, query, reply):
    tiger.serial.overrides[query] = reply
    with pytest.raises(ScanError):
        capabilities(tiger)
    assert not tiger.serial.mutations


def test_discovery_rejects_card_mapping_disagreement(tiger):
    tiger.serial.overrides["2BU X"] = tiger.serial.build("1")
    with pytest.raises(ScanError, match="disagrees"):
        capabilities(tiger)


def test_discovery_rejects_card_axis_type_disagreement(tiger):
    tiger.serial.overrides["2BU X"] = [
        line.replace(b"Axis Types: z", b"Axis Types: x")
        for line in tiger.serial.build("2")
    ]
    with pytest.raises(ScanError, match="disagree"):
        capabilities(tiger)


def test_discovery_rejects_card_local_index_pointing_at_another_axis(tiger):
    tiger.serial.overrides["Z2B Y?"] = b":A Y=0\r\n"
    with pytest.raises(ScanError, match="index"):
        capabilities(tiger, "Y")


def test_tiger_legacy_commands_have_explicit_card_and_separated_integer_fields(tiger):
    tiger.scanr(0.2, 0.8, 0.001, axis="Z")
    tiger.scanv(0, 0, 1.0, 25, axis="Z")
    tiger.start_scan("Z")
    tiger.stop_scan("Z")
    assert tiger.serial.mutations == [
        "2SCANR X=0.2 Y=0.8 Z=100",
        "2SCANV X=0 Y=0 Z=1 F=25",
        "2SCAN Y=0 Z=9 F=0",
        "2SCANV X=0 Y=0 Z=1",
        "2SCAN X=83",
        "2SCAN X=80",
    ]


def test_tiger_axis_free_stop_does_not_guess_between_cards(tiger):
    with pytest.raises(ScanError, match="unambiguous"):
        tiger.stop_scan()
    assert not tiger.serial.mutations


def test_legacy_distance_quantization_never_coarsens_requested_pitch(tiger):
    tiger.scanr(0, 1, enc_divide=0.000026, axis="Z")
    assert tiger.serial.mutations == ["2SCANR X=0 Y=1 Z=2"]


@pytest.mark.parametrize("lines", [0, -1, 1.2, True, float("nan")])
def test_scanv_rejects_invalid_line_counts_before_hardware(tiger, lines):
    with pytest.raises(ValueError):
        tiger.scanv(0, 0, lines, 0, axis="Z")
    assert not tiger.serial.commands


def test_tiger_start_requires_actual_idle_scan_state(tiger):
    tiger.serial.states["2"] = "a"
    with pytest.raises(ScanError, match="idle"):
        tiger.start_scan("Z")
    assert not tiger.serial.mutations


def test_ms2000_clears_axis_roles_uses_toggle_and_whole_controller_halt(monkeypatch):
    monkeypatch.setattr(
        "navigate.model.devices.APIs.asi.asi_scan.time.sleep", lambda delay: None
    )
    controller = MS2000Controller("emulated-port", 115200)
    controller.serial = ScanSerial(ms2000=True)
    caps = capabilities(controller, "Y")
    assert caps.family == "ms2000" and caps.card_address is None
    assert caps.overshoot_units == "factor" and not caps.supports_managed_scan
    with pytest.raises(ScanError, match="Managed"):
        controller.prepare_scan(caps, program())
    assert not controller.serial.mutations
    controller.scanv(0, 1, 2, 1.1, "Y")
    controller.start_scan("Y")
    controller.stop_scan("Y")
    assert controller.serial.mutations == [
        "SCANV X=0 Y=1 Z=2 F=1.1",
        "SCAN X=0 Y=0 Z=0",
        "SCAN Y=1 F=0",
        "SCANV X=0 Y=0 Z=1",
        "SCAN",
        "HALT",
    ]


def test_ms2000_halt_accepts_documented_halted_command_response(monkeypatch):
    monkeypatch.setattr(
        "navigate.model.devices.APIs.asi.asi_scan.time.sleep", lambda delay: None
    )
    controller = MS2000Controller("emulated-port", 115200)
    controller.serial = ScanSerial(ms2000=True)
    controller.serial.overrides["HALT"] = b":N-21\r\n"
    controller.stop_scan("Y")
    assert controller.serial.commands[-1] == "HALT"


def test_ms2000_does_not_treat_an_empty_framed_reply_as_an_ack(monkeypatch):
    monkeypatch.setattr(
        "navigate.model.devices.APIs.asi.asi_scan.time.sleep", lambda delay: None
    )
    controller = MS2000Controller("emulated-port", 115200)
    controller.serial = ScanSerial(ms2000=True)
    controller.serial.overrides["HALT"] = b"\r\n"
    with pytest.raises(ScanError, match="acknowledgement"):
        controller.stop_scan("Y")


def test_mfc_scan_discovery_is_explicitly_unsupported():
    controller = MFCTwoThousand("emulated-port", 115200)
    controller.serial = ScanSerial()
    with pytest.raises(ScanError, match="family"):
        capabilities(controller)
    assert not controller.serial.commands


@pytest.mark.parametrize("ttl", [0, 1, 100])
@pytest.mark.parametrize("unlabeled", [False, True])
def test_managed_scan_snapshots_verifies_starts_stops_and_restores(
    tiger, ttl, unlabeled
):
    tiger.serial.unlabeled_scan = unlabeled
    tiger.serial.settings["2", "TTL"]["X"] = ttl
    before = deepcopy(tiger.serial.settings)
    caps = capabilities(tiger)
    handle = tiger.prepare_scan(caps, program())
    assert handle.snapshot.speed == 0.5 and handle.snapshot.acceleration == 10
    assert handle.travel_envelope_mm == pytest.approx((0.248, 0.752))
    assert "2SCAN X=83" not in tiger.serial.mutations
    assert tiger.serial.settings["2", "SCANV"] == {
        "X": 0,
        "Y": 0,
        "Z": 1,
        "F": 0,
        "T": 0,
    }
    assert tiger.serial.settings["2", "TTL"]["X"] == (100 if ttl == 100 else 1)
    handle.start()
    assert tiger.serial.mutations[-1] == "2SCAN X=83"
    with pytest.raises(ScanError, match="already started"):
        handle.start()
    handle.stop()
    handle.restore()
    assert tiger.serial.settings == before
    assert handle.closed and not tiger._scan_sessions
    assert tiger.serial.close_count == 0
    if ttl == 100:
        assert not any(
            command.startswith("2TTL X=") for command in tiger.serial.mutations
        )
    else:
        assert tiger.serial.mutations[-1] == f"2TTL X={ttl}"
    count = len(tiger.serial.commands)
    handle.restore()
    assert len(tiger.serial.commands) == count


@pytest.mark.parametrize(
    "reply", [b":A 0 1\r\n", b":A nan\r\n", b":A\r\n", b":N-5\r\n"]
)
def test_scan_selector_rejects_ambiguous_or_invalid_unlabeled_reply(tiger, reply):
    caps = capabilities(tiger)
    tiger.serial.overrides["2SCAN Y?"] = reply
    with pytest.raises(ScanError):
        tiger.prepare_scan(caps, program())
    assert not tiger.serial.mutations


def test_prepare_preserves_current_acceleration_when_not_requested(tiger):
    handle = tiger.prepare_scan(capabilities(tiger), program(acceleration_ms=None))
    assert handle.acceleration_ms == 10
    assert handle.travel_envelope_mm == pytest.approx((0.249, 0.751))
    handle.restore()


@pytest.mark.parametrize("mode", [0, 5])
def test_in0_scan_disables_external_input_before_programming_and_restores_it(
    tiger, mode
):
    tiger.serial.module = "IN0_INT"
    tiger.serial.settings["2", "TTL"]["X"] = mode
    before = deepcopy(tiger.serial.settings)
    caps = tiger.discover_scan_capabilities("Z")
    handle = tiger.prepare_scan(caps, program(encoder_divider=None))
    assert tiger.serial.mutations[0] == "2TTL X=0"
    assert tiger.serial.settings["2", "TTL"]["X"] == 0
    last_stationary_check = max(
        index
        for index, command in enumerate(tiger.serial.commands)
        if command == "RS Z?"
    )
    assert tiger.serial.commands.index("2TTL X=0") < last_stationary_check
    assert last_stationary_check < tiger.serial.commands.index("SPEED Z=0.1")
    handle.start()
    handle.restore()
    assert tiger.serial.settings == before


def test_in0_scan_rejects_an_input_that_cannot_be_disabled(tiger):
    tiger.serial.module = "IN0_INT"
    tiger.serial.settings["2", "TTL"]["X"] = 100
    caps = tiger.discover_scan_capabilities("Z")
    with pytest.raises(ScanError, match="disabled"):
        tiger.prepare_scan(caps, program(encoder_divider=None))
    assert not tiger.serial.mutations


@pytest.mark.parametrize(
    "section,key,value",
    [("SPEED", "Z", 0), ("SPEED", "Z", -1), ("ACCEL", "Z", -1)],
)
def test_invalid_saved_speed_or_acceleration_fails_before_mutation(
    tiger, section, key, value
):
    tiger.serial.settings["", section][key] = value
    with pytest.raises(ScanError, match="saved"):
        tiger.prepare_scan(capabilities(tiger), program())
    assert not tiger.serial.mutations


def test_start_rejects_changed_settings_without_issuing_start(tiger):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.settings["", "SPEED"]["Z"] = 0.2
    with pytest.raises(ScanError, match="mismatch"):
        handle.start()
    assert "2SCAN X=83" not in tiger.serial.mutations
    assert not handle.started
    handle.restore()


def test_lost_start_ack_never_allows_a_second_start(tiger):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.fail_once["2SCAN X=83"] = b""
    with pytest.raises(ScanError, match="Missing"):
        handle.start()
    assert handle.started
    with pytest.raises(ScanError, match="already started"):
        handle.start()
    assert tiger.serial.commands.count("2SCAN X=83") == 1
    handle.restore()


def test_card_reservation_prevents_another_session_or_legacy_scan(tiger):
    caps = capabilities(tiger)
    handle = tiger.prepare_scan(caps, program())
    mutations = tuple(tiger.serial.mutations)
    with pytest.raises(ScanError, match="owned"):
        tiger.prepare_scan(caps, program())
    with pytest.raises(ScanError, match="owned"):
        tiger.scanv(0, 0, 1, 0, "Z")
    assert tuple(tiger.serial.mutations) == mutations
    handle.restore()


def test_legacy_writes_to_owned_card_are_blocked_but_other_cards_and_reads_work(tiger):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    mutations = tuple(tiger.serial.mutations)
    with pytest.raises(ASIException):
        tiger.set_speed({"Z": 0.2})
    assert tuple(tiger.serial.mutations) == mutations
    tiger.set_speed({"X": 0.2})
    assert tiger.serial.settings["", "SPEED"]["X"] == 0.2
    assert tiger.get_speed("Z") == 0.1
    assert tiger.get_position(["Z"]) == {"Z": 0.0}
    handle.restore()


def test_stuck_scan_stop_times_out_without_releasing_owned_settings(tiger, monkeypatch):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.overrides["2SCAN X?"] = b":A X=a\r\n"
    ticks = iter(range(1000))
    monkeypatch.setattr(
        "navigate.model.devices.APIs.asi.asi_scan.time.monotonic", lambda: next(ticks)
    )
    with pytest.raises(ScanError, match="deadline"):
        handle.stop(timeout_s=0.5)
    assert not handle.closed and tiger._scan_sessions["2"] is handle
    tiger.serial.overrides.clear()
    monkeypatch.undo()
    handle.restore()


def test_prepare_rolls_back_all_settings_after_a_configuration_failure(tiger):
    before = deepcopy(tiger.serial.settings)
    tiger.serial.fail_once["2SCANV X=0 Y=0 Z=1 F=0 T=0"] = b":N-5\r\n"
    with pytest.raises(ScanError):
        tiger.prepare_scan(capabilities(tiger), program())
    assert tiger.serial.settings == before
    assert not tiger._scan_sessions
    assert tiger.safe_to_write.is_set()


def test_preparation_readback_mismatch_is_restored_before_returning_failure(tiger):
    before = deepcopy(tiger.serial.settings)

    def clamp_readback(command):
        if command == "SPEED Z=0.1":
            tiger.serial.fail_once["SPEED Z?"] = b":A Z=0.2\r\n"

    tiger.serial.on_write = clamp_readback
    with pytest.raises(ScanError, match="mismatch"):
        tiger.prepare_scan(capabilities(tiger), program())
    assert tiger.serial.settings == before
    assert not tiger._scan_sessions
    assert "2SCAN X=83" not in tiger.serial.commands


@pytest.mark.parametrize("start", [-17.297868984687316, 17.297868984687316, 0.0000049])
def test_rounded_endpoints_prepare_start_and_restore(tiger, start: float) -> None:
    """Exercise actual wire rounding, including the reported negative endpoint."""
    tiger.serial.scan_endpoint_decimal_places = 5
    before = deepcopy(tiger.serial.settings)
    handle = tiger.prepare_scan(
        capabilities(tiger),
        program(start_mm=start, stop_mm=start + 0.5, travel_limits_mm=(-30, 30)),
    )
    handle.start()
    assert "2SCAN X=83" in tiger.serial.commands
    handle.stop()
    handle.restore()
    assert tiger.serial.settings == before
    assert not tiger._scan_sessions


@pytest.mark.parametrize("command", ["SCANR", "SCANV"])
@pytest.mark.parametrize("key", ["X", "Y"])
def test_scan_endpoint_rounding_has_fixed_absolute_limit(tiger, command, key) -> None:
    for expected in (-1000.0, -17.297865, 0.0, 17.297865, 1000.0):
        for sign in (-1, 1):
            tiger._check_values(
                {key: expected + sign * 0.000005}, {key: expected}, command=command
            )
            with pytest.raises(ScanError, match="readback mismatch"):
                tiger._check_values(
                    {key: expected + sign * 0.000006},
                    {key: expected},
                    command=command,
                )


@pytest.mark.parametrize(
    "command,key",
    [
        ("SCANR", "Z"),
        ("SCANV", "Z"),
        ("SCANV", "F"),
        ("SCANV", "T"),
        ("SCAN", "Y"),
        ("TTL", "X"),
        ("SPEED", "X"),
        ("ACCEL", "X"),
    ],
)
def test_endpoint_tolerance_does_not_relax_other_settings(tiger, command, key) -> None:
    with pytest.raises(ScanError, match="readback mismatch"):
        tiger._check_values({key: 1.000001}, {key: 1.0}, command=command)


@pytest.mark.parametrize("actual", [{}, {"X": float("nan")}, {"X": float("inf")}])
def test_endpoint_tolerance_rejects_missing_or_nonfinite_values(tiger, actual) -> None:
    with pytest.raises(ScanError, match="readback mismatch"):
        tiger._check_values(actual, {"X": 1.0}, command="SCANR")


def test_rounded_endpoint_check_still_blocks_changed_range_before_start(tiger) -> None:
    tiger.serial.scan_endpoint_decimal_places = 5
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.settings["2", "SCANR"]["X"] += 0.00001
    with pytest.raises(ScanError, match="readback mismatch"):
        handle.start()
    assert "2SCAN X=83" not in tiger.serial.commands
    handle.restore()


def test_legacy_scan_ranges_accept_rounded_endpoint_replies(tiger) -> None:
    tiger.serial.scan_endpoint_decimal_places = 5
    start = -17.297868984687316
    tiger.scanr(start, start + 0.5, enc_divide=0.001, axis="Z")
    tiger.scanv(start, start + 0.5, number_of_lines=2, axis="Z")


def test_restore_attempts_remaining_settings_and_retains_failed_owner_for_retry(tiger):
    before = deepcopy(tiger.serial.settings)
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.overrides["SPEED Z=0.5"] = b":N-5\r\n"
    tiger.serial.mutations.clear()
    with pytest.raises(ScanError, match="incomplete"):
        handle.restore()
    assert not handle.closed and tiger._scan_sessions["2"] is handle
    assert len(handle.cleanup_errors) == 1 and "SPEED" in handle.cleanup_errors[0]
    assert "ACCEL Z=10" in tiger.serial.mutations
    assert "2SCANR X=0 Y=1 Z=100" in tiger.serial.mutations
    assert "2SCANV X=0 Y=1 Z=3 F=50 T=0.1" in tiger.serial.mutations
    assert tiger.serial.mutations[-1] == "2TTL X=0"
    tiger.serial.overrides.clear()
    tiger.restore_scan("Z")
    assert handle.closed and not tiger._scan_sessions
    assert tiger.serial.settings == before


def test_failed_prepare_and_restore_leave_a_recoverable_owned_session(tiger):
    tiger.serial.fail_once["2SCANV X=0 Y=0 Z=1 F=0 T=0"] = b":N-5\r\n"
    tiger.serial.overrides["SPEED Z=0.5"] = b":N-5\r\n"
    with pytest.raises(ScanError, match="restoration also failed"):
        tiger.prepare_scan(capabilities(tiger), program())
    assert "2" in tiger._scan_sessions
    tiger.serial.overrides.clear()
    tiger.restore_scan("Z")
    assert not tiger._scan_sessions


@pytest.mark.parametrize(
    "changes,match",
    [
        ({"speed_mm_s": 5}, "rate"),
        ({"travel_limits_mm": (0.25, 0.75)}, "envelope"),
        ({"encoder_divider": 65535}, "divider"),
        ({"encoder_divider": None}, "divider"),
        ({"stop_mm": 0.2505}, "interval"),
        ({"start_mm": 0, "stop_mm": 100, "travel_limits_mm": (-1, 101)}, "interval"),
    ],
)
def test_hardware_dependent_limits_are_checked_before_mutation(tiger, changes, match):
    with pytest.raises(ScanError, match=match):
        tiger.prepare_scan(capabilities(tiger), program(**changes))
    assert not tiger.serial.mutations


@pytest.mark.parametrize("mode", [2, 7, 101])
def test_unknown_encoder_interrupt_mode_is_not_rewritten(tiger, mode):
    tiger.serial.settings["2", "TTL"]["X"] = mode
    with pytest.raises(ScanError, match="interrupt"):
        tiger.prepare_scan(capabilities(tiger), program())
    assert not tiger.serial.mutations


def test_changed_capabilities_are_rejected_before_preparation(tiger):
    caps = capabilities(tiger)
    tiger.serial.version = "v3.46"
    with pytest.raises(ScanError, match="changed"):
        tiger.prepare_scan(caps, program())
    assert not tiger.serial.mutations


def test_preparation_holds_shared_transaction_across_writes_and_verification(
    tiger, monkeypatch
):
    caps = capabilities(tiger)
    waiting = threading.Event()
    errors = []
    results = []
    original_begin = tiger._begin_transaction

    def begin():
        if threading.current_thread().name == "other-owner":
            waiting.set()
        original_begin()

    monkeypatch.setattr(tiger, "_begin_transaction", begin)

    def read():
        try:
            results.append(tiger.get_position(["Z"]))
        except Exception as error:  # noqa: BLE001 - surface worker failures to pytest
            errors.append(error)

    worker = threading.Thread(target=read, name="other-owner", daemon=True)

    def on_write(command):
        if command == "SPEED Z=0.1":
            worker.start()
            assert waiting.wait(timeout=2)
            assert "WHERE Z" not in tiger.serial.commands

    tiger.serial.on_write = on_write
    handle = tiger.prepare_scan(caps, program())
    worker.join(timeout=2)
    assert not worker.is_alive() and not errors
    assert results == [{"Z": 0.0}]
    assert tiger.serial.commands[-1] == "WHERE Z"
    tiger.serial.on_write = None
    handle.restore()


@pytest.mark.parametrize(
    "command", ["MOVE Z", "HOME Z", "HERE Z", "HOME", "ES Z-", "2ENSYNC Z-"]
)
def test_unassigned_and_broadcast_motion_cannot_bypass_owned_card_guard(tiger, command):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    before = tuple(tiger.serial.commands)
    with pytest.raises(ASIException):
        tiger.send_command(command)
    assert tuple(tiger.serial.commands) == before
    assert tiger.safe_to_write.is_set()
    tiger.send_command("MOVE X")
    assert tiger.read_response() == ":A"
    assert tiger.get_position(["Z"]) == {"Z": 0.0}
    handle.restore()


def test_restore_attempts_stop_when_initial_scan_state_query_fails(tiger):
    before = deepcopy(tiger.serial.settings)
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.fail_once["2SCAN X?"] = b":N-5\r\n"
    tiger.serial.commands.clear()
    handle.restore()
    assert tiger.serial.commands[:3] == ["2SCAN X?", "2SCAN X=80", "2SCAN X?"]
    assert handle.closed and tiger.serial.settings == before


def test_restore_can_continue_after_lost_stop_ack_when_idle_is_confirmed(tiger):
    before = deepcopy(tiger.serial.settings)
    handle = tiger.prepare_scan(capabilities(tiger), program())
    handle.start()

    def stop_executes_without_ack(command):
        if command == "2SCAN X=80":
            tiger.serial.states["2"] = "I"

    tiger.serial.on_write = stop_executes_without_ack
    tiger.serial.fail_once["2SCAN X=80"] = b""
    handle.restore()
    assert handle.closed and tiger.serial.settings == before
    assert tiger.serial.commands.count("2SCAN X=80") == 1


def test_failed_in0_restore_does_not_rearm_trigger_until_all_settings_restore(tiger):
    tiger.serial.module = "IN0_INT"
    tiger.serial.settings["2", "TTL"]["X"] = 7
    caps = tiger.discover_scan_capabilities("Z")
    handle = tiger.prepare_scan(caps, program(encoder_divider=None))
    tiger.serial.overrides["SPEED Z=0.5"] = b":N-5\r\n"
    tiger.serial.mutations.clear()
    with pytest.raises(ScanError, match="incomplete"):
        handle.restore()
    assert tiger.serial.settings["2", "TTL"]["X"] == 0
    assert "2TTL X=7" not in tiger.serial.commands
    assert not handle.closed and tiger._scan_sessions["2"] is handle
    tiger.serial.overrides.clear()
    handle.restore()
    assert handle.closed
    assert tiger.serial.settings["2", "TTL"]["X"] == 7
    assert tiger.serial.mutations[-1] == "2TTL X=7"


def test_in0_external_start_race_is_detected_after_disabling_input(tiger):
    tiger.serial.module = "IN0_INT"
    tiger.serial.settings["2", "TTL"]["X"] = 7
    before = deepcopy(tiger.serial.settings)
    raced = False

    def scan_starts_just_before_input_is_disabled(command):
        nonlocal raced
        if command == "2TTL X=0" and not raced:
            raced = True
            tiger.serial.states["2"] = "S"

    tiger.serial.on_write = scan_starts_just_before_input_is_disabled
    caps = tiger.discover_scan_capabilities("Z")
    with pytest.raises(ScanError):
        tiger.prepare_scan(caps, program(encoder_divider=None))
    assert "SPEED Z=0.1" not in tiger.serial.commands
    assert tiger.serial.commands.index("2SCAN X=80") < tiger.serial.commands.index(
        "SPEED Z=0.5"
    )
    assert tiger.serial.settings == before
    assert not tiger._scan_sessions


@pytest.mark.parametrize("backlash", [0.02, -0.02])
def test_backlash_magnitude_extends_travel_envelope_without_rewriting_tuning(
    tiger, backlash
):
    tiger.serial.settings["", "BACKLASH"]["Z"] = backlash
    handle = tiger.prepare_scan(capabilities(tiger), program())
    assert handle.travel_envelope_mm == pytest.approx((0.228, 0.772))
    handle.start()
    handle.restore()
    assert tiger.serial.settings["", "BACKLASH"]["Z"] == backlash
    assert not any("BACKLASH" in command for command in tiger.serial.mutations)


def test_backlash_can_make_an_acceleration_only_envelope_exceed_limits(tiger):
    tiger.serial.settings["", "BACKLASH"]["Z"] = 0.02
    # The acceleration-only range [0.248,0.752] fits these limits; the actual
    # conservative range including controller backlash [0.228,0.772] does not.
    with pytest.raises(ScanError, match="envelope"):
        tiger.prepare_scan(capabilities(tiger), program(travel_limits_mm=(0.24, 0.76)))
    assert not tiger.serial.mutations


def test_changed_backlash_is_detected_before_start_and_not_overwritten_on_restore(
    tiger,
):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.settings["", "BACKLASH"]["Z"] = 0.02
    with pytest.raises(ScanError, match="backlash|mismatch"):
        handle.start()
    assert "2SCAN X=83" not in tiger.serial.commands
    handle.restore()
    assert tiger.serial.settings["", "BACKLASH"]["Z"] == 0.02
    assert not any("BACKLASH" in command for command in tiger.serial.mutations)


def test_restore_enables_slow_axis_before_verifying_saved_positions(tiger):
    tiger.serial.mask_disabled_slow_positions = True
    tiger.serial.settings["2", "SCAN"]["Z"] = 1
    before = deepcopy(tiger.serial.settings)
    handle = tiger.prepare_scan(capabilities(tiger), program())
    handle.restore()
    assert tiger.serial.settings == before
    assert handle.closed


def test_expected_encoder_budget_is_read_back_without_writing_f(tiger):
    tiger.serial.overrides["2SCANR F?"] = b":A F=10\r\n"
    handle = tiger.prepare_scan(
        capabilities(tiger), program(expected_encoder_pulses=10)
    )
    handle.start()
    assert tiger.serial.commands.count("2SCANR F?") == 2
    assert not any(
        command.startswith("2SCANR ") and "F=" in command
        for command in tiger.serial.mutations
    )
    handle.restore()


@pytest.mark.parametrize(
    "reply",
    [b":A F=9\r\n", b":A F=11\r\n", b":A F=10.5\r\n", b":A F=nan\r\n", b":N-5\r\n"],
)
def test_mismatched_or_unknown_encoder_budget_prevents_start_and_restores(tiger, reply):
    before = deepcopy(tiger.serial.settings)
    tiger.serial.overrides["2SCANR F?"] = reply
    with pytest.raises(ScanError):
        tiger.prepare_scan(capabilities(tiger), program(expected_encoder_pulses=10))
    assert "2SCAN X=83" not in tiger.serial.mutations
    assert tiger.serial.settings == before
    assert not tiger._scan_sessions


def test_changed_encoder_budget_is_rejected_immediately_before_motion(tiger):
    tiger.serial.overrides["2SCANR F?"] = b":A F=10\r\n"
    handle = tiger.prepare_scan(
        capabilities(tiger), program(expected_encoder_pulses=10)
    )
    tiger.serial.overrides["2SCANR F?"] = b":A F=11\r\n"
    with pytest.raises(ScanError, match="pulse count mismatch"):
        handle.start()
    assert "2SCAN X=83" not in tiger.serial.mutations
    assert not handle.started
    handle.restore()


def test_encoder_budget_above_firmware_limit_is_rejected_before_mutation(tiger):
    with pytest.raises(ScanError, match="pulse count exceeds"):
        tiger.prepare_scan(capabilities(tiger), program(expected_encoder_pulses=65535))
    assert not tiger.serial.mutations


@pytest.fixture
def motion_clock(monkeypatch):
    """Advance verification deadlines deterministically without physical hardware."""
    now = [0.0]
    monkeypatch.setattr(
        "navigate.model.devices.APIs.asi.asi_scan.time.monotonic", lambda: now[0]
    )
    monkeypatch.setattr(
        "navigate.model.devices.APIs.asi.asi_scan.time.sleep",
        lambda delay: now.__setitem__(0, now[0] + delay),
    )
    return now


def test_natural_completion_restores_only_after_stationary_card_without_stop(
    tiger, motion_clock
):
    handle = tiger.prepare_scan(capabilities(tiger, "X"), program())
    handle.start()
    tiger.serial.states["1"] = "I"
    tiger.serial.commands.clear()
    writes = []
    tiger.serial.on_write = lambda command: writes.append((command, motion_clock[0]))
    handle.restore()
    assert handle.closed
    assert "1SCAN X=80" not in tiger.serial.commands
    assert "HALT" not in tiger.serial.commands
    assert "RS X?" in tiger.serial.commands and "RS Y?" in tiger.serial.commands
    assert all(t >= 0.2 for command, t in writes if command.startswith("SPEED X="))


def test_scan_idle_does_not_prove_motor_stopped_and_retains_owner(tiger, motion_clock):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.motor_busy.add("Z")
    before = deepcopy(tiger.serial.settings)
    with pytest.raises(ScanError, match="deadline"):
        handle.stop(timeout_s=0.6)
    assert tiger.serial.states["2"] == "I"
    assert tiger.serial.settings == before
    assert "HALT" not in tiger.serial.commands
    assert not handle.closed and tiger._scan_sessions["2"] is handle
    assert tiger.serial.timeout == tiger.serial.write_timeout == 0.01
    tiger.serial.motor_busy.clear()
    handle.restore()
    assert handle.closed


def test_explicit_whole_controller_authorization_allows_halt_recovery(
    tiger, motion_clock
):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    handle.start()
    tiger.serial.motor_busy.add("Z")
    handle.stop(timeout_s=2, allow_controller_halt=True)
    assert tiger.serial.commands.index("2SCAN X=80") < tiger.serial.commands.index(
        "HALT"
    )
    assert motion_clock[0] >= 0.6
    assert not tiger.serial.motor_busy
    assert not handle.closed  # Motion proof does not release saved-setting ownership.
    handle.restore()
    assert handle.closed


def test_global_halt_is_refused_while_another_prepared_card_is_owned(
    tiger, motion_clock
):
    first = tiger.prepare_scan(capabilities(tiger, "X"), program())
    second = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.motor_busy.add("X")
    with pytest.raises(ScanError, match="another scan"):
        first.stop(timeout_s=2, allow_controller_halt=True)
    assert "HALT" not in tiger.serial.commands
    assert not first.closed and not second.closed
    tiger.serial.motor_busy.clear()
    first.restore()
    second.restore()


@pytest.mark.parametrize("reply", [b":A\r\n", b":A Z=?\r\n", b":A NOTBUSY\r\n"])
def test_malformed_motor_status_never_allows_restore(tiger, motion_clock, reply):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.overrides["RS Z?"] = reply
    before = deepcopy(tiger.serial.settings)
    with pytest.raises(ScanError, match="Invalid motor status"):
        handle.restore()
    assert not handle.closed and tiger._scan_sessions["2"] is handle
    assert tiger.serial.settings == before
    tiger.serial.overrides.clear()
    handle.restore()


@pytest.mark.parametrize("reply", [b":A nan\r\n", b":A 0 1\r\n", b":A 1e999\r\n"])
def test_invalid_position_cannot_establish_stationarity(tiger, motion_clock, reply):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.overrides["WHERE Z"] = reply
    with pytest.raises(ScanError, match="Invalid motor position"):
        handle.wait_until_stopped()
    assert not handle.closed
    assert "2SCAN X=80" not in tiger.serial.commands


def test_nonbusy_but_drifting_position_cannot_finish_or_restore(tiger, motion_clock):
    handle = tiger.prepare_scan(capabilities(tiger), program())

    def drift(command):
        if command == "WHERE Z":
            tiger.serial.positions["Z"] += 10

    tiger.serial.on_write = drift
    with pytest.raises(ScanError, match="deadline"):
        handle.wait_until_stopped(timeout_s=0.5)
    assert not handle.closed and "2SCAN X=80" not in tiger.serial.commands
    tiger.serial.on_write = None
    handle.restore()
    assert handle.closed


def test_lost_stop_ack_requires_motor_proof_before_halt_recovery(tiger, motion_clock):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    handle.start()
    tiger.serial.motor_busy.add("Z")

    def lost_ack(command):
        if command == "2SCAN X=80":
            tiger.serial.states["2"] = "I"

    tiger.serial.on_write = lost_ack
    tiger.serial.fail_once["2SCAN X=80"] = b""
    handle.stop(timeout_s=2, allow_controller_halt=True)
    assert tiger.serial.commands.count("HALT") == 1
    assert not tiger.serial.motor_busy
    handle.restore()


def test_halt_ack_alone_never_releases_uncertain_motion(tiger, motion_clock):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.motor_busy.add("Z")
    tiger.serial.overrides["HALT"] = b":A\r\n"
    with pytest.raises(ScanError, match="deadline"):
        handle.stop(timeout_s=1, allow_controller_halt=True)
    assert tiger._scan_sessions["2"] is handle and not handle.closed
    assert handle.cleanup_errors


def test_stop_serial_deadline_restores_original_port_timeouts(tiger, motion_clock):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.timeout = tiger.serial.write_timeout = 5.0
    observed = []

    def slow_reply(command):
        if command == "WHERE Z":
            observed.append(tiger.serial.timeout)
            motion_clock[0] += tiger.serial.timeout * 2

    tiger.serial.on_write = slow_reply
    with pytest.raises(ScanError, match="deadline"):
        handle.wait_until_stopped(timeout_s=0.5)
    assert observed and max(observed) <= 0.25
    assert tiger.serial.timeout == tiger.serial.write_timeout == 5.0
    assert not handle.closed


def test_stop_does_not_start_serial_query_with_truncated_frame_budget(
    tiger, motion_clock
):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    commands = list(tiger.serial.commands)
    with pytest.raises(ScanError, match="deadline"):
        handle._motion_sample(motion_clock[0] + 0.049)
    assert tiger.serial.commands == commands


def test_halt_extra_ack_is_drained_before_fresh_motion_proof(tiger, motion_clock):
    handle = tiger.prepare_scan(capabilities(tiger), program())
    tiger.serial.motor_busy.add("Z")
    original = tiger.serial.respond
    drained = []
    original_read = tiger.serial.read_until

    def respond(command):
        result = original(command)
        if command == "HALT":
            return result + [b":A\r\n"]
        return result

    def read(*args, **kwargs):
        value = original_read(*args, **kwargs)
        if tiger.serial.commands[-1] == "HALT":
            drained.append(value)
        return value

    tiger.serial.respond = respond
    tiger.serial.read_until = read
    handle.stop(timeout_s=2, allow_controller_halt=True)
    assert drained == [b":A\r\n", b":A\r\n", b""]
    assert tiger.serial.commands.count("HALT") == 1
    assert tiger.serial.commands[-1] == "WHERE Z"
    assert not handle.closed


def test_natural_stop_check_allows_serial_latency_without_host_stop(
    tiger, motion_clock
):
    handle = tiger.prepare_scan(capabilities(tiger, "X"), program())
    handle.start()
    tiger.serial.states["1"] = "I"
    tiger.serial.commands.clear()
    tiger.serial.on_write = lambda command: motion_clock.__setitem__(
        0, motion_clock[0] + 0.008
    )
    handle.stop()
    assert "1SCAN X=80" not in tiger.serial.commands
    assert "HALT" not in tiger.serial.commands


def test_legacy_start_only_preserves_raster_configuration(tiger):
    tiger.scanr(0.2, 0.8, 0.001, axis="Y")
    tiger.scanv(0.1, 0.5, 4, 25, axis="Y")
    tiger.serial.settings["1", "SCAN"].update(Y=1, Z=0, F=1)
    before = deepcopy(tiger.serial.settings)
    tiger.serial.mutations.clear()
    tiger.start_scan("Y", is_single_axis_scan=None)
    assert tiger.serial.mutations == ["1SCAN X=83"]
    for key, values in before.items():
        for field, value in values.items():
            if key[1] != "SCAN" or field != "X":
                assert tiger.serial.settings[key][field] == value
