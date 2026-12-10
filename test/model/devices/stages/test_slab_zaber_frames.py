"""Zaber/NI binding regressions; no physical timing is inferred from mocks."""

from copy import deepcopy
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.devices.daq.encoder_program import EdgeCounter
from navigate.model.physical_sweep import PhysicalEncoderSession
from test.model.devices.daq.test_ni_quadrature import source_spec
from test.model.devices.stages.test_slab_zaber import (
    bench,
    sdk,
    profile_data,
    plan_for,
    spec_for,
    assert_no_settings_writes,
)


def frame_profile():
    data = profile_data()
    data["native"] = None
    data["motion"]["return_speed_um_s"] = 500.0
    data["stage"]["encoder_output"] = "T8"
    data["stage"]["encoder_counts_per_mm"] = 100000
    data["stage"]["adapter_settings"]["frame_trigger"] = dict(
        encoder_port=2,
        interpolation=2000,
        output_width_ns=6400,
    )
    source = source_spec(
        encoder_counter="counter/ctr4",
        position_counter="counter/ctr5",
        pulse_counter="counter/ctr0",
        pulse_counter_partner="counter/ctr1",
        a_terminal="/counter/PFI23",
        b_terminal="/counter/PFI21",
        output_terminal="/counter/PXI_Trig1",
    )
    program = data["daq"]["program"]
    program["quadrature_source"] = asdict(source)
    program["encoder_terminal"] = "/waveform/PXI_Trig1"
    program["counters"] = [
        asdict(c)
        for c in (
            EdgeCounter("position", "sync/ctr0", "/sync/PXI_Trig1"),
            EdgeCounter("frame_launch", "sync/ctr1", "/sync/PFI2"),
            EdgeCounter("camera_exposure", "sync/ctr2", "/sync/PFI3"),
        )
    ]
    return data


@pytest.fixture
def frame_bench(bench, monkeypatch):
    def approved():
        bench.stage._servo_profiles.last_verification = {"profile_sha256": "approved"}

    monkeypatch.setattr(bench.stage, "verify_servo_profile", approved)
    for axis, settings in zip(bench.sdk.axes, bench.settings):
        settings.update(
            {
                "encoder.port.default": 2,
                "encoder.2.mode": 3,
                "encoder.2.out.enable": 1,
                "encoder.2.out.interpolation": 2000,
                "encoder.2.out.width": 6400,
                "encoder.2.interpolation": 20000,
            }
        )
        axis.settings.convert_from_native_units.side_effect = (
            lambda key, value, unit: value
            / (1000 if key in ("pos", "encoder.2.pos") else 1638.4)
        )
    saved = deepcopy(bench.settings)
    yield bench
    bench.settings[:] = saved
    bench.offsets[:] = [0, 0]
    owner = bench.stage.controller.slab_owner
    if owner:
        owner.stop(natural=False)
        owner.restore()
        owner.release()


def frame_plan(**kwargs):
    plan = plan_for(**kwargs)
    return replace(plan, calibration=replace(plan.calibration, encoder_step_um=0.01))


@pytest.mark.parametrize("direction", [-1, 1])
def test_finite_source_binds_the_actual_encoder_after_positioning(
    frame_bench, direction
):
    adapter = frame_bench.adapter(frame_profile())
    plan = frame_plan(direction=direction)
    adapter.preflight(plan, native=False)
    assert adapter.supports_encoder_frame_events
    session = adapter.create_session((spec_for(plan),), {})
    session.prepare()
    program = session.bind_frame_source(
        adapter.profile.program(plan.sweeps[0].frame_count)
    )
    assert program.quadrature_source.direction == direction
    assert program.quadrature_source.first_distance_um == pytest.approx(47)
    assert (
        session.evidence["frame_source_anchor"]["encoder_um"]
        == frame_bench.positions[0]
    )
    assert_no_settings_writes(frame_bench)


@pytest.mark.parametrize(
    "setting,value",
    [
        ("encoder.2.out.enable", 0),
        ("encoder.2.out.interpolation", 100),
        ("encoder.2.out.width", 25),
        ("encoder.port.default", 1),
        ("encoder.2.mode", 1),
        ("encoder.2.interpolation", 10000),
    ],
)
def test_wrong_output_settings_fail_before_any_motion(frame_bench, setting, value):
    frame_bench.settings[0][setting] = value
    adapter = frame_bench.adapter(frame_profile())
    with pytest.raises(ValueError, match="output|scale"):
        adapter.preflight(frame_plan(), native=False)
    for axis in frame_bench.sdk.axes:
        axis.generic_command.assert_not_called()
    assert_no_settings_writes(frame_bench)


