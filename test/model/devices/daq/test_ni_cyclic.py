"""Injected NI API contracts; these tests do not qualify physical cyclic timing."""

import json
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from navigate.model.devices.daq.cyclic_program import CyclicProgram, EncoderMonitorSpec
from navigate.model.devices.daq.encoder_program import (
    AnalogOutput,
    DigitalPulse,
    EdgeCounter,
)
from navigate.model.devices.daq.ni_cyclic import NICyclicExecutor
from navigate.model.devices.daq.ni_encoder import NIEncoderError
from test.model.devices.daq.test_ni_encoder import (
    FakeChannels,
    FakeDriver,
    FakeTask,
    fake_device,
)


def make_program(**changes):
    monitor = EncoderMonitorSpec(
        "Dev2/ctr3",
        "/Dev2/PFI0",
        "/Dev2/PFI2",
        "/Dev2/20MHzTimebase",
        20_000_000,
        5,
        100_000,
        600_000,
        10_000,
        10_000,
        1_000_000_000,
        buffer_capacity=16,
        read_capacity=3,
    )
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
        "monitor": monitor,
    }
    return CyclicProgram(**{**values, **changes})


class BufferedInput:
    def __init__(self, task):
        self.task = task
        self.ticks = []
        self.position = 0
        self.input_onbrd_buf_size = 127
        self.available_override = None
        self.acquired_override = None
        self.position_override = None

    @property
    def avail_samp_per_chan(self):
        self.task.event("available")
        if self.available_override is not None:
            return self.available_override
        return len(self.ticks) - self.position

    @property
    def total_samp_per_chan_acquired(self):
        self.task.event("acquired")
        if self.acquired_override is not None:
            return self.acquired_override
        return len(self.ticks)

    @property
    def curr_read_pos(self):
        self.task.event("read_position")
        if self.position_override is not None:
            return self.position_override
        return self.position


class CyclicChannels(FakeChannels):
    def add_ci_count_edges_chan(self, channel, **kwargs):
        if channel == self.task.driver.program.monitor.counter:
            self.task.set_role("encoder_monitor")
            self.task.event("add_ci", channel, kwargs)
            self.all.ci_count_edges_initial_cnt = kwargs["initial_count"]
            self.all.ci_count_edges_active_edge = kwargs["edge"]
            self.all.ci_count_edges_dir = kwargs["count_direction"]
            return self.all
        return super().add_ci_count_edges_chan(channel, **kwargs)


class CyclicTask(FakeTask):
    def __init__(self, driver):
        super().__init__(driver)
        self.ci_channels = CyclicChannels(self, "ci")
        self.triggers.arm_start_trigger = SimpleNamespace()
        self.in_stream = BufferedInput(self)


class BufferedReader:
    def __init__(self, stream):
        self.stream = stream

    def read_many_sample_uint32(self, data, *, number_of_samples_per_channel, timeout):
        task, stream = self.stream.task, self.stream
        task.event("read_buffer", number_of_samples_per_channel, timeout)
        assert data.dtype == np.uint32 and data.ndim == 1
        assert len(data) == task.driver.program.monitor.read_capacity
        assert timeout == 0
        count = number_of_samples_per_channel
        if task.driver.short_read:
            count -= 1
        begin = stream.position
        data[:count] = stream.ticks[begin : begin + count]
        stream.position += count
        if task.driver.after_read:
            task.driver.after_read()
        return count


