"""NI API contract tests; these mocks do not establish electrical behavior."""

import json
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from navigate.model.devices.daq.encoder_program import (
    AnalogOutput,
    DigitalPulse,
    EdgeCounter,
    EncoderProgram,
)
from navigate.model.devices.daq.ni_encoder import NIEncoderError, NIEncoderExecutor


def make_program(**changes):
    fields = {
        "ao_channels": (AnalogOutput("Dev1/ao0", (0, 1, 1, 0, 0, 0, 0, 0)),),
        "pulses": (
            DigitalPulse("Dev1/port0/line0", "camera", 1, 2),
            DigitalPulse("Dev1/port0/line1", "illumination", 2, 5),
        ),
        "encoder_terminal": "/Dev1/PFI4",
        "inhibit_line": "Dev1/port1/line0",
        "inhibit_level": True,
        "counters": (
            EdgeCounter("position", "Dev1/ctr0", "/Dev1/PFI1"),
            EdgeCounter("frame_launch", "Dev1/ctr1", "/Dev1/PFI2"),
            EdgeCounter("camera_exposure", "Dev1/ctr2", "/Dev1/PFI3"),
        ),
        "sample_rate_hz": 100_000,
        "expected_frames": 3,
        "minimum_trigger_interval_ns": 120_000,
        "rearm_margin_ns": 20_000,
        "camera_min_interval_ns": 100_000,
    }
    fields.update(changes)
    return EncoderProgram(**fields)


class ChannelCollection:
    def __init__(self, names, **properties):
        self.channel_names = list(names)
        self.properties = properties

    def __getitem__(self, name):
        assert name in self.channel_names
        return SimpleNamespace(**self.properties)


def fake_device(name="Dev1", model="PXIe-6363"):
    ao_count = 32 if model == "PXIe-6738" else 4
    line_count = 2 if model == "PXIe-6738" else 32
    return SimpleNamespace(
        product_type=model,
        dev_serial_num=1234,
        is_simulated=False,
        ao_samp_clk_supported=True,
        ao_physical_chans=ChannelCollection(f"{name}/ao{i}" for i in range(ao_count)),
        do_lines=ChannelCollection(
            [f"{name}/port0/line{i}" for i in range(line_count)]
            + [f"{name}/port1/line{i}" for i in range(8)]
            + [f"{name}/port2/line{i}" for i in range(8)]
        ),
        do_ports=ChannelCollection([f"{name}/port0"], do_samp_clk_supported=True),
        ci_physical_chans=ChannelCollection(f"{name}/ctr{i}" for i in range(4)),
        terminals=[f"/{name}/PFI{i}" for i in range(16)],
    )


class FakeChannels:
    def __init__(self, task, kind):
        self.task, self.kind = task, kind
        self.all = SimpleNamespace()

    def add_ao_voltage_chan(self, channel, **kwargs):
        self.task.set_role("ao")
        self.task.event("add_ao", channel, kwargs)
        return self.all

    def add_do_chan(self, channel, **kwargs):
        self.task.set_role("do" if channel.endswith("port0") else "inhibit")
        self.task.event("add_do", channel, kwargs)
        return self.all

    def add_ci_count_edges_chan(self, channel, **kwargs):
        role = next(
            item.role
            for item in self.task.driver.program.counters
            if item.counter == channel
        )
        self.task.set_role(role)
        self.task.event("add_ci", channel, kwargs)
        return self.all


class FakeTiming:
    def __init__(self, task):
        self.task = task
        self.samp_clk_max_rate = 1_000_000.0

    def cfg_samp_clk_timing(self, rate, **kwargs):
        self.task.event("timing", rate, kwargs)
        self.samp_clk_rate = rate
        self.samp_clk_src = kwargs.get("source", "OnboardClock")
        self.samp_clk_active_edge = kwargs.get("active_edge", "rising")
        self.samp_quant_samp_mode = kwargs["sample_mode"]
        self.samp_quant_samp_per_chan = kwargs["samps_per_chan"]


