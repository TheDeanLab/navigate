"""Pure ASI scan parsing and capability contracts, without serial hardware."""

from dataclasses import FrozenInstanceError, replace

import pytest

from navigate.model.devices.APIs.asi.scan_protocol import (
    ScanAxis,
    ScanCapabilities,
    ScanError,
    ScanProgram,
    firmware_modules,
    format_number,
    number_assignment,
    parse_assignment,
    parse_build,
    parse_version,
)

# Modeled protocol fixtures: BUILD field layout follows ASI's documentation;
# these are not captures from the microscope or proof of installed modifications.
TIGER_BUILD = """TIGER_COMM
Motor Axes: X Y P Q 0
Axis Types: x x u u w
Axis Addr: 1 1 2 2 3
Hex Addr: 31 31 32 32 33
Axis Props: 4 4 16 16 0
"""
MS_BUILD = """STD_XYZ
Motor Axes: X Y Z
Axis Types: x x z
CMDS: XYZFRTM
BootLdr V:1
Hdwr REV.E
SCAN MODULE
ENC_INT_2
"""


def capabilities(**changes):
    initial = ScanCapabilities(
        "tiger",
        "Z",
        "2",
        0,
        ("Z", "F"),
        ("SCAN_MODULE", "ENC_INT_2"),
        ":A v3.54",
        100000,
        axis_type="z",
    )
    return replace(initial, **changes)


@pytest.mark.parametrize("newline", ["\r", "\n", "\r\n"])
def test_tiger_build_retains_axes_types_card_identity_and_reported_order(newline):
    axes = parse_build(TIGER_BUILD.replace("\n", newline), "tiger")
    assert axes == (
        ScanAxis("X", "x", "1"),
        ScanAxis("Y", "x", "1"),
        ScanAxis("P", "u", "2"),
        ScanAxis("Q", "u", "2"),
        ScanAxis("0", "w", "3"),
    )
    with pytest.raises(FrozenInstanceError):
        axes[0].card_address = "2"


def test_ms2000_build_has_no_card_address():
    assert parse_build(MS_BUILD, "MS2000") == (
        ScanAxis("X", "x", None),
        ScanAxis("Y", "x", None),
        ScanAxis("Z", "z", None),
    )


def test_printable_card_addresses_are_characters_not_decimal_card_numbers():
    reply = "Motor Axes: X\nAxis Types: x\nAxis Addr: A\nHex Addr: 41\n"
    assert parse_build(reply, "tiger")[0].card_address == "A"


def test_optional_hex_and_property_lists_can_be_absent():
    reply = "Motor Axes: X\nAxis Types: x\nAxis Addr: 1\n"
    assert parse_build(reply, "tiger") == (ScanAxis("X", "x", "1"),)


@pytest.mark.parametrize(
    "reply",
    [
        "",
        ":N-1",
        "STD_XY",
        "Motor Axes: X\nAxis Types:\nAxis Addr: 1",
        TIGER_BUILD.replace("X Y P Q 0", "X X P Q 0"),
        TIGER_BUILD.replace("x x u u w", "x x u u"),
        TIGER_BUILD.replace("1 1 2 2 3", "1 1 2 2"),
        TIGER_BUILD.replace("31 31 32 32 33", "31 31 32 32"),
        TIGER_BUILD.replace("31 31 32 32 33", "31 31 32 32 34"),
        TIGER_BUILD.replace("31 31 32 32 33", "31 31 32 32 NO"),
        TIGER_BUILD.replace("4 4 16 16 0", "4 4 16 16 256"),
        TIGER_BUILD.replace("4 4 16 16 0", "4 4 16 16 nope"),
        TIGER_BUILD.replace("1 1 2 2 3", "31 1 2 2 3"),
        TIGER_BUILD + "Motor Axes: X\n",
        TIGER_BUILD.replace("Axis Addr: 1 1 2 2 3\n", ""),
    ],
)
def test_incomplete_ambiguous_or_inconsistent_build_reply_is_rejected(reply):
    with pytest.raises(ScanError):
        parse_build(reply, "tiger")


@pytest.mark.parametrize("family", ["unknown", "mfc", "", None])
def test_unknown_controller_family_is_not_guessed(family):
    with pytest.raises(ScanError):
        parse_build(MS_BUILD, family)


def test_ms2000_parser_rejects_tiger_addresses():
    with pytest.raises(ScanError):
        parse_build(TIGER_BUILD, "ms2000")


def test_module_names_are_exact_and_normalize_spaces_without_false_matches():
    reply = """STD_SCAN_MODULE
SCAN MODULE
ENC INT 2
SCAN_MODULE
SCAN_MODULE_DISABLED
SCANNED
NOT SCAN MODULE
MM_SPIM
SPIM
Axis Props: SCAN MODULE
ENC_INT
"""
    assert firmware_modules(reply) == (
        "SCAN_MODULE",
        "ENC_INT_2",
        "MM_SPIM",
        "SPIM",
        "ENC_INT",
    )
    assert firmware_modules("STD_XY\nIN0_INT") == ("IN0_INT",)


