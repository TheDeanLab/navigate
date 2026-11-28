"""Pure cyclic timing, resources and independently specified encoder events."""

import json
from dataclasses import FrozenInstanceError, replace

import pytest

from navigate.model.devices.daq.cyclic_program import CyclicProgram, EncoderMonitorSpec
from navigate.model.devices.daq.encoder_program import (
    AnalogOutput,
    DigitalPulse,
    EdgeCounter,
)


def make_monitor(**changes):
    values = {
        "counter": "Dev2/ctr3",
        "encoder_terminal": "/Dev2/PFI0",
        "start_terminal": "/Dev2/PFI2",
        "timebase_terminal": "/Dev2/20MHzTimebase",
        "timebase_rate_hz": 20_000_000,
        "expected_events": 5,
        "first_edge_ns": 100_000,
        "interval_ns": 600_000,
        "phase_tolerance_ns": 10_000,
        "interval_tolerance_ns": 10_000,
        "max_duration_ns": 1_000_000_000,
        "buffer_capacity": 4096,
        "read_capacity": 1024,
    }
    return EncoderMonitorSpec(**{**values, **changes})


def make_program(**changes):
    values = {
        "ao_channels": (AnalogOutput("Dev1/ao0", (0, 1, 2, 2, 1, 0)),),
        "pulses": (
            DigitalPulse("Dev1/port0/line0", "camera", 1, 2),
            DigitalPulse("Dev1/port0/line1", "illumination", 2, 5),
        ),
        "start_terminal": "/Dev1/PFI2",
        "inhibit_line": "Dev1/port1/line7",
        "inhibit_level": True,
        "counters": (
            EdgeCounter("position", "Dev2/ctr0", "/Dev2/PFI0"),
            EdgeCounter("frame_launch", "Dev2/ctr1", "/Dev2/PFI1"),
        ),
        "sample_rate_hz": 10_000,
        "expected_frames": 5,
        "camera_min_interval_ns": 500_000,
        "monitor": make_monitor(),
    }
    return CyclicProgram(**{**values, **changes})


def test_cyclic_frame_has_no_per_frame_encoder_or_rearm_configuration():
    program = make_program()
    assert program.digital_samples == (0, 1, 2, 2, 2, 0)
    assert program.samples_per_frame == 6
    assert program.total_samples == 30
    assert program.frame_duration_ns == 600_000
    assert program.duration_ns == 3_000_000
    assert not hasattr(program, "encoder_terminal")
    assert not hasattr(program, "rearm_margin_ns")
    assert not hasattr(program, "minimum_trigger_interval_ns")


def test_encoder_expectation_is_independent_from_camera_frames():
    program = make_program(monitor=make_monitor(expected_events=7))
    assert program.expected_frames == 5
    assert program.monitor.expected_events == 7


def test_frame_period_enforces_camera_limit_without_adding_a_rearm_gap():
    assert make_program(camera_min_interval_ns=600_000).frame_duration_ns == 600_000
    with pytest.raises(ValueError, match="camera timing"):
        make_program(camera_min_interval_ns=600_001)


def test_fractional_period_is_not_rounded_up_to_pass_the_camera_limit():
    program = make_program(sample_rate_hz=29_999, camera_min_interval_ns=200_006)
    assert program.frame_duration_ns == 200_007
    assert program.duration_ns == 1_000_034
    with pytest.raises(ValueError, match="camera timing"):
        make_program(sample_rate_hz=29_999, camera_min_interval_ns=200_007)


def test_waveforms_and_resource_sequences_are_defensively_frozen():
    channels = list(make_program().ao_channels)
    counters = list(make_program().counters)
    program = make_program(ao_channels=channels, counters=counters)
    channels.clear()
    counters.clear()
    assert len(program.ao_channels) == 1 and len(program.counters) == 2
    with pytest.raises(FrozenInstanceError):
        program.expected_frames = 10


def test_resources_include_shared_position_tap_and_dedicated_timestamp_counter():
    program = make_program()
    assert "dev2/ctr3" in program.resources
    assert "dev2/20mhztimebase" in program.resources
    assert "dev2/pfi2" in program.resources
    assert program.resources.count("dev2/pfi0") == 1
    with pytest.raises(ValueError, match="independently reserved"):
        make_program(monitor=make_monitor(counter="dev2/ctr0"))


def test_program_and_nested_monitor_round_trip_with_distinct_fingerprint():
    program = make_program()
    restored = CyclicProgram.from_dict(json.loads(json.dumps(program.to_dict())))
    assert restored == program
    assert restored.fingerprint() == program.fingerprint()
    assert (
        replace(
            program, monitor=replace(program.monitor, phase_tolerance_ns=5000)
        ).fingerprint()
        != program.fingerprint()
    )
    assert (
        replace(program, start_terminal="/Dev1/PFI3").fingerprint()
        != program.fingerprint()
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"sample_rate_hz": 0},
        {"sample_rate_hz": float("nan")},
        {"expected_frames": True},
        {"expected_frames": 2**32},
        {"inhibit_level": 1},
        {"start_terminal": "/Other/PFI2"},
        {"inhibit_line": "Dev1/port0/line7"},
        {"ao_channels": "Dev1/ao0"},
        {"monitor": None},
        {"camera_min_interval_ns": 0},
    ],
)
def test_invalid_cyclic_configuration_fails_before_hardware(changes):
    with pytest.raises((ValueError, TypeError)):
        make_program(**changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"counter": "Dev2/ctr0:3"},
        {"encoder_terminal": "/Other/PFI0"},
        {"start_terminal": "/Dev2/PFI0"},
        {"timebase_terminal": "/Dev2/PFI0"},
        {"timebase_rate_hz": 19_000_000},
        {"timebase_rate_hz": True},
        {"expected_events": 0},
        {"buffer_capacity": 5},
        {"buffer_capacity": 1_000_001},
        {"read_capacity": 4097},
        {"max_duration_ns": 100_000},
        {"max_duration_ns": 107_374_182_400},
        {"phase_tolerance_ns": 300_000},
        {"interval_tolerance_ns": 600_000},
        {"interval_ns": 49, "phase_tolerance_ns": 0, "interval_tolerance_ns": 0},
    ],
)
def test_invalid_monitor_routes_bounds_and_ambiguous_timing_are_rejected(changes):
    with pytest.raises((ValueError, TypeError)):
        make_monitor(**changes)


def test_monitor_max_duration_reserves_half_wrap_and_covers_expected_phase_window():
    assert make_monitor(max_duration_ns=107_374_182_399).max_duration_ns > 0
    assert make_monitor(max_duration_ns=2_510_000).expected_events == 5
    with pytest.raises(ValueError):
        make_monitor(max_duration_ns=2_509_999)
    with pytest.raises(ValueError, match="output completion"):
        make_program(monitor=make_monitor(max_duration_ns=2_510_000))


@pytest.mark.parametrize("location", ["program", "monitor"])
@pytest.mark.parametrize("version", [None, True, "1", 2])
def test_both_schema_versions_are_explicit_and_strict(location, version):
    data = make_program().to_dict()
    record = data if location == "program" else data["monitor"]
    if version is None:
        del record["schema_version"]
    else:
        record["schema_version"] = version
    with pytest.raises(ValueError):
        CyclicProgram.from_dict(data)


def test_encoder_only_fields_cannot_silently_enter_cyclic_schema():
    data = make_program().to_dict()
    with pytest.raises(TypeError):
        CyclicProgram.from_dict({**data, "rearm_margin_ns": 10})
    data["monitor"]["reset_after_wrap"] = True
    with pytest.raises(TypeError):
        CyclicProgram.from_dict(data)