class FakeStartTrigger:
    def __init__(self, task):
        self.task = task
        self.retriggerable = False
        self.trig_type = "none"

    def cfg_dig_edge_start_trig(self, source, trigger_edge):
        self.task.event("trigger", source, trigger_edge)
        self.dig_edge_src = source
        self.dig_edge_edge = trigger_edge
        self.trig_type = "digital"

    def disable_start_trig(self):
        self.task.event("disable_trigger")
        self.trig_type = "none"


class FakeTask:
    def __init__(self, driver):
        self.driver = driver
        self.role = None
        self.closed = False
        self.started = False
        self.done = False
        self.ao_channels = FakeChannels(self, "ao")
        self.do_channels = FakeChannels(self, "do")
        self.ci_channels = FakeChannels(self, "ci")
        self.timing = FakeTiming(self)
        self.triggers = SimpleNamespace(start_trigger=FakeStartTrigger(self))
        self.out_stream = SimpleNamespace(
            output_onbrd_buf_size=2047, total_samp_per_chan_generated=0
        )
        self.writes = []

    def set_role(self, role):
        if self.role is not None:
            return
        previous = self.driver.latest.get(role)
        if role in ("ao", "do") and previous is not None and previous.closed:
            role = f"safe_{role}"
        self.role = role
        self.driver.latest[role] = self

    def event(self, operation, *data):
        self.driver.events.append((self.role, operation, *data))
        if (self.role, operation) in self.driver.failures:
            raise RuntimeError(f"injected {self.role} {operation}")

    def write(self, data, *, auto_start, timeout):
        self.event("write", auto_start, timeout)
        self.writes.append(np.array(data, copy=True))
        if auto_start:
            self.started = True
        if (self.role, "short_write") in self.driver.failures:
            return 0
        return 1 if auto_start else np.asarray(data).shape[-1]

    def control(self, action):
        self.event("commit", action)
        override = self.driver.overrides.get(self.role)
        if override is not None:
            override(self)

    def start(self):
        self.event("start")
        self.started = True

    def stop(self):
        self.event("stop")
        self.started = False

    def close(self):
        self.event("close")
        self.closed = True
        self.started = False

    def read(self, *, timeout):
        self.event("read", timeout)
        return self.driver.counts[self.role]

    def is_task_done(self):
        self.event("done")
        return self.done


class FakeDriver:
    def __init__(self, program):
        self.program = program
        self.events = []
        self.tasks = []
        self.latest = {}
        self.failures = set()
        self.overrides = {}
        self.counts = {item.role: 0 for item in program.counters}
        self.constants = SimpleNamespace(
            LineGrouping=SimpleNamespace(CHAN_FOR_ALL_LINES="all_lines"),
            AcquisitionType=SimpleNamespace(FINITE="finite"),
            RegenerationMode=SimpleNamespace(ALLOW_REGENERATION="regenerate"),
            Edge=SimpleNamespace(RISING="rising"),
            CountDirection=SimpleNamespace(COUNT_UP="up"),
            TriggerType=SimpleNamespace(NONE="none"),
            TaskMode=SimpleNamespace(TASK_COMMIT="commit"),
        )
        self.system_value = SimpleNamespace(
            devices={"Dev1": fake_device()},
            driver_version=SimpleNamespace(
                major_version=25, minor_version=1, update_version=0
            ),
        )
        self.system = SimpleNamespace(
            System=SimpleNamespace(local=lambda: self.system_value)
        )

    def Task(self):
        task = FakeTask(self)
        self.tasks.append(task)
        return task

    def complete_frames(self, count=None):
        """Supply observations; no physical timing is inferred by this fake."""
        count = self.program.expected_frames if count is None else count
        for role in self.counts:
            self.counts[role] = count
        for role in ("ao", "do"):
            task = self.latest[role]
            task.out_stream.total_samp_per_chan_generated = (
                count * self.program.samples_per_frame
            )
        self.latest["do"].done = count == self.program.expected_frames


