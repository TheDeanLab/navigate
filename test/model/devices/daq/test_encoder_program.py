"""Pure waveform, resource, and timing validation before any NI I/O."""

import json
from dataclasses import FrozenInstanceError, replace

import pytest

from navigate.model.devices.daq.encoder_program import (
    AnalogOutput,
    DigitalPulse,
    EdgeCounter,
    EncoderProgram,
)


def make_program(**changes):
    values = {
        "ao_channels": (AnalogOutput("Dev1/ao0", (0, 1, 2, 2, 1, 0)),),
        "pulses": (
            DigitalPulse("Dev1/port0/line0", "camera", 1, 2),
            DigitalPulse("Dev1/port0/line1", "illumination", 2, 5),
        ),
        "encoder_terminal": "/Dev1/PFI0",
        "inhibit_line": "Dev1/port1/line7",
        "inhibit_level": True,
        "counters": (
            EdgeCounter("position", "Dev2/ctr0", "/Dev2/PFI0"),
            EdgeCounter("frame_launch", "Dev2/ctr1", "/Dev2/PFI1"),
        ),
        "sample_rate_hz": 10_000,
        "expected_frames": 5,
        "minimum_trigger_interval_ns": 1_000_000,
        "rearm_margin_ns": 100_000,
        "camera_min_interval_ns": 800_000,
    }
    return EncoderProgram(**{**values, **changes})


def test_one_preloaded_frame_has_explicit_pulses_safe_endpoints_and_sample_budget():
    program = make_program()
    assert program.digital_samples == (0, 1, 2, 2, 2, 0)
    assert program.frame_duration_ns == 600_000
    assert program.samples_per_frame * program.expected_frames == 30
    assert program.do_port == "Dev1/port0"
    assert "dev1/port0" in program.resources
    assert "dev1/pfi0" in program.resources


def test_channel_order_waveforms_wiring_and_timing_are_bound_to_the_fingerprint():
    original = make_program()
    variants = (
        replace(original, expected_frames=6),
        replace(original, encoder_terminal="Dev1/PFI2"),
        replace(original, inhibit_level=False),
        replace(original, rearm_margin_ns=120_000),
        replace(original, ao_channels=(AnalogOutput("Dev1/ao0", (0, 1, 3, 2, 1, 0)),)),
        replace(original, pulses=tuple(reversed(original.pulses))),
    )
    assert all(item.fingerprint() != original.fingerprint() for item in variants)
    restored = EncoderProgram.from_dict(json.loads(json.dumps(original.to_dict())))
    assert restored == original
    assert restored.fingerprint() == original.fingerprint()


def test_program_owns_immutable_copies_of_caller_waveforms():
    waveform = [0, 1, 2, 2, 1, 0]
    output = AnalogOutput("Dev1/ao0", waveform)
    channels = [output]
    program = make_program(ao_channels=channels)
    waveform[2] = 9
    channels.clear()
    assert program.ao_channels[0].samples[2] == 2
    with pytest.raises(FrozenInstanceError):
        program.expected_frames = 100


@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf")])
def test_invalid_sample_clock_fails_before_execution(value):
    with pytest.raises((ValueError, TypeError)):
        make_program(sample_rate_hz=value)


@pytest.mark.parametrize(
    "changes",
    [
        {"expected_frames": 0},
        {"expected_frames": 2**32},
        {"expected_frames": True},
        {"minimum_trigger_interval_ns": 699_999, "camera_min_interval_ns": 1},
        {"minimum_trigger_interval_ns": 799_999},
        {"camera_min_interval_ns": 0},
        {"rearm_margin_ns": 0},
        {"inhibit_level": 1},
        {"encoder_terminal": "/Other/PFI0"},
        {"inhibit_line": "Dev1/port0/line7"},
    ],
)
def test_invalid_timing_or_gate_configuration_is_rejected(changes):
    with pytest.raises((ValueError, TypeError)):
        make_program(**changes)