class CyclicDriver(FakeDriver):
    def __init__(self, program):
        super().__init__(program)
        self.constants.AcquisitionType.CONTINUOUS = "continuous"
        self.constants.TriggerType.DIGITAL_EDGE = "digital"
        self.constants.TriggerUsage = SimpleNamespace(ARM_START="arm")
        self.constants.OverwriteMode = SimpleNamespace(
            DO_NOT_OVERWRITE_UNREAD_SAMPLES="no_overwrite"
        )
        self.constants.ReadRelativeTo = SimpleNamespace(CURRENT_READ_POSITION="current")
        self.stream_readers = SimpleNamespace(CounterReader=BufferedReader)
        device = fake_device("Dev2", "PXIe-6612")
        device.ci_max_size = 32
        device.ci_samp_clk_supported = True
        device.ci_samp_modes = ["continuous"]
        device.ci_trig_usage = ["arm"]
        device.terminals.append("/Dev2/20MHzTimebase")
        self.system_value.devices["Dev2"] = device
        self.short_read = False
        self.after_read = None

    def Task(self):
        task = CyclicTask(self)
        self.tasks.append(task)
        return task

    def complete(self, *, ticks=None, position=None, launches=None):
        spec = self.program.monitor
        self.counts["position"] = spec.expected_events if position is None else position
        self.counts["frame_launch"] = (
            self.program.expected_frames if launches is None else launches
        )
        for role in ("ao", "do"):
            self.latest[
                role
            ].out_stream.total_samp_per_chan_generated = self.program.total_samples
            self.latest[role].done = True
        if ticks is None:
            ticks = tuple(
                (spec.first_edge_ns + index * spec.interval_ns)
                * spec.timebase_rate_hz
                // 1_000_000_000
                for index in range(spec.expected_events)
            )
        self.latest["encoder_monitor"].in_stream.ticks.extend(ticks)


def make_executor(program=None, *, monotonic=None):
    program = make_program() if program is None else program
    driver, released, clock = CyclicDriver(program), [], [0.0]
    executor = NICyclicExecutor(
        program,
        driver=driver,
        release_owner=lambda: released.append(True),
        monotonic=(lambda: clock[0]) if monotonic is None else monotonic,
    )
    return executor, driver, released, clock


def start(executor):
    executor.prepare()
    executor.arm()
    executor.enable_outputs()


def test_constructor_and_new_close_never_touch_hardware_or_clock():
    def forbidden():
        pytest.fail("An inert executor must not inspect its host clock")

    executor, driver, released, _ = make_executor(monotonic=forbidden)
    assert executor.state == "new"
    assert executor.snapshot().monitoring.quality == "incomplete"
    assert executor.close() and executor.close()
    assert driver.events == [] and released == [True]


def test_one_preload_finite_budgets_shared_clock_and_hardware_arm_readbacks():
    executor, driver, _, _ = make_executor()
    executor.prepare()
    ao, do = driver.latest["ao"], driver.latest["do"]
    monitor = driver.latest["encoder_monitor"]
    assert ao.triggers.start_trigger.retriggerable is False
    assert ao.triggers.start_trigger.dig_edge_src == "/Dev1/PFI2"
    assert (
        ao.timing.samp_quant_samp_per_chan == do.timing.samp_quant_samp_per_chan == 30
    )
    assert do.timing.samp_clk_src == "/Dev1/ao/SampleClock"
    assert ao.out_stream.output_buf_size == do.out_stream.output_buf_size == 6
    assert len(ao.writes) == len(do.writes) == 1
    np.testing.assert_array_equal(ao.writes[0], [0, 1, 2, 2, 1, 0])
    assert monitor.ci_channels.all.ci_count_edges_term == "/Dev2/20MHzTimebase"
    assert monitor.timing.samp_clk_src == "/Dev2/PFI0"
    assert monitor.triggers.arm_start_trigger.dig_edge_src == "/Dev2/PFI2"
    assert monitor.in_stream.auto_start is False
    assert monitor.in_stream.overwrite == "no_overwrite"
    assert executor.hardware.monitor.timestamp_reference == "recognized_arm_start"
    assert executor.hardware.monitor.physical_alignment_qualified is False
    assert len(executor.hardware.devices) == 2
    assert not any(event[1] == "start" for event in driver.events)
    assert executor.close()


def test_receivers_start_before_ao_and_zero_available_never_reads_or_waits():
    executor, driver, _, _ = make_executor()
    start(executor)
    order = [event[0] for event in driver.events if event[1] == "start"]
    assert order == ["encoder_monitor", "position", "frame_launch", "do", "ao"]
    assert not any(event[1] == "read_buffer" for event in driver.events)
    assert executor.poll().monitor_sample_count == 0
    assert executor.close()