def make_executor(**program_changes):
    program = make_program(**program_changes)
    driver = FakeDriver(program)
    releases = []
    executor = NIEncoderExecutor(
        program, driver=driver, release_owner=lambda: releases.append("released")
    )
    return executor, driver, releases


def start(executor):
    executor.prepare()
    executor.arm()
    executor.enable_outputs()


def test_construction_is_inert_and_unused_close_releases_without_device_access():
    executor, driver, releases = make_executor()
    assert executor.state == "new" and driver.tasks == []
    assert executor.poll().position_events is None
    assert executor.close() and executor.close()
    assert releases == ["released"] and driver.tasks == []


def test_preloads_exactly_one_frame_and_finite_do_uses_ao_clock_only():
    executor, driver, _ = make_executor()
    executor.prepare()
    ao, do = driver.latest["ao"], driver.latest["do"]
    assert ao.timing.samp_quant_samp_per_chan == 8
    assert do.timing.samp_quant_samp_per_chan == 24
    assert ao.out_stream.output_buf_size == do.out_stream.output_buf_size == 8
    assert ao.triggers.start_trigger.retriggerable
    assert do.triggers.start_trigger.trig_type == "none"
    assert do.timing.samp_clk_src == "/Dev1/ao/SampleClock"
    assert ao.ao_channels.all.ao_use_only_on_brd_mem
    assert do.do_channels.all.do_use_only_on_brd_mem
    assert ao.out_stream.regen_mode == do.out_stream.regen_mode == "regenerate"
    assert ao.writes[0].shape == do.writes[0].shape == (8,)
    np.testing.assert_array_equal(do.writes[0], [0, 1, 2, 2, 2, 0, 0, 0])
    assert not any(event[1] == "start" for event in driver.events)
    first_commit = next(
        i for i, event in enumerate(driver.events) if event[1] == "commit"
    )
    inhibit_write = next(
        i for i, event in enumerate(driver.events) if event[:2] == ("inhibit", "write")
    )
    assert inhibit_write < first_commit
    assert executor.hardware.to_dict()["sample_rate_hz"] == 100_000
    assert executor.hardware.to_dict()["devices"][0]["serial_number"] == 1234


def test_receivers_arm_before_ao_and_enabling_has_a_fresh_activity_check():
    executor, driver, _ = make_executor()
    executor.prepare()
    executor.arm()
    starts = [event[0] for event in driver.events if event[1] == "start"]
    assert starts == ["position", "frame_launch", "camera_exposure", "do", "ao"]
    assert executor.poll().outputs_inhibited
    driver.counts["position"] = 1
    with pytest.raises(NIEncoderError, match="before output enable"):
        executor.enable_outputs()
    assert all(bool(value) for value in driver.latest["inhibit"].writes)


def test_arm_once_poll_does_not_restart_or_upload_and_retains_real_counts():
    executor, driver, releases = make_executor()
    start(executor)
    driver.complete_frames()
    for _ in range(3):
        status = executor.poll()
        assert (
            status.position_events
            == status.frame_launches
            == status.camera_exposures
            == 3
        )
        assert status.do_done and not status.errors
    for role in ("ao", "do"):
        assert len(driver.latest[role].writes) == 1
        assert sum(event[:2] == (role, "start") for event in driver.events) == 1
    final = executor.finish()
    assert final.state == "finished" and final.outputs_inhibited and not final.errors
    assert executor.poll() == final
    assert final.to_dict()["frame_launches"] == 3 and releases == ["released"]
    assert driver.latest["safe_do"].writes[-1] == 0
    assert driver.latest["safe_ao"].writes[-1] == 0