@pytest.mark.parametrize(
    "samples",
    [(0, 0), (1, 2, 3, 0), (0, 1, 2, 1), (0, float("nan"), 0, 0), (0, 11, 0, 0)],
)
def test_unsafe_or_unrepresentable_analog_frames_are_rejected(samples):
    with pytest.raises(ValueError):
        AnalogOutput("Dev1/ao0", samples)


@pytest.mark.parametrize(
    "channel", ["Dev1/ao0:2", "Dev1/ao0,Dev1/ao1", "ao0", "../ao0"]
)
def test_channel_expansions_and_ambiguous_names_are_not_implicitly_accepted(channel):
    with pytest.raises(ValueError):
        AnalogOutput(channel, (0, 1, 1, 0))


@pytest.mark.parametrize(
    "extra",
    [
        AnalogOutput("Dev2/ao1", (0, 1, 2, 2, 1, 0)),
        AnalogOutput("dev1/ao0", (0, 1, 2, 2, 1, 0)),
        AnalogOutput("Dev1/ao1", (0, 1, 1, 0)),
    ],
)
def test_independent_timing_engines_aliases_and_different_lengths_cannot_share_frame(
    extra,
):
    original = make_program()
    with pytest.raises(ValueError):
        replace(original, ao_channels=(*original.ao_channels, extra))


@pytest.mark.parametrize(
    "pulses",
    [
        (DigitalPulse("Dev1/port0/line0", "camera", 1, 2),),
        (
            DigitalPulse("Dev1/port0/line0", "camera", 1, 2),
            DigitalPulse("Dev1/port0/line0", "illumination", 2, 3),
        ),
        (
            DigitalPulse("Dev1/port0/line0", "camera", 1, 2),
            DigitalPulse("Dev1/port0/line1", "illumination", 2, 6),
        ),
        (
            DigitalPulse("Dev1/port0/line0", "camera", 1, 2),
            DigitalPulse("Dev2/port0/line1", "illumination", 2, 3),
        ),
    ],
)
def test_ambiguous_or_unsafe_digital_patterns_cannot_be_compiled(pulses):
    with pytest.raises(ValueError):
        make_program(pulses=pulses)


def test_packed_digital_samples_use_physical_bit_number_not_list_position():
    program = make_program(
        pulses=(
            DigitalPulse("Dev1/port0/line7", "illumination", 2, 4),
            DigitalPulse("Dev1/port0/line31", "camera", 1, 2),
        )
    )
    assert program.digital_samples == (0, 2**31, 2**7, 2**7, 0, 0)


def test_observation_counters_are_independent_from_each_other():
    original = make_program()
    position = original.counters[0]
    bad_counters = (
        (position,),
        (position, replace(position, role="frame_launch")),
        (position, replace(original.counters[1], terminal=position.terminal)),
    )
    for counters in bad_counters:
        with pytest.raises(ValueError):
            replace(original, counters=counters)


def test_camera_exposure_counter_is_optional_for_daq_only_bench_work():
    original = make_program()
    observed = replace(
        original,
        counters=(
            *original.counters,
            EdgeCounter("camera_exposure", "Dev2/ctr2", "Dev2/PFI2"),
        ),
    )
    assert len(observed.counters) == 3


def test_fractional_playback_time_rounds_up_before_checking_rearm_margin():
    program = make_program(sample_rate_hz=30_000)
    assert program.frame_duration_ns == 200_000
    program = make_program(sample_rate_hz=29_999)
    assert program.frame_duration_ns == 200_007


def test_unknown_schema_or_unknown_fields_cannot_change_a_saved_program_silently():
    original = make_program().to_dict()
    with pytest.raises(ValueError):
        EncoderProgram.from_dict({**original, "schema_version": 2})
    with pytest.raises(TypeError):
        EncoderProgram.from_dict({**original, "independent_camera_trigger": True})
