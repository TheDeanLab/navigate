"""Encoder and cyclic sweeps share one conservative, retained NI owner."""

import gc
import sys
import types
import weakref

import pytest

from navigate.model.devices.daq.encoder_program import (
    AnalogOutput,
    DigitalPulse,
    EdgeCounter,
    EncoderProgram,
)
from test.model.devices.daq.test_daq_ni import _build_ni_daq, _FakeTask
from test.model.devices.daq.test_daq_ni import ni_module as _ni_module_fixture

ni_module = _ni_module_fixture


class InertCyclicExecutor:
    """Exercise factory ownership without any native driver entry point."""

    def __init__(self, program, *, driver=None, release_owner=None):
        self.program = program
        self.driver = driver
        self.release_owner = release_owner
        self.can_close = True

    def close(self):
        if self.can_close:
            self.release_owner()
        return self.can_close


@pytest.fixture
def cyclic_executor(monkeypatch):
    module = types.ModuleType("navigate.model.devices.daq.ni_cyclic")
    module.NICyclicExecutor = InertCyclicExecutor
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


@pytest.fixture
def cyclic_program():
    from navigate.model.devices.daq.cyclic_program import (
        CyclicProgram,
        EncoderMonitorSpec,
    )

    return CyclicProgram(
        ao_channels=(AnalogOutput("Bench/ao0", (0, 1, 1, 1, 1, 0)),),
        pulses=(
            DigitalPulse("Bench/port0/line0", "camera", 1, 2),
            DigitalPulse("Bench/port0/line1", "illumination", 1, 4),
        ),
        start_terminal="/Bench/PFI2",
        inhibit_line="Inhibit/port0/line0",
        inhibit_level=True,
        counters=(
            EdgeCounter("position", "Monitor/ctr0", "/Monitor/PFI0"),
            EdgeCounter("frame_launch", "Monitor/ctr1", "/Monitor/PFI1"),
        ),
        sample_rate_hz=10_000,
        expected_frames=5,
        camera_min_interval_ns=500_000,
        monitor=EncoderMonitorSpec(
            counter="Monitor/ctr3",
            encoder_terminal="/Monitor/PFI0",
            start_terminal="/Monitor/PFI2",
            timebase_terminal="/Monitor/20MHzTimebase",
            timebase_rate_hz=20_000_000,
            expected_events=5,
            first_edge_ns=100_000,
            interval_ns=600_000,
            phase_tolerance_ns=10_000,
            interval_tolerance_ns=10_000,
            max_duration_ns=10_000_000,
        ),
    )


@pytest.fixture
def encoder_program():
    return EncoderProgram(
        ao_channels=(AnalogOutput("Bench/ao0", (0, 1, 1, 1, 1, 0)),),
        pulses=(
            DigitalPulse("Bench/port0/line0", "camera", 1, 2),
            DigitalPulse("Bench/port0/line1", "illumination", 1, 4),
        ),
        encoder_terminal="/Bench/PFI0",
        inhibit_line="Bench/port1/line0",
        inhibit_level=True,
        counters=(
            EdgeCounter("position", "Bench/ctr0", "/Bench/PFI1"),
            EdgeCounter("frame_launch", "Bench/ctr1", "/Bench/PFI2"),
        ),
        sample_rate_hz=10_000,
        expected_frames=5,
        minimum_trigger_interval_ns=1_000_000,
        rearm_margin_ns=100_000,
        camera_min_interval_ns=1_000_000,
    )