def test_software_sample_counts_never_substitute_for_observed_frame_launches():
    executor, driver, _ = make_executor()
    start(executor)
    driver.latest["ao"].out_stream.total_samp_per_chan_generated = 24
    driver.latest["do"].out_stream.total_samp_per_chan_generated = 24
    driver.latest["do"].done = True
    status = executor.poll()
    assert status.frame_launches == 0 and status.position_events == 0
    result = executor.finish()
    assert result.errors and result.state != "finished"


def test_counter_reads_allow_bounded_driver_latency(monkeypatch):
    executor, driver, _ = make_executor()
    original_read = FakeTask.read

    def delayed_read(self, *, timeout):
        assert 0 < timeout <= 0.010
        if timeout < 0.001:
            raise TimeoutError("Counter latch not ready for an immediate read")
        return original_read(self, timeout=timeout)

    monkeypatch.setattr(FakeTask, "read", delayed_read)
    start(executor)
    driver.complete_frames()
    final = executor.finish()
    assert final.state == "finished" and not final.errors
    assert final.position_events == final.frame_launches == final.camera_exposures == 3


def test_counter_read_timeout_remains_fatal_without_retry_or_substitution(monkeypatch):
    executor, driver, _ = make_executor()
    start(executor)
    driver.complete_frames()
    calls = []

    def timed_out_read(*, timeout):
        calls.append(timeout)
        raise TimeoutError("Counter read deadline expired")

    monkeypatch.setattr(driver.latest["frame_launch"], "read", timed_out_read)
    status = executor.poll()
    assert len(calls) == 1
    assert status.frame_launches == 0
    assert status.position_events == status.camera_exposures == 3
    assert status.errors and status.outputs_inhibited
    executor.close()


@pytest.mark.parametrize(
    "counter_role", ["position", "frame_launch", "camera_exposure"]
)
def test_counter_regression_fails_without_guessing_rollover_and_inhibits(counter_role):
    executor, driver, _ = make_executor()
    start(executor)
    driver.counts[counter_role] = 2
    assert not executor.poll().errors
    driver.counts[counter_role] = 1
    status = executor.poll()
    assert any("regressed" in error for error in status.errors)
    assert status.outputs_inhibited
    assert executor.close()


def test_extra_position_edges_are_not_silently_treated_as_frame_launches():
    executor, driver, _ = make_executor()
    start(executor)
    driver.complete_frames()
    executor.poll()
    driver.counts["position"] = 4
    status = executor.poll()
    assert status.position_events == 4 and status.frame_launches == 3
    assert any("extra position" in error for error in status.errors)
    assert status.outputs_inhibited


@pytest.mark.parametrize(
    "override,pattern",
    [
        (lambda task: setattr(task.out_stream, "output_onbrd_buf_size", 7), "fit both"),
        (lambda task: setattr(task.timing, "samp_clk_rate", 90_000), "Coerced"),
        (lambda task: setattr(task.timing, "samp_clk_max_rate", 90_000), "maximum"),
        (
            lambda task: setattr(task.triggers.start_trigger, "retriggerable", False),
            "readback",
        ),
        (
            lambda task: setattr(task.ao_channels.all, "ao_use_only_on_brd_mem", False),
            "readback",
        ),
        (
            lambda task: setattr(task.timing, "samp_quant_samp_mode", "continuous"),
            "Finite",
        ),
    ],
)
def test_invalid_ao_readbacks_fail_before_any_waveform_start(override, pattern):
    executor, driver, releases = make_executor()
    driver.overrides["ao"] = override
    with pytest.raises(NIEncoderError, match=pattern):
        executor.prepare()
    assert not any(event[1] == "start" for event in driver.events)
    assert releases == ["released"]


def test_finite_do_rejection_is_not_replaced_with_continuous_generation():
    executor, driver, releases = make_executor()
    driver.failures.add(("do", "commit"))
    with pytest.raises(NIEncoderError, match="do commit"):
        executor.prepare()
    assert driver.latest["do"].timing.samp_quant_samp_mode == "finite"
    assert not any(event[1] == "start" for event in driver.events)
    assert releases == ["released"]