def test_complete_cyclic_sweep_drains_bounded_batches_and_retains_raw_timestamps():
    executor, driver, released, clock = make_executor()
    start(executor)
    driver.complete()
    clock[0] = 0.003
    first = executor.poll()
    assert first.ao_done and first.do_done and first.monitor_sample_count == 3
    assert first.monitor_acquired_count == 5
    assert first.monitoring.quality == "incomplete" and not first.monitoring.raw_ticks
    second = executor.poll()
    assert second.monitor_sample_count == 5
    status = executor.finish()
    assert status.state == "finished" and status.outputs_inhibited
    assert status.monitoring.quality == "valid"
    assert status.monitoring.raw_ticks == (2000, 14000, 26000, 38000, 50000)
    assert released == [True] and all(task.closed for task in driver.tasks)
    assert [event[2] for event in driver.events if event[1] == "read_buffer"] == [3, 2]
    assert len(driver.latest["ao"].writes) == len(driver.latest["do"].writes) == 1
    assert (
        driver.events.count(("ao", "start"))
        == driver.events.count(("do", "start"))
        == 1
    )
    before = len(driver.events)
    assert (
        executor.snapshot(include_ticks=True).monitoring.raw_ticks
        == status.monitoring.raw_ticks
    )
    json.dumps(executor.snapshot(include_ticks=True).to_dict(), allow_nan=False)
    assert len(driver.events) == before


def test_encoder_event_count_is_independent_of_output_frame_count():
    program = make_program()
    program = replace(program, monitor=replace(program.monitor, expected_events=7))
    executor, driver, _, clock = make_executor(program)
    start(executor)
    driver.complete()
    clock[0] = 0.004
    for _ in range(3):
        executor.poll()
    status = executor.finish()
    assert status.position_events == 7 and status.frame_launches == 5
    assert status.monitor_sample_count == 7 and status.monitoring.quality == "valid"
    assert not status.errors


@pytest.mark.parametrize("field", ["ao", "do"])
def test_every_output_requires_exact_finite_sample_budget(field):
    executor, driver, released, _ = make_executor()
    start(executor)
    driver.complete()
    driver.latest[field].out_stream.total_samp_per_chan_generated -= 1
    executor.poll()
    status = executor.finish()
    assert status.state != "finished" and status.errors
    assert released == [True]


def test_ao_done_is_required_independently_of_do_and_camera_counts():
    executor, driver, _, _ = make_executor()
    start(executor)
    driver.complete()
    driver.latest["ao"].done = False
    executor.poll()
    status = executor.finish()
    assert status.errors and not status.ao_done and status.state != "finished"


@pytest.mark.parametrize("clock_value", [1.0, 215.0, -0.1, float("nan"), True])
def test_arm_epoch_expiry_full_wrap_clock_regression_or_invalid_clock_fails(
    clock_value,
):
    executor, driver, _, clock = make_executor()
    start(executor)
    driver.complete()
    clock[0] = clock_value
    status = executor.poll()
    assert status.errors and status.outputs_inhibited
    assert status.monitoring.quality != "valid"
    assert executor.finish().state != "finished"


def test_start_wait_counts_against_wrap_bound_even_without_encoder_edges():
    executor, driver, _, clock = make_executor()
    executor.prepare()
    executor.arm()
    clock[0] = 1.0
    with pytest.raises(NIEncoderError, match="enable"):
        executor.enable_outputs()
    assert not any(not bool(value) for value in driver.latest["inhibit"].writes)


def test_long_native_read_invalidates_epoch_even_if_returned_ticks_look_valid():
    executor, driver, _, clock = make_executor()
    start(executor)
    driver.complete()
    driver.after_read = lambda: clock.__setitem__(0, 215.0)
    status = executor.poll()
    assert status.errors and status.outputs_inhibited
    assert len(executor.snapshot(include_ticks=True).monitoring.raw_ticks) == 3
    assert executor.finish().state != "finished"