def test_cyclic_factory_is_inert_and_retains_mode_specific_accessors(
    ni_module, cyclic_program, cyclic_executor
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    driver = object()
    waveforms = {"Bench/ao0": {"waveform": {"channel_1": [1, 2, 3]}}}
    daq.analog_outputs = waveforms
    executor = daq.create_cyclic_sweep(cyclic_program, driver=driver)
    assert executor.program is cyclic_program and executor.driver is driver
    assert daq.active_sweep is executor and daq.active_cyclic_sweep is executor
    assert daq.active_encoder_sweep is None
    assert not tasks.created and daq.analog_outputs is waveforms
    assert daq.microscope_name == "ScopeA" and daq.trigger_mode == "self-trigger"
    assert executor.close()
    assert daq.active_sweep is None and daq.active_cyclic_sweep is None


def test_real_cyclic_executor_construction_and_new_session_close_are_inert(
    ni_module, cyclic_program
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)

    def forbidden():
        pytest.fail("An inert factory must not create hardware tasks")

    executor = daq.create_cyclic_sweep(
        cyclic_program, driver=types.SimpleNamespace(Task=forbidden)
    )
    assert daq.active_sweep is executor and not tasks.created
    assert executor.close()
    assert daq.active_sweep is None


def test_factories_reject_the_other_program_type_before_reserving(
    ni_module, cyclic_program, encoder_program, cyclic_executor
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    with pytest.raises(TypeError, match="CyclicProgram"):
        daq.create_cyclic_sweep(encoder_program)
    with pytest.raises(TypeError, match="EncoderProgram"):
        daq.create_encoder_sweep(cyclic_program)
    assert daq.active_sweep is None and not tasks.created


@pytest.mark.parametrize("first_mode", ["encoder", "cyclic"])
@pytest.mark.parametrize("second_mode", ["encoder", "cyclic"])
@pytest.mark.parametrize("separate_instance", [False, True])
def test_both_modes_share_exclusive_process_reservation(
    ni_module,
    cyclic_program,
    encoder_program,
    cyclic_executor,
    first_mode,
    second_mode,
    separate_instance,
):
    module, _, _ = ni_module
    first = _build_ni_daq(module)
    second = _build_ni_daq(module) if separate_instance else first
    programs = {"encoder": encoder_program, "cyclic": cyclic_program}
    executor = getattr(first, f"create_{first_mode}_sweep")(programs[first_mode])
    try:
        assert first.active_sweep is executor
        assert getattr(first, f"active_{first_mode}_sweep") is executor
        with pytest.raises(RuntimeError, match="active owner"):
            getattr(second, f"create_{second_mode}_sweep")(programs[second_mode])
    finally:
        assert executor.close()
    assert getattr(second, f"create_{second_mode}_sweep")(programs[second_mode]).close()


@pytest.mark.parametrize(
    "method,args",
    [
        ("prepare_acquisition", ("channel_1",)),
        ("run_acquisition", ()),
        ("wait_acquisition_done", ()),
        ("stop_acquisition", ()),
        ("set_external_trigger", ("/Bench/PFI0",)),
        ("create_camera_task", ("channel_1",)),
        ("create_master_trigger_task", ()),
        ("create_analog_output_tasks", ("channel_1",)),
        ("update_analog_task", ("Bench",)),
        ("enable_microscope", ("ScopeB",)),
        ("reset", ()),
        ("calculate_all_waveforms", ("ScopeB", {"channel_1": 1}, {"channel_1": 1})),
    ],
)
def test_cyclic_owner_blocks_legacy_mutations_without_tasks_or_settings_changes(
    ni_module, cyclic_program, cyclic_executor, method, args
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    executor = daq.create_cyclic_sweep(cyclic_program)
    original = daq.exposure_times, daq.sweep_times, daq.analog_outputs
    try:
        with pytest.raises(RuntimeError, match="cyclic sweep"):
            getattr(daq, method)(*args)
        assert not tasks.created and daq.microscope_name == "ScopeA"
        assert all(
            before is after
            for before, after in zip(
                original, (daq.exposure_times, daq.sweep_times, daq.analog_outputs)
            )
        )
    finally:
        assert executor.close()


def test_cyclic_owner_blocks_other_instance_reset_static_wait_and_restart_callback(
    ni_module, cyclic_program, cyclic_executor
):
    module, tasks, _ = ni_module
    owner, other = _build_ni_daq(module), _build_ni_daq(module)
    task = _FakeTask()
    callback = module.NIDAQ.restart_analog_task_callback_func(task)
    executor = owner.create_cyclic_sweep(cyclic_program)
    try:
        with pytest.raises(RuntimeError, match="cyclic sweep"):
            other.reset()
        with pytest.raises(RuntimeError, match="cyclic sweep"):
            module.NIDAQ.wait_for_external_trigger("Bench/PFI0")
        callback(None, None, None)
        assert not tasks.created and task.start_calls == task.stop_calls == 0
    finally:
        assert executor.close()


def test_constructor_failure_and_stale_cyclic_release_cannot_steal_encoder(
    ni_module, cyclic_program, encoder_program, cyclic_executor, monkeypatch
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)

    def failed(*args, **kwargs):
        raise RuntimeError("Injected construction failure")

    monkeypatch.setattr(cyclic_executor, "NICyclicExecutor", failed)
    with pytest.raises(RuntimeError, match="construction failure"):
        daq.create_cyclic_sweep(cyclic_program)
    assert daq.active_sweep is None and daq._encoder_owner is None
    monkeypatch.setattr(cyclic_executor, "NICyclicExecutor", InertCyclicExecutor)
    first = daq.create_cyclic_sweep(cyclic_program)
    release = first.release_owner
    assert first.close()
    second = daq.create_encoder_sweep(encoder_program)
    try:
        release()
        assert daq.active_sweep is second and daq.active_encoder_sweep is second
        assert daq.active_cyclic_sweep is None
        with pytest.raises(RuntimeError, match="active owner"):
            daq.create_cyclic_sweep(cyclic_program)
    finally:
        assert second.close()


def test_failed_cyclic_cleanup_retains_owner_after_caller_references_are_lost(
    ni_module, cyclic_program, encoder_program, cyclic_executor
):
    module, _, _ = ni_module
    owner, other = _build_ni_daq(module), _build_ni_daq(module)
    executor = owner.create_cyclic_sweep(cyclic_program)
    executor.can_close = False
    assert not executor.close()
    owner_reference, executor_reference = weakref.ref(owner), weakref.ref(executor)
    del owner, executor
    gc.collect()
    retained = owner_reference()
    assert retained is not None
    executor = retained.active_cyclic_sweep
    assert executor is executor_reference()
    with pytest.raises(RuntimeError, match="active owner"):
        other.create_encoder_sweep(encoder_program)
    executor.can_close = True
    assert executor.close()
    assert other.create_cyclic_sweep(cyclic_program).close()


def test_native_handle_loss_blocks_cyclic_factory_even_after_noop_close_and_owner_gc(
    ni_module, cyclic_program, cyclic_executor
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)

    class HandleLosingTask(_FakeTask):
        def __init__(self):
            super().__init__()
            self._handle = object()

        def close(self):
            self.close_calls += 1
            if self._handle is not None:
                self._handle = None
                raise RuntimeError("Native clear failure")

    task = HandleLosingTask()
    daq.camera_trigger_task = task
    with pytest.raises(RuntimeError, match="Native clear failure"):
        daq._close_legacy_task(task)
    daq._close_legacy_task(task)
    del daq
    gc.collect()
    with pytest.raises(RuntimeError, match="release is unconfirmed"):
        _build_ni_daq(module).create_cyclic_sweep(cyclic_program)


@pytest.mark.parametrize("device", ["Bench", "Monitor", "Inhibit"])
def test_cyclic_resource_devices_reject_independent_owners_across_microscopes(
    ni_module, cyclic_program, cyclic_executor, device
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    daq.configuration["configuration"]["microscopes"]["ScopeB"]["shutter"] = {
        "hardware": {"type": "NI", "channel": f"/{device.upper()}/port2/line7"}
    }
    with pytest.raises(RuntimeError, match="ScopeB.*handoff"):
        daq.create_cyclic_sweep(cyclic_program)
    assert not tasks.created and daq.active_sweep is None


@pytest.mark.parametrize("resource", ["ArmOnly/PFI3", "ClockOnly/PFI4", "TapOnly/ctr3"])
def test_factory_checks_every_declared_arm_timebase_and_monitor_resource(
    ni_module, cyclic_program, cyclic_executor, monkeypatch, resource
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    resources = cyclic_program.resources
    # Future routing records may name separate boards. Ownership must consume
    # the full resource contract rather than infer devices from AO channels.
    monkeypatch.setattr(
        type(cyclic_program),
        "resources",
        property(lambda self: resources + (resource,)),
    )
    device = resource.split("/")[0]
    daq.configuration["configuration"]["microscopes"]["ScopeB"]["shutter"] = {
        "hardware": {"type": "NI", "channel": f"{device}/port1/line0"}
    }
    with pytest.raises(RuntimeError, match="ScopeB.*handoff"):
        daq.create_cyclic_sweep(cyclic_program)
    assert not tasks.created and daq.active_sweep is None


def test_unrelated_devices_remain_allowed_without_reconfiguring_their_outputs(
    ni_module, cyclic_program, cyclic_executor
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    daq.configuration["configuration"]["microscopes"]["ScopeB"]["shutter"] = {
        "hardware": {"type": "NI", "channel": "Unrelated/port2/line7"}
    }
    assert daq.create_cyclic_sweep(cyclic_program).close()