def test_frame_source_requires_approved_tuning(frame_bench, monkeypatch):
    monkeypatch.setattr(frame_bench.stage, "verify_servo_profile", lambda: None)
    frame_bench.stage._servo_profiles.last_verification = None
    with pytest.raises(ValueError, match="approved servo"):
        frame_bench.adapter(frame_profile()).preflight(frame_plan(), native=False)


def test_higher_rate_and_wrong_calibration_fail_before_motion(frame_bench):
    with pytest.raises(ValueError, match="10 Hz"):
        frame_bench.adapter(frame_profile()).preflight(
            frame_plan(speed=1400), native=False
        )
    with pytest.raises(ValueError, match="Calibration"):
        frame_bench.adapter(frame_profile()).preflight(plan_for(), native=False)


def test_drift_after_anchor_blocks_scan_without_retuning(frame_bench):
    adapter = frame_bench.adapter(frame_profile())
    plan = frame_plan()
    adapter.preflight(plan, native=False)
    session = adapter.create_session((spec_for(plan),), {})
    session.prepare()
    session.bind_frame_source(adapter.profile.program(plan.sweeps[0].frame_count))
    commands = sum(a.generic_command.call_count for a in frame_bench.sdk.axes)
    frame_bench.offsets[0] = 0.08
    with pytest.raises(TimeoutError, match="settling"):
        session.start()
    assert sum(a.generic_command.call_count for a in frame_bench.sdk.axes) == commands
    assert_no_settings_writes(frame_bench)


def test_half_configured_source_is_rejected(frame_bench):
    data = frame_profile()
    del data["stage"]["adapter_settings"]["frame_trigger"]
    with pytest.raises(ValueError, match="together"):
        frame_bench.adapter(data)


def test_enabled_output_also_limits_approach_and_return_speed(frame_bench):
    data = frame_profile()
    data["motion"]["return_speed_um_s"] = 2000
    with pytest.raises(ValueError, match="approach/return"):
        frame_bench.adapter(data).preflight(frame_plan(), native=False)


def test_alias_resolution_preserves_all_four_source_counter_reservations():
    profile = SlabInstrument.from_dict(frame_profile())
    program = profile.program(21)
    assert program.quadrature_source.encoder_counter == "PXI1Slot3/ctr4"
    assert {
        "pxi1slot3/ctr0",
        "pxi1slot3/ctr1",
        "pxi1slot3/ctr4",
        "pxi1slot3/ctr5",
    } <= set(program.resources)


def test_physical_session_binds_after_positioning_before_creating_ni(frame_bench):
    adapter = frame_bench.adapter(frame_profile())
    plan = frame_plan(direction=-1)
    adapter.preflight(plan, native=False)
    created = []
    ni = Mock()

    def create(program):
        motion = frame_bench.stage.controller.slab_owner
        assert motion.prepared and not motion.started
        assert program.quadrature_source.first_distance_um == pytest.approx(47)
        assert program.quadrature_source.direction == -1
        ni.program = program
        created.append(program)
        return ni

    backend = SimpleNamespace(
        clock=Mock(),
        program=adapter.profile.program,
        config=adapter.profile.to_dict(),
        motion_adapter=adapter,
        camera_adapter=Mock(),
        daq=SimpleNamespace(create_encoder_sweep=create),
        suspend_polling=None,
    )
    session = PhysicalEncoderSession(backend, spec_for(plan), 4)
    session.prepare()
    assert session.evidence["ni_program"] == created[0].to_dict()
    ni.prepare.assert_called_once()
    assert_no_settings_writes(frame_bench)
    ni.close.return_value = False
    ni.quadrature_evidence.return_value = {"latched_x4_counts": [4699]}
    with pytest.raises(RuntimeError, match="made safe"):
        session.inhibit_outputs()
    assert session.evidence["quadrature_frame_source"]["latched_x4_counts"] == [4699]
    assert not session._ni_closed