@pytest.mark.parametrize(
    "ticks",
    [
        (2000, 14000, 26000, 38000),
        (2000, 14000, 26000, 38000, 50000, 62000),
        (2000, 14000, 14000, 38000, 50000),
        (2000, 14000, 500, 38000, 50000),
        (2000, 14000, 27000, 38000, 50000),
    ],
)
def test_missing_extra_duplicate_wrapped_or_drifting_encoder_data_invalidates(ticks):
    executor, driver, _, _ = make_executor()
    start(executor)
    driver.complete(ticks=ticks)
    executor.poll()
    status = executor.finish()
    assert status.errors and status.monitoring.quality != "valid"
    assert status.state != "finished"


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("available_override", 17),
        ("available_override", True),
        ("acquired_override", 0),
        ("position_override", 1),
    ],
)
def test_loss_or_malformed_buffer_readbacks_fail_closed(attribute, value):
    executor, driver, _, _ = make_executor()
    start(executor)
    driver.complete()
    setattr(driver.latest["encoder_monitor"].in_stream, attribute, value)
    assert executor.poll().errors
    assert executor.finish().state != "finished"


def test_native_counter_read_failure_still_closes_all_other_resources():
    executor, driver, released, _ = make_executor()
    start(executor)
    driver.complete()
    driver.failures.add(("encoder_monitor", "read_buffer"))
    assert executor.poll().errors
    assert executor.close()
    assert released == [True] and all(task.closed for task in driver.tasks)


def test_short_native_read_is_not_silently_retried_as_complete_evidence():
    executor, driver, _, _ = make_executor()
    start(executor)
    driver.complete()
    driver.short_read = True
    assert executor.poll().errors
    driver.short_read = False
    assert executor.finish().state != "finished"


@pytest.mark.parametrize(
    "role,operation",
    [
        ("encoder_monitor", "commit"),
        ("encoder_monitor", "start"),
    ],
)
def test_monitor_configuration_or_arm_failure_cleans_up_without_releasing_outputs(
    role, operation
):
    executor, driver, released, _ = make_executor()
    driver.failures.add((role, operation))
    with pytest.raises(NIEncoderError):
        start(executor)
    assert all(task.closed for task in driver.tasks) and released == [True]
    assert all(bool(value) for value in driver.latest["inhibit"].writes)


def test_monitor_clear_failure_retains_owner_and_requires_external_recovery():
    executor, driver, released, _ = make_executor()
    start(executor)
    driver.failures.add(("encoder_monitor", "close"))
    assert not executor.close()
    driver.failures.clear()
    assert not executor.close()
    assert executor.requires_external_recovery and released == []
    assert driver.events.count(("encoder_monitor", "close")) == 1
    assert driver.latest["ao"].closed and driver.latest["do"].closed


@pytest.mark.parametrize(
    "override",
    [
        lambda task: setattr(
            task.triggers.arm_start_trigger, "dig_edge_src", "/Dev2/PFI3"
        ),
        lambda task: setattr(task.triggers.arm_start_trigger, "trig_type", "none"),
        lambda task: setattr(task.ci_channels.all, "ci_count_edges_term", "/Dev2/PFI4"),
        lambda task: setattr(task.ci_channels.all, "ci_count_edges_initial_cnt", 1),
        lambda task: setattr(task.timing, "samp_clk_src", "/Dev2/PFI4"),
        lambda task: setattr(task.timing, "samp_quant_samp_mode", "finite"),
        lambda task: setattr(task.in_stream, "input_buf_size", 32),
        lambda task: setattr(task.in_stream, "overwrite", "overwrite"),
        lambda task: setattr(task.in_stream, "auto_start", True),
    ],
)
def test_coerced_monitor_routes_timing_or_buffer_properties_never_arm(override):
    executor, driver, released, _ = make_executor()
    driver.overrides["encoder_monitor"] = override
    with pytest.raises(NIEncoderError, match="readback"):
        executor.prepare()
    assert not any(event[1] == "start" for event in driver.events)
    assert released == [True]


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("product_type", "PXIe-6738"),
        ("is_simulated", True),
        ("ci_max_size", 64),
        ("ci_samp_clk_supported", False),
        ("ci_samp_modes", ["finite"]),
        ("ci_trig_usage", ["start"]),
    ],
)
def test_unsupported_monitor_capability_fails_before_creating_tasks(attribute, value):
    executor, driver, released, _ = make_executor()
    setattr(driver.system_value.devices["Dev2"], attribute, value)
    with pytest.raises(NIEncoderError):
        executor.prepare()
    assert driver.tasks == [] and released == [True]