@pytest.mark.parametrize("role", ["ao", "do", "position", "frame_launch"])
def test_partial_arm_failure_closes_every_task_and_keeps_gate_inhibited(role):
    executor, driver, releases = make_executor()
    executor.prepare()
    driver.failures.add((role, "start"))
    with pytest.raises(NIEncoderError, match="Cannot arm"):
        executor.arm()
    assert all(task.closed for task in driver.tasks)
    assert all(bool(value) for value in driver.latest["inhibit"].writes)
    assert releases == ["released"]


def test_failed_clear_permanently_retains_owner_and_continues_other_cleanup():
    executor, driver, releases = make_executor()
    start(executor)
    driver.failures.add(("ao", "close"))
    assert not executor.close()
    assert releases == [] and driver.latest["do"].closed
    assert driver.latest["position"].closed
    assert "safe_ao" not in driver.latest
    driver.failures.clear()
    assert not executor.close() and not executor.close()
    assert releases == [] and "safe_ao" not in driver.latest
    assert driver.events.count(("ao", "close")) == 1
    assert not driver.latest["inhibit"].closed
    assert executor.requires_external_recovery


@pytest.mark.parametrize(
    "role", ["ao", "do", "position", "safe_ao", "safe_do", "inhibit"]
)
@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_native_clear_handle_loss_cannot_be_recovered_by_noop_close(
    monkeypatch, role, error_type
):
    executor, driver, releases = make_executor()
    start(executor)
    original_close = FakeTask.close
    attempted = []

    def close_with_native_handle_loss(task):
        if task.role != role:
            return original_close(task)
        attempted.append(task)
        if len(attempted) == 1:
            # Native nidaqmx Task.close discards the handle even if clear raises.
            task._handle = None
            raise error_type("clear failed after native handle was discarded")
        # A second native close only warns and returns None; this is not proof
        # that the original task was successfully cleared or hardware is safe.
        assert task._handle is None
        return None

    monkeypatch.setattr(FakeTask, "close", close_with_native_handle_loss)
    assert not executor.close()
    poisoned_task = driver.latest[role]
    writes_before_retry = len(poisoned_task.writes)
    assert not executor.close()
    assert not executor.close()
    assert len(attempted) == 1
    assert len(poisoned_task.writes) == writes_before_retry
    assert releases == [] and executor.requires_external_recovery
    assert any("clear is unconfirmed" in error for error in executor.poll().errors)
    assert driver.latest["frame_launch"].closed
    if role == "inhibit":
        assert not executor.poll().outputs_inhibited
    else:
        assert not driver.latest["inhibit"].closed
        assert bool(driver.latest["inhibit"].writes[-1])


def test_failed_safe_write_keeps_owner_until_successful_retry():
    executor, driver, releases = make_executor()
    start(executor)
    driver.failures.add(("safe_do", "write"))
    assert not executor.close()
    assert releases == [] and not driver.latest["inhibit"].closed
    assert not executor.requires_external_recovery
    driver.failures.clear()
    assert executor.close() and releases == ["released"]


def test_inhibit_failure_still_attempts_every_stop_but_does_not_release():
    executor, driver, releases = make_executor()
    start(executor)
    driver.failures.add(("inhibit", "write"))
    assert not executor.close()
    assert driver.latest["ao"].closed and driver.latest["do"].closed
    assert driver.latest["frame_launch"].closed and releases == []
    driver.failures.clear()
    assert executor.close() and releases == ["released"]


def test_poll_driver_error_is_sticky_and_inhibits_without_claiming_completion():
    executor, driver, _ = make_executor()
    start(executor)
    driver.failures.add(("do", "done"))
    status = executor.poll()
    assert status.errors and status.outputs_inhibited and not status.do_done
    driver.failures.clear()
    driver.complete_frames()
    assert executor.finish().state != "finished"


