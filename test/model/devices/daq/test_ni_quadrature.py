"""Finite-source contracts; mocked tests are not electrical qualification."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.model.devices.daq.encoder_program import (
    EdgeCounter,
    EncoderProgram,
    QuadratureFrameSource,
)
from navigate.model.devices.daq.ni_encoder import NIEncoderError, NIEncoderExecutor
from navigate.model.devices.daq.ni_quadrature import NIQuadratureSource
from test.model.devices.daq.test_ni_encoder import FakeDriver, make_program


def source_spec(**changes):
    fields = dict(
        encoder_counter="Dev2/ctr4",
        position_counter="Dev2/ctr5",
        pulse_counter="Dev2/ctr0",
        pulse_counter_partner="Dev2/ctr1",
        a_terminal="/Dev2/PFI23",
        b_terminal="/Dev2/PFI21",
        output_terminal="/Dev2/PXI_Trig1",
        cycle_um=0.04,
        spacing_um=1.4,
        input_filter_ns=1000,
        anchor_tolerance_um=0.1,
    )
    fields.update(changes)
    return QuadratureFrameSource(**fields)


def source_program(**changes):
    fields = dict(
        quadrature_source=source_spec(first_distance_um=0.56),
        encoder_terminal="/Dev1/PXI_Trig1",
        counters=(
            EdgeCounter("position", "Dev1/ctr0", "/Dev1/PXI_Trig1"),
            EdgeCounter("frame_launch", "Dev1/ctr1", "/Dev1/PFI2"),
            EdgeCounter("camera_exposure", "Dev1/ctr2", "/Dev1/PFI3"),
        ),
    )
    fields.update(changes)
    return make_program(**fields)


@pytest.mark.parametrize(
    "changes",
    [
        {"cycle_um": 0.8},
        {"spacing_um": 1.41},
        {"input_filter_ns": 0},
        {"a_terminal": "/Dev2/PFI21"},
        {"pulse_counter_partner": "Dev2/ctr2"},
        {"position_counter": "Dev2/ctr4"},
        {"direction": True},
        {"first_distance_um": 0.1},
        {"first_distance_um": float("nan")},
        {"anchor_tolerance_um": 0.01},
        {"anchor_tolerance_um": 0.7},
        {"pulse_divisor": 3},
        {"output_terminal": "/Dev2/PFI36"},
    ],
)
def test_invalid_sources_fail_before_hardware(changes):
    with pytest.raises((ValueError, TypeError)):
        source_spec(**changes)


def test_unbound_source_cannot_prepare_and_first_pulse_offset_is_explicit():
    with pytest.raises(ValueError, match="Bind"):
        source_spec().initial_cycles
    source = source_spec(first_distance_um=0.56)
    assert source.cycles_per_tick == 7
    assert source.initial_cycles == 8  # First TC occurs at MAX, before wrap.
    assert replace(source, first_distance_um=0.561).initial_cycles == 9


def test_roundtrip_retains_resource_identity_and_source_fields():
    program = source_program()
    assert EncoderProgram.from_dict(program.to_dict()) == program
    assert "dev2/ctr1" in program.resources  # implicit finite partner
    assert "dev2/port0/line23" in program.resources
    assert "dev2/port0/line21" in program.resources
    assert (
        replace(
            program, quadrature_source=replace(program.quadrature_source, direction=-1)
        ).fingerprint()
        != program.fingerprint()
    )
    assert "quadrature_source" not in make_program().to_dict()


def test_conflicting_feedback_counter_and_mismatched_bus_rejected():
    with pytest.raises(ValueError, match="double"):
        source_program(
            counters=(
                EdgeCounter("position", "Dev2/ctr4", "/Dev2/PXI_Trig1"),
                EdgeCounter("frame_launch", "Dev1/ctr1", "/Dev1/PFI2"),
            )
        )
    with pytest.raises(ValueError, match="PXI line"):
        source_program(encoder_terminal="/Dev1/PXI_Trig2")


def observed_source(values, *, expected=3, done=True):
    task = SimpleNamespace(in_stream=SimpleNamespace(avail_samp_per_chan=len(values)))

    def read(**kwargs):
        assert kwargs["timeout"] == 0.010
        task.in_stream.avail_samp_per_chan = 0
        return values

    task.read = read
    owner = SimpleNamespace(
        program=source_program(expected_frames=expected),
        _tasks={
            "quad_position": task,
            "quad_pulses": SimpleNamespace(is_task_done=lambda: done),
        },
    )
    return NIQuadratureSource(owner)


@pytest.mark.parametrize("first", [53, 54, 55, 56])
def test_four_initial_phases_have_identical_frame_spacing(first):
    source = observed_source([first, first + 140, first + 280])
    source.finish()
    assert source.evidence()["latched_x4_counts"] == [first, first + 140, first + 280]
    source.poll()
    assert len(source.positions) == 3


@pytest.mark.parametrize(
    "values,message",
    [
        ([49], "First frame"),
        ([53, 53], "spacing"),
        ([53, 192], "spacing"),
        ([53, 194], "spacing"),
        ([53, 333], "spacing"),
        ([53, 193, 333, 473], "budget"),
        ([float("nan")], "Invalid"),
        ([53.5], "Invalid"),
        ([-1], "Invalid"),
    ],
)
def test_bad_positions_fail_without_rounding_or_fabricating_frames(values, message):
    with pytest.raises(ValueError, match=message):
        observed_source(values).poll()


@pytest.mark.parametrize("values,done", [([53, 193], True), ([53, 193, 333], False)])
def test_completion_requires_finite_done_and_every_position(values, done):
    with pytest.raises(ValueError, match="incomplete"):
        observed_source(values, done=done).finish()


def test_abort_drain_waits_for_the_observed_dma_tail(monkeypatch):
    source = observed_source([], done=True)
    source.positions = [53]
    polls = iter(([], [193]))

    def poll():
        source.positions.extend(next(polls))

    monkeypatch.setattr(source, "poll", poll)
    source.drain(2)
    assert source.positions == [53, 193]  # Partial budget, never inferred as three.


@pytest.mark.parametrize("observed", [None, True, 1.0, -1, 4])
def test_abort_drain_rejects_unknown_or_invalid_observations(observed):
    with pytest.raises(ValueError, match="independent count"):
        observed_source([]).drain(observed)


def test_abort_drain_reports_missing_or_extra_latches(monkeypatch):
    source = observed_source([53])
    clock = iter((0, 1, 2))
    monkeypatch.setattr(
        "navigate.model.devices.daq.ni_quadrature.time.monotonic", lambda: next(clock)
    )
    with pytest.raises(ValueError, match="disagree"):
        source.drain(2)
    with pytest.raises(ValueError, match="disagree"):
        observed_source([53, 193]).drain(1)


def prepared_source(direction=1):
    """Record NI API contracts, without simulating their electrical timing."""
    tasks = {}
    constants = SimpleNamespace(
        EncoderType=SimpleNamespace(X_1="X1", X_4="X4"),
        EncoderZIndexPhase=SimpleNamespace(AHIGH_BLOW="A1B0"),
        LengthUnits=SimpleNamespace(METERS="m"),
        ExportAction=SimpleNamespace(PULSE="pulse"),
        Edge=SimpleNamespace(RISING="rising"),
        AcquisitionType=SimpleNamespace(FINITE="finite", CONTINUOUS="continuous"),
    )

    def make_task(role):
        ci, co, timing = SimpleNamespace(), SimpleNamespace(), SimpleNamespace()

        def linear(counter, **values):
            ci.counter = counter
            for api, argument, default in (
                ("ci_encoder_decoding_type", "decoding_type", None),
                ("ci_encoder_z_index_enable", "zidx_enable", False),
                ("ci_encoder_z_index_val", "zidx_val", 0),
                ("ci_encoder_z_index_phase", "zidx_phase", None),
                ("ci_lin_encoder_dist_per_pulse", "dist_per_pulse", None),
                ("ci_lin_encoder_initial_pos", "initial_pos", 0),
            ):
                setattr(ci, api, values.get(argument, default))
            return ci

        def ticks(counter, **values):
            co.counter = counter
            co.co_ctr_timebase_src = values["source_terminal"]
            co.co_pulse_low_ticks = values["low_ticks"]
            co.co_pulse_high_ticks = values["high_ticks"]
            co.co_pulse_ticks_initial_delay = values["initial_delay"]
            return co

        def sample_clock(rate, **values):
            timing.samp_clk_src = values["source"]
            timing.samp_clk_active_edge = values["active_edge"]
            implicit(**values)

        def implicit(**values):
            timing.samp_quant_samp_mode = values["sample_mode"]
            timing.samp_quant_samp_per_chan = values["samps_per_chan"]

        timing.cfg_samp_clk_timing = sample_clock
        timing.cfg_implicit_timing = implicit
        tasks[role] = SimpleNamespace(
            ci_channels=SimpleNamespace(all=ci, add_ci_lin_encoder_chan=linear),
            co_channels=SimpleNamespace(all=co, add_co_pulse_chan_ticks=ticks),
            timing=timing,
            export_signals=SimpleNamespace(),
        )
        return tasks[role]

    source = NIQuadratureSource(
        SimpleNamespace(
            driver=SimpleNamespace(constants=constants),
            program=source_program(
                quadrature_source=source_spec(
                    first_distance_um=0.56, direction=direction
                )
            ),
            _tasks=tasks,
            _new_task=make_task,
        )
    )
    source.prepare()
    return source


@pytest.mark.parametrize("direction", [-1, 1])
def test_filtered_pfi_source_contract_keeps_the_hardware_reload_offset(direction):
    source = prepared_source(direction)
    source.verify()
    divider = source.owner._tasks["quad_divider"]
    # Actual T8 testing rejected -7 (six cycles) and verified -8 (seven).
    assert divider.ci_channels.all.ci_encoder_z_index_val == 2**32 - 8
    assert divider.export_signals.ctr_out_event_output_term == ""


@pytest.mark.parametrize(
    "role,component,attribute,value",
    [
        ("quad_divider", "ci_channels", "ci_encoder_z_index_val", 2**32 - 7),
        ("quad_divider", "ci_channels", "ci_encoder_z_input_term", "/Dev2/PFI22"),
        ("quad_divider", "ci_channels", "ci_encoder_z_index_phase", "A0B0"),
        ("quad_position", "ci_channels", "ci_encoder_decoding_type", "X1"),
        ("quad_position", "ci_channels", "ci_encoder_z_index_enable", True),
        ("quad_position", "ci_channels", "ci_encoder_a_input_dig_fltr_enable", False),
        ("quad_pulses", "co_channels", "co_ctr_timebase_src", "/Dev2/20MHzTimebase"),
        ("quad_pulses", "co_channels", "co_pulse_term", "/Dev2/PFI36"),
        ("quad_pulses", "timing", "samp_quant_samp_per_chan", 4),
        ("quad_position", "timing", "samp_clk_src", "/Dev2/PFI1"),
    ],
)
def test_coerced_source_routes_and_counting_cannot_arm(
    role, component, attribute, value
):
    source = prepared_source()
    target = getattr(source.owner._tasks[role], component)
    setattr(getattr(target, "all", target), attribute, value)
    with pytest.raises(ValueError):
        source.verify()


class LeaseSource:
    """Exercise the real executor cleanup registry with source tasks."""

    roles = NIQuadratureSource.roles

    def __init__(self, owner):
        self.owner = owner
        self.spec = owner.program.quadrature_source
        self.poll_error = False

    def discover(self):
        pass

    def prepare(self):
        for role in self.roles:
            self.owner._new_task(role).set_role(role)

    def verify(self):
        pass

    def poll(self):
        self.owner.driver.events.append(("source", "poll"))
        if self.poll_error:
            raise ValueError("invalid spatial event")

    def finish(self):
        self.poll()

    def drain(self, observed_events):
        self.poll()


def leased_executor(monkeypatch):
    monkeypatch.setattr(
        "navigate.model.devices.daq.ni_quadrature.NIQuadratureSource", LeaseSource
    )
    program = source_program()
    driver = FakeDriver(program)
    driver.system_value.devices["Dev1"].terminals.append("/Dev1/PXI_Trig1")
    release = Mock()
    executor = NIEncoderExecutor(program, driver=driver, release_owner=release)
    return executor, driver, release


def test_outputs_and_position_receiver_arm_before_source(monkeypatch):
    executor, driver, release = leased_executor(monkeypatch)
    executor.prepare()
    executor.arm()
    starts = [e[0] for e in driver.events if e[1] == "start"]
    assert starts[-3:] == list(NIQuadratureSource.roles)
    assert starts.index("ao") < starts.index("quad_position")
    executor.enable_outputs()
    executor._quadrature.poll_error = True
    status = executor.poll()
    assert status.errors and status.outputs_inhibited
    assert executor.close()
    release.assert_called_once()
    closes = [e[0] for e in driver.events if e[1] == "close"]
    assert closes.index("quad_divider") < closes.index("ao")
    stopped = next(
        i for i, e in enumerate(driver.events) if e[:2] == ("quad_pulses", "close")
    )
    receiver_closed = next(
        i for i, e in enumerate(driver.events) if e[:2] == ("quad_position", "close")
    )
    assert ("source", "poll") in driver.events[stopped + 1 : receiver_closed]


@pytest.mark.parametrize("role", NIQuadratureSource.roles)
def test_partial_source_arm_closes_every_task(monkeypatch, role):
    executor, driver, release = leased_executor(monkeypatch)
    executor.prepare()
    driver.failures.add((role, "start"))
    with pytest.raises(NIEncoderError):
        executor.arm()
    assert all(task.closed for task in driver.tasks)
    release.assert_called_once()


@pytest.mark.parametrize("role", NIQuadratureSource.roles)
def test_source_clear_failure_retains_shared_lease(monkeypatch, role):
    executor, driver, release = leased_executor(monkeypatch)
    executor.prepare()
    executor.arm()
    driver.failures.add((role, "close"))
    assert not executor.close()
    assert executor.requires_external_recovery
    assert all(t.closed for t in driver.tasks if t.role not in (role, "inhibit"))
    driver.failures.clear()
    assert not executor.close()  # A lost native handle is not retryable proof.
    release.assert_not_called()