def test_unsupported_source_timebase_is_rejected_without_driver_access():
    program = make_program()
    monitor = replace(program.monitor, timebase_terminal="/Dev2/PFI3")
    with pytest.raises(NIEncoderError, match="local 20 MHz"):
        NICyclicExecutor(replace(program, monitor=monitor), driver=object())


def test_inhibit_pin_alias_with_monitor_arm_is_rejected_before_any_task():
    program = make_program(inhibit_line="Dev2/port0/line2")
    executor, driver, released, _ = make_executor(program)
    with pytest.raises(NIEncoderError, match="aliases"):
        executor.prepare()
    assert driver.tasks == [] and released == [True]


def test_pre_enable_cyclic_activity_is_detected_even_without_loopback_counts():
    executor, driver, released, _ = make_executor()
    executor.prepare()
    executor.arm()
    driver.latest["ao"].out_stream.total_samp_per_chan_generated = 1
    with pytest.raises(NIEncoderError, match="enable"):
        executor.enable_outputs()
    assert released == [True]
    assert all(bool(value) for value in driver.latest["inhibit"].writes)


@pytest.mark.parametrize("failure", ["read", "clock"])
def test_empty_exception_message_cannot_skip_inhibit_or_other_task_cleanup(
    monkeypatch, failure
):
    executor, driver, released, _ = make_executor()
    start(executor)
    driver.complete()

    def empty_error(*args, **kwargs):
        raise RuntimeError()

    if failure == "read":
        monkeypatch.setattr(
            executor._monitor_reader, "read_many_sample_uint32", empty_error
        )
    else:
        monkeypatch.setattr(executor, "_monotonic", empty_error)
    status = executor.poll()
    assert status.errors and status.outputs_inhibited
    assert "RuntimeError" in status.monitoring.issues
    assert executor.close()
    assert all(task.closed for task in driver.tasks) and released == [True]
    before = len(driver.events)
    assert executor.snapshot(include_ticks=True).monitoring.quality == "invalid"
    assert len(driver.events) == before


def test_extra_edge_in_cleanup_tail_invalidates_finalized_monitor_and_retains_ticks(
    monkeypatch,
):
    executor, driver, released, clock = make_executor()
    start(executor)
    driver.complete()
    clock[0] = 0.004
    executor.poll()
    executor.poll()
    original_finish = executor._monitor.finish

    def finish_then_extra_edge(**kwargs):
        snapshot = original_finish(**kwargs)
        assert snapshot.quality == "valid"
        driver.latest["encoder_monitor"].in_stream.ticks.append(62000)
        driver.counts["position"] += 1
        return snapshot

    monkeypatch.setattr(executor._monitor, "finish", finish_then_extra_edge)
    status = executor.finish()
    assert status.state != "finished" and status.errors
    assert status.monitoring.quality == "invalid"
    assert status.monitoring.raw_ticks == (2000, 14000, 26000, 38000, 50000, 62000)
    assert released == [True]


def test_monitor_is_stopped_before_final_drain_and_never_restarted():
    executor, driver, _, clock = make_executor()
    start(executor)
    driver.complete()
    clock[0] = 0.004
    status = executor.finish()
    assert status.monitoring.quality == "valid"
    stop = driver.events.index(("encoder_monitor", "stop"))
    reads = [i for i, event in enumerate(driver.events) if event[1] == "read_buffer"]
    assert reads[0] < stop < reads[1]
    assert driver.events.count(("encoder_monitor", "start")) == 1
    assert driver.events.count(("encoder_monitor", "stop")) == 1