def test_missing_optional_camera_exposure_count_stays_unknown():
    program = make_program()
    executor, driver, _ = make_executor(counters=program.counters[:2])
    start(executor)
    driver.complete_frames()
    assert executor.finish().camera_exposures is None


@pytest.mark.parametrize(
    "changes", [{"product_type": "PXIe-9999"}, {"is_simulated": True}]
)
def test_unsupported_device_fails_before_any_task_or_output_write(changes):
    executor, driver, releases = make_executor()
    for name, value in changes.items():
        setattr(driver.system_value.devices["Dev1"], name, value)
    with pytest.raises(NIEncoderError):
        executor.prepare()
    assert driver.tasks == [] and releases == ["released"]


def test_6738_rejects_waveform_line_outside_its_two_bit_port():
    program = make_program()
    executor, driver, _ = make_executor(
        pulses=(program.pulses[0], replace(program.pulses[1], line="Dev1/port0/line2"))
    )
    driver.system_value.devices["Dev1"] = fake_device(model="PXIe-6738")
    with pytest.raises(NIEncoderError, match="Unavailable waveform line"):
        executor.prepare()
    assert driver.tasks == []


def test_static_inhibit_cannot_alias_physical_counter_input_pin():
    executor, driver, _ = make_executor(inhibit_line="Dev1/port1/line1")
    with pytest.raises(NIEncoderError, match="aliases"):
        executor.prepare()
    assert driver.tasks == []


def test_multiple_ao_channels_preserve_order_and_safe_values():
    outputs = (
        AnalogOutput("Dev1/ao2", (2, 3, 3, 2, 2, 2, 2, 2), safe_voltage=2),
        AnalogOutput("Dev1/ao0", (0, 1, 1, 0, 0, 0, 0, 0)),
    )
    executor, driver, _ = make_executor(ao_channels=outputs)
    executor.prepare()
    np.testing.assert_array_equal(
        driver.latest["ao"].writes[0], [item.samples for item in outputs]
    )
    assert executor.close()
    np.testing.assert_array_equal(driver.latest["safe_ao"].writes[-1], [2, 0])


def test_preload_short_write_never_arms_any_output():
    executor, driver, releases = make_executor()
    driver.failures.add(("do", "short_write"))
    with pytest.raises(NIEncoderError, match="DO waveform preload was incomplete"):
        executor.prepare()
    assert not any(event[1] == "start" for event in driver.events)
    assert releases == ["released"]


def test_partial_inhibit_configuration_failure_can_be_cleared_and_retried():
    executor, driver, releases = make_executor()
    driver.failures.add(("inhibit", "add_do"))
    with pytest.raises(NIEncoderError, match="Cannot prepare"):
        executor.prepare()
    assert releases == []
    driver.failures.clear()
    assert executor.close() and releases == ["released"]


def test_failed_counter_read_does_not_skip_other_independent_observations():
    executor, driver, _ = make_executor()
    start(executor)
    driver.complete_frames()
    driver.failures.add(("position", "read"))
    status = executor.poll()
    assert status.errors and status.frame_launches == status.camera_exposures == 3
    assert status.do_done and status.outputs_inhibited


def test_failed_stop_still_clears_task_and_drives_safe_outputs():
    executor, driver, releases = make_executor()
    start(executor)
    driver.failures.add(("ao", "stop"))
    assert executor.close()
    assert driver.latest["ao"].closed
    assert driver.latest["safe_ao"].writes[-1] == 0
    assert executor.poll().errors and releases == ["released"]


def test_owner_release_failure_is_retryable_without_forgetting_cleanup():
    program = make_program()
    driver = FakeDriver(program)
    attempts = []

    def release():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("ownership callback failed")

    executor = NIEncoderExecutor(program, driver=driver, release_owner=release)
    start(executor)
    assert not executor.close()
    assert all(task.closed for task in driver.tasks)
    assert executor.close() and len(attempts) == 2