@pytest.mark.parametrize("reply", [":A X=1", ":X=1 A", " :A Y=2 X = 1\r\n"])
def test_assignment_accepts_both_documented_acknowledgment_locations(reply):
    assert parse_assignment(reply, "X") == "1"
    assert number_assignment(reply, "X") == 1.0


@pytest.mark.parametrize("value", ["Horz", "Vert", "None", "I", "a", "A"])
def test_text_assignments_remain_text(value):
    assert parse_assignment(f":A X={value}", "X") == value


@pytest.mark.parametrize(
    "reply",
    [
        "",
        ":N-1",
        ":N -2\n:A X=1",
        ":A Y=1",
        ":A XX=1",
        ":A X=",
        ":A X= Y=2",
        ":A X=1 X=2",
        ":A X=1 X=",
    ],
)
def test_assignment_requires_exactly_one_complete_requested_key(reply):
    with pytest.raises(ScanError):
        parse_assignment(reply, "X")


@pytest.mark.parametrize(
    "value", ["nan", "NaN", "inf", "-inf", "1e999", "2garbage", "Horz"]
)
def test_numeric_assignment_rejects_nonfinite_or_invalid_values(value):
    with pytest.raises(ScanError):
        number_assignment(f":X={value} A", "X")


def test_numeric_assignment_retains_negative_and_exponential_readback_values():
    assert number_assignment(":A X=-1.25e-3", "X") == -0.00125


@pytest.mark.parametrize(
    "reply,expected",
    [
        (":A v3.45", (3, 45)),
        (":A Version: USB-9.52", (9, 52)),
        ("v3.20", (3, 20)),
        ("3.19", (3, 19)),
        (":A v9.54\r\n", (9, 54)),
        (":A Version: USB-9.2m", None),
        ("nonsense 3.54", None),
        (":N-1", None),
        ("", None),
        (None, None),
    ],
)
def test_version_parsing_preserves_numeric_order_without_guessing(reply, expected):
    assert parse_version(reply) == expected


def test_capabilities_keep_firmware_and_declared_wiring_separate():
    observed = capabilities()
    assert observed.supports_scan
    assert observed.supports_state_query
    assert observed.supports_managed_scan
    assert observed.supports_overshoot_distance
    assert observed.scan_patterns == ("raster", "serpentine")
    assert observed.synchronization_signals == ("scan_sync", "encoder_divided")
    assert observed.stop_scope == "card"
    assert observed.encoder_axis is None and observed.encoder_output is None
    assert observed.overshoot_units == "ms"
    assert observed.divider_limits == (1, 65534)
    assert observed.max_pulse_rate_hz == 4000
    declared = replace(observed, encoder_axis="Z", encoder_output="ENC_INT_2")
    assert declared.encoder_axis == "Z"


@pytest.mark.parametrize("axis_type", ["u", "p", "t", "w", ""])
def test_nontranslational_motor_scan_semantics_are_not_inferred(axis_type):
    value = capabilities(axis_type=axis_type)
    assert "SCAN_MODULE" in value.firmware_modules
    assert not value.supports_scan
    assert not value.supports_state_query
    assert not value.supports_managed_scan
    assert value.scan_patterns == ()
    assert value.synchronization_signals == ()


@pytest.mark.parametrize(
    "modules,supported,divider,rate",
    [
        (("SCAN MODULE", "IN0_INT"), True, None, None),
        (("SCAN_MODULE", "ENC_INT"), True, (1, 32767), None),
        (("SCAN_MODULE",), False, None, None),
        (("ENC_INT_2",), False, (1, 65534), 4000),
        (("SCAN_MODULE", "ENC_INT", "ENC_INT_2"), False, None, None),
        (("SCAN_MODULE", "IN0_INT", "ENC_INT_2"), False, None, None),
        (("ARRAY_MODULE", "IN0_INT"), False, None, None),
    ],
)
def test_capability_flags_follow_exact_module_sets(modules, supported, divider, rate):
    value = capabilities(firmware_modules=modules)
    assert value.supports_scan is supported
    assert value.divider_limits == divider
    assert value.max_pulse_rate_hz == rate
    assert value.scan_patterns == (("raster", "serpentine") if supported else ())
    signals = ()
    if supported:
        signals = (
            ("scan_sync",)
            if "IN0_INT" in value.firmware_modules
            else ("scan_sync", "encoder_divided")
        )
    assert value.synchronization_signals == signals


