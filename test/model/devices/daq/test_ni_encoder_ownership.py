"""Encoder task ownership never reconfigures another microscope's NI tasks."""

import gc
import threading
import weakref
from types import SimpleNamespace

import pytest

from navigate.model.devices.daq.encoder_program import (
    AnalogOutput,
    DigitalPulse,
    EdgeCounter,
    EncoderProgram,
)
from test.model.devices.daq.test_daq_ni import (
    _build_ni_daq,
    _FakeTask,
)
from test.model.devices.daq.test_daq_ni import (
    ni_module as _ni_module_fixture,
)

# Reuse the legacy module's fully emulated NI driver fixture.
ni_module = _ni_module_fixture


@pytest.fixture
def program():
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


def test_factory_is_inert_and_release_preserves_legacy_configuration(
    ni_module, program
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    driver = SimpleNamespace(Task=lambda: pytest.fail("Factory touched hardware"))
    daq.analog_outputs = {"Bench/ao0": {"waveform": {"channel_1": [1, 2, 3]}}}
    original_waveforms = daq.analog_outputs
    executor = daq.create_encoder_sweep(program, driver=driver)
    assert daq.active_encoder_sweep is executor
    assert executor.program is program and executor.driver is driver
    assert executor.state == "new"
    assert not tasks.created
    assert daq.camera_trigger_task is None and daq.master_trigger_task is None
    assert daq.analog_output_tasks == {} and daq.analog_outputs is original_waveforms
    assert executor.close()
    assert daq._encoder_owner is None
    assert daq.active_encoder_sweep is None
    assert daq.microscope_name == "ScopeA" and daq.trigger_mode == "self-trigger"
    assert daq.create_encoder_sweep(program).close()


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
def test_owned_sweep_blocks_legacy_mutation_before_tasks_or_settings_change(
    ni_module, program, method, args
):
    module, tasks, system = ni_module
    daq = _build_ni_daq(module)
    executor = daq.create_encoder_sweep(program)
    original_exposure = daq.exposure_times
    original_sweep = daq.sweep_times
    try:
        with pytest.raises(RuntimeError, match="encoder sweep"):
            getattr(daq, method)(*args)
        assert not tasks.created
        assert daq.microscope_name == "ScopeA"
        assert daq.trigger_mode == "self-trigger"
        assert (
            daq.exposure_times is original_exposure
            and daq.sweep_times is original_sweep
        )
        assert system.devices == []
    finally:
        assert executor.close()


def test_two_microscope_references_cannot_take_over_shared_daq(ni_module, program):
    module, _, _ = ni_module
    scope_a = _build_ni_daq(module)
    scope_b = scope_a
    first = scope_a.create_encoder_sweep(program)
    try:
        with pytest.raises(RuntimeError, match="active owner"):
            scope_b.create_encoder_sweep(program)
        with pytest.raises(RuntimeError, match="encoder sweep"):
            scope_b.enable_microscope("ScopeB")
    finally:
        assert first.close()


def test_separate_daq_instances_share_process_reservation(ni_module, program):
    module, tasks, system = ni_module
    first_daq, second_daq = _build_ni_daq(module), _build_ni_daq(module)
    first = first_daq.create_encoder_sweep(program)
    try:
        with pytest.raises(RuntimeError, match="active owner"):
            second_daq.create_encoder_sweep(program)
        with pytest.raises(RuntimeError, match="encoder sweep"):
            second_daq.reset()
        with pytest.raises(RuntimeError, match="encoder sweep"):
            second_daq.create_master_trigger_task()
        assert not tasks.created and system.devices == []
    finally:
        assert first.close()
    assert second_daq.create_encoder_sweep(program).close()


def test_separate_instance_unclosed_tasks_and_independent_devices_are_checked(
    ni_module, program
):
    module, _, _ = ni_module
    first_daq, second_daq = _build_ni_daq(module), _build_ni_daq(module)
    legacy = _FakeTask()
    second_daq.camera_trigger_task = legacy
    with pytest.raises(RuntimeError, match="release has not been confirmed"):
        first_daq.create_encoder_sweep(program)
    second_daq._close_legacy_task(legacy)
    second_daq.configuration["configuration"]["microscopes"]["ScopeB"]["shutter"] = {
        "hardware": {"type": "NI", "channel": "Bench/port2/line3"}
    }
    with pytest.raises(RuntimeError, match="ScopeB.*handoff"):
        first_daq.create_encoder_sweep(program)


def test_failed_cleanup_retains_process_reservation_until_executor_releases(
    ni_module, program, monkeypatch
):
    import navigate.model.devices.daq.ni_encoder as encoder_module

    module, _, _ = ni_module
    owner, other = _build_ni_daq(module), _build_ni_daq(module)

    class RetriableExecutor:
        def __init__(self, program, *, driver, release_owner):
            self.release_owner = release_owner
            self.can_close = False

        def close(self):
            if self.can_close:
                self.release_owner()
            return self.can_close

    monkeypatch.setattr(encoder_module, "NIEncoderExecutor", RetriableExecutor)
    executor = owner.create_encoder_sweep(program)
    assert not executor.close()
    reference = weakref.ref(executor)
    del executor
    gc.collect()
    executor = owner.active_encoder_sweep
    assert executor is reference()
    with pytest.raises(RuntimeError, match="encoder sweep"):
        other.reset()
    with pytest.raises(RuntimeError, match="active owner"):
        other.create_encoder_sweep(program)
    executor.can_close = True
    assert executor.close()
    replacement = other.create_encoder_sweep(program)
    replacement.can_close = True
    assert replacement.close()


def test_lost_caller_references_do_not_destroy_owned_session(ni_module, program):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    executor = daq.create_encoder_sweep(program)
    daq_reference, executor_reference = weakref.ref(daq), weakref.ref(executor)
    del executor, daq
    gc.collect()
    retained = daq_reference()
    assert retained is not None
    assert retained.active_encoder_sweep is executor_reference()
    assert retained.active_encoder_sweep.close()
    assert retained.active_encoder_sweep is None


def test_unclosed_or_merely_done_legacy_task_is_not_released(ni_module, program):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    task = _FakeTask()
    task.is_done = True
    daq.camera_trigger_task = task
    with pytest.raises(RuntimeError, match="release has not been confirmed"):
        daq.create_encoder_sweep(program)
    assert task.stop_calls == task.close_calls == 0
    assert not tasks.created


@pytest.mark.parametrize("handle", [None, 0])
def test_missing_native_handle_is_not_evidence_of_successful_close(
    ni_module, program, handle
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    task = _FakeTask()
    task._handle = handle
    daq.master_trigger_task = task
    with pytest.raises(RuntimeError, match="release has not been confirmed"):
        daq.create_encoder_sweep(program)


def test_known_successful_legacy_close_accepts_non_none_task_references(
    ni_module, program
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    daq.trigger_reset_count = None
    camera, master, analog = _FakeTask(), _FakeTask(), _FakeTask()
    daq.camera_trigger_task = camera
    daq.master_trigger_task = master
    daq.analog_output_tasks = {"Bench": analog}
    daq.stop_acquisition()
    assert daq.camera_trigger_task is camera and daq.master_trigger_task is master
    assert camera.close_calls == master.close_calls == analog.close_calls == 1
    assert daq.create_encoder_sweep(program).close()


def test_failed_legacy_close_retains_unknown_tasks_despite_cleared_dict(
    ni_module, program
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    daq.trigger_reset_count = None
    camera, master, failing, skipped = (_FakeTask() for _ in range(4))
    failing.close_exception = module.nidaqmx.errors.DaqError("close failed")
    daq.camera_trigger_task = camera
    daq.master_trigger_task = master
    daq.analog_output_tasks = {"Dev1": failing, "Dev2": skipped}
    daq.stop_acquisition()
    assert daq.analog_output_tasks == {}
    assert skipped.close_calls == 0
    with pytest.raises(RuntimeError, match="release has not been confirmed"):
        daq.create_encoder_sweep(program)
    failing.close_exception = None
    daq._close_legacy_task(failing)
    daq._close_legacy_task(skipped)
    with pytest.raises(RuntimeError, match="release has not been confirmed"):
        daq.create_encoder_sweep(program)


def test_discarded_unconfirmed_task_cannot_be_inferred_closed_from_gc(
    ni_module, program
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    daq.analog_output_tasks = {"Dev1": _FakeTask()}
    daq.enable_microscope("ScopeB")
    gc.collect()
    with pytest.raises(RuntimeError, match="release has not been confirmed"):
        daq.create_encoder_sweep(program)


def test_failed_native_clear_loses_handle_but_noop_retry_never_proves_release(
    ni_module, program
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
                raise RuntimeError("Native clear failed after invalidating handle")

    task = HandleLosingTask()
    daq.camera_trigger_task = task
    with pytest.raises(RuntimeError, match="Native clear failed"):
        daq._close_legacy_task(task)
    assert task._handle is None
    daq._close_legacy_task(task)
    assert task.close_calls == 2
    with pytest.raises(RuntimeError, match="release has not been confirmed"):
        daq.create_encoder_sweep(program)
    reference = weakref.ref(daq)
    del daq
    gc.collect()
    assert reference() is None
    replacement = _build_ni_daq(module)
    with pytest.raises(RuntimeError, match="release is unconfirmed"):
        replacement.create_encoder_sweep(program)


@pytest.mark.parametrize("failure", ["stop_exception", "close_exception"])
def test_destructor_failure_blocks_factory_after_original_daq_is_gone(
    ni_module, program, failure, monkeypatch
):
    module, _, _ = ni_module
    # Log capture otherwise retains the failing destructor's traceback/owner.
    monkeypatch.setattr(module.logger, "exception", lambda *args: None)
    daq = _build_ni_daq(module)
    task = _FakeTask()
    setattr(task, failure, RuntimeError("Uncertain destructor release"))
    daq.camera_trigger_task = task
    daq.__del__()
    # A later apparently successful native operation cannot clear the latch.
    setattr(task, failure, None)
    daq._close_legacy_task(task)
    reference = weakref.ref(daq)
    del daq
    gc.collect()
    assert reference() is None
    replacement = _build_ni_daq(module)
    with pytest.raises(RuntimeError, match="release is unconfirmed"):
        replacement.create_encoder_sweep(program)


def test_destructor_skips_known_closed_tasks_without_poisoning_ownership(
    ni_module, program
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    task = _FakeTask()
    daq.camera_trigger_task = task
    daq._close_legacy_task(task)
    task.stop_exception = RuntimeError("A closed task cannot be stopped")
    daq.__del__()
    assert task.stop_calls == 0 and task.close_calls == 1
    assert daq.create_encoder_sweep(program).close()


@pytest.mark.parametrize(
    "category,definition",
    [
        ("laser", [{"power": {"hardware": {"type": "NI", "channel": "/BENCH/ao7"}}}]),
        (
            "laser",
            [
                {
                    "onoff": {
                        "hardware": {
                            "type": "ni.NILaser",
                            "channel": "Bench/port0/line7",
                        }
                    }
                }
            ],
        ),
        ("shutter", {"hardware": {"type": "NI", "channel": "Bench/port0"}}),
        ("stage", {"hardware": {"type": "ni.NIStage", "axes_mapping": ["Bench/ao1"]}}),
        ("stage", {"hardware": [{"type": "NI", "axes_mapping": {"z": "Bench/ao1"}}]}),
        ("galvo", [{"hardware": {"type": "NI", "channel": "Bench/ao0:3"}}]),
        ("remote_focus", {"hardware": {"type": "NI", "channel": "Bench/ao2"}}),
        ("shutter", {"hardware": {"type": "NI", "channel": "Bench/port1/line7"}}),
        ("shutter", {"hardware": {"type": "NI", "channel": "Bench/PFI0"}}),
        ("shutter", {"hardware": {"type": "NI", "channel": "Bench/ctr0:3"}}),
        # Different names can alias terminals or share device timing engines.
        ("shutter", {"hardware": {"type": "NI", "channel": "Bench/port2/line0"}}),
        ("shutter", {"hardware": {"type": "NI", "channel": "Bench/PFI15"}}),
    ],
)
def test_independent_configured_owners_across_microscopes_block_conflicts(
    ni_module, program, category, definition
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    daq.configuration["configuration"]["microscopes"]["ScopeB"][category] = definition
    with pytest.raises(RuntimeError, match="ScopeB.*handoff"):
        daq.create_encoder_sweep(program)
    assert not tasks.created and daq._encoder_owner is None


def test_persistent_laser_switch_is_checked_by_port_without_closing_it(
    ni_module, program
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    daq.enable_microscope("ScopeA")
    switching = daq.laser_switching_task
    assert daq.create_encoder_sweep(program).close()
    assert switching.close_calls == 0
    daq.configuration["configuration"]["microscopes"]["ScopeB"]["daq"][
        "laser_port_switcher"
    ] = "/Bench/port1/line1"
    with pytest.raises(RuntimeError, match="laser_port_switcher"):
        daq.create_encoder_sweep(program)
    assert switching.close_calls == 0


def test_unrelated_resources_and_non_ni_devices_do_not_block_factory(
    ni_module, program
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    daq.configuration["configuration"]["microscopes"]["ScopeB"]["laser"] = [
        {"power": {"hardware": {"type": "NI", "channel": "Other/ao0"}}},
        {"onoff": {"hardware": {"type": "NI", "channel": "Other/port2/line0"}}},
        {"power": {"hardware": {"type": "Synthetic", "channel": "Bench/ao0"}}},
    ]
    assert daq.create_encoder_sweep(program).close()


def test_factory_failure_releases_reservation_and_stale_release_cannot_steal_new_owner(
    ni_module, program, monkeypatch
):
    import navigate.model.devices.daq.ni_encoder as encoder_module

    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    original = encoder_module.NIEncoderExecutor

    def failed(*args, **kwargs):
        raise ValueError("construction failed")

    monkeypatch.setattr(encoder_module, "NIEncoderExecutor", failed)
    with pytest.raises(ValueError, match="construction failed"):
        daq.create_encoder_sweep(program)
    assert daq._encoder_owner is None
    monkeypatch.setattr(encoder_module, "NIEncoderExecutor", original)
    first = daq.create_encoder_sweep(program)
    release = first._release_owner
    assert first.close()
    second = daq.create_encoder_sweep(program)
    release()
    try:
        with pytest.raises(RuntimeError, match="active owner"):
            daq.create_encoder_sweep(program)
    finally:
        assert second.close()


def test_in_progress_legacy_operation_rejects_factory_without_waiting(
    ni_module, program
):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    entered, finish = threading.Event(), threading.Event()

    class BlockingTask(_FakeTask):
        def stop(self):
            entered.set()
            assert finish.wait(3)
            super().stop()

    daq.camera_trigger_task = BlockingTask()
    daq.master_trigger_task = _FakeTask()
    thread = threading.Thread(target=daq.stop_acquisition)
    thread.start()
    try:
        assert entered.wait(3)
        with pytest.raises(RuntimeError, match="active owner"):
            daq.create_encoder_sweep(program)
    finally:
        finish.set()
        thread.join(3)
    assert not thread.is_alive()
    assert daq.create_encoder_sweep(program).close()


def test_other_instance_in_progress_operation_blocks_factory(ni_module, program):
    module, _, _ = ni_module
    daq, other = _build_ni_daq(module), _build_ni_daq(module)
    entered, finish = threading.Event(), threading.Event()

    class BlockingTask(_FakeTask):
        def stop(self):
            entered.set()
            assert finish.wait(3)
            super().stop()

    other.camera_trigger_task = BlockingTask()
    other.master_trigger_task = _FakeTask()
    thread = threading.Thread(target=other.stop_acquisition)
    thread.start()
    try:
        assert entered.wait(3)
        with pytest.raises(RuntimeError, match="operation is active"):
            daq.create_encoder_sweep(program)
    finally:
        finish.set()
        thread.join(3)
    assert not thread.is_alive()
    assert daq.create_encoder_sweep(program).close()


def test_static_legacy_wait_and_callback_cannot_touch_owned_resources(
    ni_module, program
):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    task = _FakeTask()
    callback = module.NIDAQ.restart_analog_task_callback_func(task)
    executor = daq.create_encoder_sweep(program)
    try:
        with pytest.raises(RuntimeError, match="encoder sweep"):
            module.NIDAQ.wait_for_external_trigger("/Bench/PFI0")
        callback(None, None, None)
        assert not tasks.created and task.start_calls == task.stop_calls == 0
    finally:
        assert executor.close()


def test_active_static_trigger_wait_rejects_factory(ni_module, program):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    entered, finish = threading.Event(), threading.Event()

    class WaitingTask(_FakeTask):
        def read(self):
            entered.set()
            return finish.is_set()

    tasks.queue(WaitingTask())
    thread = threading.Thread(
        target=module.NIDAQ.wait_for_external_trigger, args=("Bench/PFI0",)
    )
    thread.start()
    try:
        assert entered.wait(3)
        with pytest.raises(RuntimeError, match="operation is active"):
            daq.create_encoder_sweep(program)
    finally:
        finish.set()
        thread.join(3)
    assert not thread.is_alive()
    assert daq.create_encoder_sweep(program).close()


def test_unconfirmed_static_task_close_blocks_future_factory(ni_module, program):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    task = _FakeTask()
    task.close_exception = RuntimeError("close uncertain")
    tasks.queue(task)
    with pytest.raises(RuntimeError, match="close uncertain"):
        module.NIDAQ.wait_for_external_trigger("Bench/PFI0")
    with pytest.raises(RuntimeError, match="unconfirmed"):
        daq.create_encoder_sweep(program)


def test_closed_task_gc_never_waits_for_ownership_lock(ni_module):
    module, _, _ = ni_module
    daq = _build_ni_daq(module)
    other = _build_ni_daq(module)
    assert daq._encoder_ownership_lock is other._encoder_ownership_lock
    task = _FakeTask()
    daq._close_legacy_task(task)
    identity = id(task)
    held = [task]
    del task
    done = threading.Event()

    def collect():
        held.clear()
        gc.collect()
        done.set()

    with daq._encoder_ownership_lock:
        thread = threading.Thread(target=collect, daemon=True)
        thread.start()
        assert done.wait(5), "GC tried to acquire the ownership lock"
    thread.join(5)
    with daq._encoder_ownership_lock:
        daq._track_legacy_tasks()
    assert identity not in daq._legacy_closed_refs


def test_digital_live_releases_output_before_slab_and_restarts(ni_module, program):
    from test.model.devices.daq.test_daq_ni import _digital_daq

    module, tasks, _ = ni_module
    daq = _digital_daq(module)
    daq.prepare_acquisition("channel_1")
    daq.run_acquisition(wait_until_done=False)
    with pytest.raises(RuntimeError):
        daq.create_encoder_sweep(program)
    daq.stop_acquisition()
    assert not tasks.created[-1].write_calls[-1]["data"]
    executor = daq.create_encoder_sweep(program)
    with pytest.raises(RuntimeError, match="owns"):
        daq.prepare_acquisition("channel_1")
    assert executor.close()
    daq.prepare_acquisition("channel_1")
    daq.run_acquisition()
    daq.stop_acquisition()