def test_counter_and_inhibit_device_identities_are_recorded():
    program = make_program()
    counters = tuple(
        replace(
            item,
            counter=item.counter.replace("Dev1", "Timing1"),
            terminal=item.terminal.replace("Dev1", "Timing1"),
        )
        for item in program.counters
    )
    executor, driver, _ = make_executor(
        counters=counters, inhibit_line="Timing1/port1/line0"
    )
    timing_device = fake_device("Timing1", "PXIe-6612")
    timing_device.dev_serial_num = 5678
    driver.system_value.devices["Timing1"] = timing_device
    executor.prepare()
    identities = executor.hardware.to_dict()["devices"]
    assert identities == (
        {"device": "Dev1", "product_type": "PXIe-6363", "serial_number": 1234},
        {"device": "Timing1", "product_type": "PXIe-6612", "serial_number": 5678},
    )


@pytest.mark.parametrize(
    "override",
    [
        lambda task: setattr(task.timing, "samp_clk_src", "/Dev1/PFI4"),
        lambda task: setattr(task.timing, "samp_quant_samp_per_chan", 8),
        lambda task: setattr(task.do_channels.all, "do_use_only_on_brd_mem", False),
    ],
)
def test_do_routing_memory_or_finite_budget_mismatch_prevents_arming(override):
    executor, driver, _ = make_executor()
    driver.overrides["do"] = override
    with pytest.raises(NIEncoderError, match="readback"):
        executor.prepare()
    assert not any(event[1] == "start" for event in driver.events)


def test_full_counts_and_done_cannot_hide_an_incomplete_digital_tail():
    executor, driver, _ = make_executor()
    start(executor)
    driver.complete_frames()
    driver.latest["do"].out_stream.total_samp_per_chan_generated = 21
    status = executor.finish()
    assert status.frame_launches == 3 and status.do_done
    assert any("sample budget" in error for error in status.errors)
    assert status.state != "finished"


def test_coerced_full_sweep_buffer_is_not_accepted_as_one_frame_regeneration():
    executor, driver, _ = make_executor()
    driver.overrides["do"] = lambda task: setattr(
        task.out_stream, "output_buf_size", 24
    )
    with pytest.raises(NIEncoderError, match="Finite regeneration"):
        executor.prepare()


@pytest.mark.parametrize("done", [None, 1, "true"])
def test_malformed_task_done_readback_is_an_error_instead_of_truthy_completion(done):
    executor, driver, _ = make_executor()
    start(executor)
    driver.complete_frames()
    driver.latest["do"].done = done
    status = executor.poll()
    assert any("task-done readback" in error for error in status.errors)
    assert status.outputs_inhibited and not status.do_done


def test_bench_runner_with_actual_executor_and_fake_ni_saves_unqualified_run(
    tmp_path, capsys
):
    from navigate.tools.ni_encoder_bench import execute_bench

    executor, driver, releases = make_executor()
    host_time = [0.0]

    def advance_host(delay):
        # The fake source remains quiet until the real executor has armed all
        # receivers and explicitly enabled the output gate.
        assert executor.state == "running"
        assert driver.latest["ao"].started and driver.latest["do"].started
        assert driver.latest["inhibit"].writes[-1].item() is False
        host_time[0] += delay
        driver.complete_frames()

    output = tmp_path / "electrical-bench"
    report = execute_bench(
        executor.program,
        output,
        wiring_revision="mocked-wiring-only",
        executor_factory=lambda program: executor,
        timeout_s=0.3,
        poll_interval_s=0.1,
        monotonic=lambda: host_time[0],
        sleep=advance_host,
    )
    assert host_time[0] == pytest.approx(0.1)
    assert "ARMED:" in capsys.readouterr().out
    assert report["execution_complete"] and report["cleanup_confirmed"]
    assert report["electrically_qualified"] is False and report["errors"] == []
    assert report["status"]["state"] == "finished"
    assert report["status"]["frame_launches"] == executor.program.expected_frames
    assert report["status"]["do_samples_generated"] == (
        executor.program.samples_per_frame * executor.program.expected_frames
    )
    assert sorted(path.name for path in output.iterdir()) == [
        "execution.json",
        "program.json",
    ]
    assert json.loads((output / "execution.json").read_text()) == json.loads(
        json.dumps(report)
    )
    assert (
        EncoderProgram.from_dict(json.loads((output / "program.json").read_text()))
        == executor.program
    )
    for role in ("ao", "do"):
        assert len(driver.latest[role].writes) == 1
        assert sum(event[:2] == (role, "start") for event in driver.events) == 1
    assert releases == ["released"]