def test_encoder_edge_arriving_during_stop_is_drained_and_invalidates(monkeypatch):
    executor, driver, _, clock = make_executor()
    start(executor)
    driver.complete()
    clock[0] = 0.004
    task = driver.latest["encoder_monitor"]
    original_stop = task.stop

    def stop_with_last_edge():
        task.in_stream.ticks.append(62000)
        driver.counts["position"] += 1
        original_stop()

    monkeypatch.setattr(task, "stop", stop_with_last_edge)
    status = executor.finish()
    assert status.errors and status.monitoring.quality == "invalid"
    assert status.monitoring.raw_ticks == (2000, 14000, 26000, 38000, 50000, 62000)
    assert status.monitor_acquired_count == status.monitor_sample_count == 6


def test_refused_stopped_buffer_read_fails_without_restarting_monitor(monkeypatch):
    executor, driver, released, clock = make_executor()
    start(executor)
    driver.complete()
    clock[0] = 0.004
    reader = executor._monitor_reader
    original_read = reader.read_many_sample_uint32

    def refuse_stopped(*args, **kwargs):
        if not driver.latest["encoder_monitor"].started:
            raise RuntimeError("Stopped reads unsupported")
        return original_read(*args, **kwargs)

    monkeypatch.setattr(reader, "read_many_sample_uint32", refuse_stopped)
    status = executor.finish()
    assert status.errors and status.monitoring.quality == "invalid"
    assert driver.events.count(("encoder_monitor", "start")) == 1
    assert released == [True]


def test_monitor_stop_failure_never_claims_final_drain_or_reads_after_failure():
    executor, driver, released, clock = make_executor()
    start(executor)
    driver.complete()
    clock[0] = 0.004
    driver.failures.add(("encoder_monitor", "stop"))
    status = executor.finish()
    assert status.errors and status.monitoring.quality == "invalid"
    assert len([event for event in driver.events if event[1] == "read_buffer"]) == 1
    assert status.monitor_sample_count == 3
    assert all(task.closed for task in driver.tasks) and released == [True]


def test_interrupted_monitor_clear_loses_handle_without_releasing_owner(monkeypatch):
    executor, driver, released, _ = make_executor()
    start(executor)
    task = driver.latest["encoder_monitor"]
    attempts = []

    def native_close():
        attempts.append(True)
        task._handle = None
        if len(attempts) == 1:
            raise KeyboardInterrupt()

    monkeypatch.setattr(task, "close", native_close)
    assert not executor.close()
    assert not executor.close()
    assert len(attempts) == 1 and released == []
    assert executor.requires_external_recovery
    assert driver.latest["ao"].closed and driver.latest["do"].closed


@pytest.mark.parametrize("arrival", ["between_buffer_queries", "during_read"])
def test_new_edges_between_nonatomic_buffer_queries_are_not_reported_as_loss(
    monkeypatch, arrival
):
    executor, driver, _, clock = make_executor()
    start(executor)
    driver.complete(ticks=(2000, 14000, 26000))
    clock[0] = 0.003
    stream = driver.latest["encoder_monitor"].in_stream
    added = []

    def append_tail():
        if not added:
            added.append(True)
            stream.ticks.extend((38000, 50000))

    if arrival == "during_read":
        driver.after_read = append_tail
    else:
        original = BufferedInput.avail_samp_per_chan.fget

        def available_then_arrive(instance):
            value = original(instance)
            append_tail()
            return value

        monkeypatch.setattr(
            BufferedInput, "avail_samp_per_chan", property(available_then_arrive)
        )
    first = executor.poll()
    assert not first.errors and first.monitor_sample_count == 3
    result = executor.finish()
    assert result.state == "finished" and result.monitoring.quality == "valid"
    assert result.monitor_sample_count == result.monitor_acquired_count == 5