@pytest.mark.parametrize("version", [":A v3.19", ":A v3.18", "unrecognized"])
def test_unsupported_or_unknown_tiger_version_disables_managed_path(version):
    value = capabilities(firmware_version=version)
    assert value.supports_scan
    assert not value.supports_managed_scan
    assert not value.supports_overshoot_distance


def test_ms2000_capabilities_do_not_promise_tiger_state_or_settle_units():
    value = capabilities(
        family="ms2000",
        card_address=None,
        axis_id=None,
        firmware_version=":A Version: USB-9.54",
    )
    assert value.supports_scan
    assert not value.supports_state_query
    assert not value.supports_managed_scan
    assert not value.supports_overshoot_distance
    assert value.overshoot_units == "factor"
    assert value.stop_scope == "controller"


def test_capability_inputs_are_detached_from_lists_and_immutable():
    axes, modules = ["Z", "F"], ["SCAN_MODULE", "ENC_INT_2"]
    value = capabilities(card_axes=axes, firmware_modules=modules)
    axes.append("X")
    modules.clear()
    assert value.card_axes == ("Z", "F")
    assert value.supports_scan
    assert hash(value)
    with pytest.raises(FrozenInstanceError):
        value.fast_axis = "F"


@pytest.mark.parametrize(
    "changes",
    [
        {"encoder_axis": "X"},
        {"encoder_output": "IN0_INT"},
        {"encoder_output": "arbitrary"},
        {"encoder_counts_per_mm": 0},
        {"encoder_counts_per_mm": float("nan")},
        {"axis_id": -1},
        {"axis_id": 2},
        {"axis_id": True},
        {"card_address": "12"},
        {"card_address": None},
        {"card_axes": ("Z", "Z")},
        {"card_axes": "ZF"},
        {"firmware_modules": "SCAN_MODULE"},
    ],
)
def test_invalid_capability_records_are_rejected(changes):
    with pytest.raises(ScanError):
        capabilities(**changes)


@pytest.mark.parametrize("start,stop", [(0, 1), (1, -1), (-2, -1)])
def test_program_preserves_direction_and_is_immutable(start, stop):
    limits = [-5, 5]
    program = ScanProgram(
        start, stop, 0.12, limits, encoder_divider=100, acceleration_ms=20
    )
    limits[0] = 99
    assert program.travel_limits_mm == (-5.0, 5.0)
    assert (program.start_mm, program.stop_mm) == (start, stop)
    with pytest.raises(FrozenInstanceError):
        program.speed_mm_s = 2


@pytest.mark.parametrize(
    "changes",
    [
        {"start_mm": float("nan")},
        {"stop_mm": float("inf")},
        {"stop_mm": 0},
        {"speed_mm_s": 0},
        {"speed_mm_s": -1},
        {"speed_mm_s": True},
        {"speed_mm_s": "1"},
        {"speed_mm_s": 1e-10},
        {"start_mm": 1e-10},
        {"stop_mm": -1e-10},
        {"start_mm": 1, "stop_mm": 1 + 1e-10},
        {"travel_limits_mm": (5, -5)},
        {"travel_limits_mm": (0,)},
        {"travel_limits_mm": "05"},
        {"encoder_divider": 0},
        {"encoder_divider": -1},
        {"encoder_divider": 1.5},
        {"encoder_divider": True},
        {"acceleration_ms": -1},
        {"settling_ms": -1},
        {"extra_margin_mm": -1},
    ],
)
def test_program_validates_syntax_without_touching_hardware(changes):
    with pytest.raises(ValueError):
        replace(ScanProgram(0, 1, 0.12, (-5, 5)), **changes)


def test_program_does_not_claim_to_validate_firmware_or_travel_envelope():
    program = ScanProgram(0, 10, 100, (-1, 1), encoder_divider=70000)
    assert program.encoder_divider == 70000


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, "0"),
        (-0.0, "0"),
        (1.25, "1.25"),
        (1e-7, "0.0000001"),
        (-12, "-12"),
        (1e10, "10000000000"),
    ],
)
def test_command_number_format_has_no_scientific_notation(value, expected):
    assert format_number(value) == expected


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), -float("inf"), True, "1", 1e-10, -1e-10]
)
def test_command_number_format_rejects_invalid_or_unrepresentable_values(value):
    with pytest.raises(ValueError):
        format_number(value)


@pytest.mark.parametrize("count", [0, -1, True, 1.5, float("nan")])
def test_expected_encoder_pulses_require_positive_integer(count):
    with pytest.raises(ValueError):
        ScanProgram(
            0, 1, 0.1, (-1, 2), encoder_divider=140, expected_encoder_pulses=count
        )


def test_expected_encoder_pulses_require_divided_encoder_output():
    with pytest.raises(ValueError):
        ScanProgram(0, 1, 0.1, (-1, 2), expected_encoder_pulses=10)