def test_generic_daqmx_float_edge_counts_arm_and_complete():
    executor, driver, _ = make_executor()
    driver.counts = dict.fromkeys(driver.counts, 0.0)
    start(executor)
    driver.complete_frames()
    driver.counts = {role: float(value) for role, value in driver.counts.items()}
    status = executor.finish()
    assert status.state == "finished"
    assert status.camera_exposures == 3
    assert type(status.camera_exposures) is int
    assert not status.errors


@pytest.mark.parametrize(
    "value", [True, -1.0, 0.5, float("nan"), float("inf"), float(2**32), "0"]
)
def test_invalid_generic_edge_counts_fault_and_inhibit(value):
    executor, driver, _ = make_executor()
    start(executor)
    driver.counts["position"] = value
    status = executor.poll()
    assert status.errors and status.outputs_inhibited
    assert status.position_events == 0
    assert executor.close()


def test_input_filter_is_applied_to_trigger_and_all_feedback_inputs():
    executor, driver, _ = make_executor(input_filter_ns=5120)
    executor.prepare()
    trigger = executor._tasks["ao"].triggers.start_trigger
    assert trigger.dig_edge_dig_fltr_enable is True
    assert trigger.dig_edge_dig_fltr_min_pulse_width == pytest.approx(5.12e-6)
    for channel in executor._counter_channels.values():
        assert channel.ci_count_edges_dig_fltr_enable is True
        assert channel.ci_count_edges_dig_fltr_min_pulse_width == pytest.approx(5.12e-6)
    trigger.dig_edge_dig_fltr_min_pulse_width = 6.4e-6
    with pytest.raises(NIEncoderError, match="filter readback"):
        executor._verify_readbacks()
    executor.close()


@pytest.mark.parametrize("width", [-1, True, 1.5, 10000, 120000])
def test_invalid_or_feedback_rejecting_filter_is_refused(width):
    with pytest.raises((ValueError, TypeError)):
        make_program(input_filter_ns=width)


def test_filter_serialization_preserves_unfiltered_program_identity():
    program = make_program()
    assert "input_filter_ns" not in program.to_dict()
    assert EncoderProgram.from_dict(program.to_dict()) == program
    filtered = replace(program, input_filter_ns=5120)
    assert EncoderProgram.from_dict(filtered.to_dict()) == filtered
    assert filtered.to_dict() != program.to_dict()


@pytest.mark.parametrize("role", ["position", "frame_launch", "camera_exposure"])
@pytest.mark.parametrize(
    "attribute,value", [("enable", False), ("min_pulse_width", 6.4e-6)]
)
def test_feedback_filter_readback_mismatch_is_refused(
    role: str, attribute: str, value: object
) -> None:
    executor, _, _ = make_executor(input_filter_ns=5120)
    executor.prepare()
    setattr(
        executor._counter_channels[role], "ci_count_edges_dig_fltr_" + attribute, value
    )
    with pytest.raises(NIEncoderError, match="filter readback"):
        executor._verify_readbacks()
    executor.close()
