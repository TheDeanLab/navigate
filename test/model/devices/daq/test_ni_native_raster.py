"""Row-boundary acceptance tests; these do not qualify electrical timing."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from navigate.model.devices.daq.ni_encoder import NIEncoderError, NIEncoderExecutor
from navigate.model.devices.daq.ni_native_raster import (
    NativeEncoderProgram,
    NativeLineBoundaries,
    NINativeRasterExecutor,
)
from navigate.model.physical_sweep import scope_encoder_program
from test.model.slab_instrument_helpers import instrument
from test.model.devices.daq.test_daq_ni import _build_ni_daq
from test.model.devices.daq.test_daq_ni import ni_module as _ni_module_fixture

ni_module = _ni_module_fixture


def test_native_resources_and_serialization_preserve_receiver():
    program = instrument().program(20, native=True)
    assert NativeEncoderProgram.from_dict(program.to_dict()) == program
    assert "pxi1slot2/port0/line0" in program.resources
    assert all(f"pxi1slot3/ctr{i}" in program.resources for i in range(7))
    modified = program.to_dict()
    modified["native_line_receiver"]["sync_input"] = "wrong"
    with pytest.raises(ValueError, match="sync_input"):
        NativeEncoderProgram.from_dict(modified)


def test_boundaries_require_full_rows_and_dark_intervals():
    receiver = NativeLineBoundaries(2, 10)
    for high, counts, tick in (
        (True, (0, 0, 0), 1),
        (False, (10, 10, 10), 100),
        (True, (10, 10, 10), 200),
        (False, (20, 20, 20), 300),
    ):
        receiver.observe(high, counts, tick)
    receiver.finish((20, 20, 20))
    assert receiver.completed == [(10, 10, 10)] * 2
    assert [event["row"] for event in receiver.events] == [0, 0, 1, 1]
    with pytest.raises(NIEncoderError, match="incomplete"):
        receiver.finish((21, 20, 20))


@pytest.mark.parametrize("frames", [1789, 214287])
def test_long_native_rows_retain_exact_boundary_accounting(frames):
    receiver = NativeLineBoundaries(2, frames)
    for row in range(2):
        receiver.observe(True, (row * frames,) * 3, row * 100 + 1)
        receiver.observe(False, ((row + 1) * frames,) * 3, row * 100 + 99)
    receiver.finish((2 * frames,) * 3)
    assert receiver.completed == [(frames,) * 3] * 2
    with pytest.raises(NIEncoderError, match="incomplete"):
        receiver.finish((2 * frames, 2 * frames, 2 * frames - 1))


def test_native_batch_cannot_overflow_event_counters():
    with pytest.raises(ValueError, match="32-bit"):
        NativeLineBoundaries(2, 2**31)


@pytest.mark.parametrize(
    "events",
    [
        [(False, (0, 0, 0), 1)],
        [(True, (1, 0, 0), 1)],
        [(True, (0, 0, 0), 1), (True, (0, 0, 0), 2)],
        [(True, (0, 0, 0), 1), (False, (9, 10, 10), 2)],
        [(True, (0, 0, 0), 1), (False, (10, 11, 10), 2)],
        [(True, (0, 0, 0), 1), (False, (10, 10, 7), 2)],
        [(True, (0, 0, 0), 2), (False, (10, 10, 10), 1)],
        [(True, (0, 0, 0), 1), (False, (10, 10, 10), 2), (True, (11, 10, 10), 3)],
    ],
)
def test_ambiguous_line_identity_is_rejected(events):
    receiver = NativeLineBoundaries(2, 10)
    with pytest.raises(NIEncoderError):
        for event in events:
            receiver.observe(*event)


def test_missing_end_or_missing_row_cannot_complete():
    receiver = NativeLineBoundaries(2, 10)
    receiver.observe(True, (0, 0, 0), 1)
    with pytest.raises(NIEncoderError):
        receiver.finish((10, 10, 10))
    receiver.observe(False, (10, 10, 10), 2)
    with pytest.raises(NIEncoderError):
        receiver.finish((10, 10, 10))


def test_partial_sample_arrival_waits_and_extra_samples_fail(monkeypatch):
    program = instrument().program(20, native=True)
    executor = NINativeRasterExecutor(program)
    executor.configure_rows(2, 10)
    executor._armed = True
    data = [[0, 10, 10, 20]] * 3 + [[1, 100, 200, 300], [True, False, True, False]]
    for role, values in zip((*executor._LATCH, "row_edges"), data):
        task = MagicMock(in_stream=SimpleNamespace(avail_samp_per_chan=4))

        def read(*, number_of_samples_per_channel, timeout, t=task, v=values):
            t.in_stream.avail_samp_per_chan = 0
            return v[:number_of_samples_per_channel]

        task.read.side_effect = read
        executor._tasks[role] = task
    monkeypatch.setattr(NIEncoderExecutor, "poll", lambda self: self._snapshot())
    executor._tasks["row_time"].in_stream.avail_samp_per_chan = 0
    executor.poll()
    assert not executor.boundaries.events
    executor._tasks["row_time"].in_stream.avail_samp_per_chan = 4
    executor.poll()
    assert len(executor.boundaries.completed) == 1
    assert not executor._errors
    executor._counts.update(position=20, frame_launch=20, camera_exposure=20)
    executor._tasks["row_time"].in_stream.avail_samp_per_chan = 1
    monkeypatch.setattr(NIEncoderExecutor, "finish", lambda self: self._snapshot())
    executor.finish()
    assert any("Unmatched" in str(error) for error in executor._errors)


def test_finish_after_release_is_idempotent():
    executor = NINativeRasterExecutor(instrument().program(20, native=True))
    executor.configure_rows(2, 10)
    executor._released = True
    executor._state = "finished"
    assert executor.finish().state == "finished"
    assert not executor.finish().errors


def test_native_factory_reserves_all_devices_without_touching_hardware(ni_module):
    module, tasks, _ = ni_module
    daq = _build_ni_daq(module)
    program = instrument().program(20, native=True)
    executor = daq.create_native_encoder_sweep(program)
    assert daq.active_sweep is executor and daq.active_encoder_sweep is executor
    assert not tasks.created
    with pytest.raises(RuntimeError, match="active owner"):
        daq.create_encoder_sweep(scope_encoder_program(20))
    assert executor.close()
    assert daq.active_sweep is None


def test_falling_sync_can_precede_last_feedback_but_next_start_must_be_exact():
    receiver = NativeLineBoundaries(2, 10)
    receiver.observe(True, (0, 0, 0), 1)
    receiver.observe(False, (9, 8, 8), 100)
    assert not receiver.completed
    receiver.observe(True, (10, 10, 10), 200)
    assert receiver.completed == [(10, 10, 10)]
    receiver.observe(False, (19, 18, 18), 300)
    with pytest.raises(NIEncoderError, match="incomplete"):
        receiver.finish((19, 19, 19))
    receiver.finish((20, 20, 20))
    receiver.finish((20, 20, 20))
    assert receiver.completed == [(10, 10, 10)] * 2


@pytest.mark.parametrize("counts", [(9, 9, 9), (10, 10, 9), (11, 10, 10)])
def test_pending_feedback_never_masks_wrong_row_start_counts(counts):
    receiver = NativeLineBoundaries(2, 10)
    receiver.observe(True, (0, 0, 0), 1)
    receiver.observe(False, (9, 8, 8), 100)
    with pytest.raises(NIEncoderError, match="row-start count"):
        receiver.observe(True, counts, 200)
    assert not receiver.completed
    assert receiver.samples[-1]["counts"] == counts
    assert len(receiver.events) == 2


def test_native_monitor_roles_do_not_depend_on_configuration_order(monkeypatch):
    from dataclasses import replace

    program = instrument().program(20, native=True)
    program = replace(program, counters=tuple(reversed(program.counters)))
    driver = SimpleNamespace(constants=MagicMock(), Task=MagicMock())
    driver.Task.side_effect = lambda: MagicMock(read=MagicMock(return_value=False))
    executor = NINativeRasterExecutor(program, driver=driver)
    executor.configure_rows(2, 10)
    monkeypatch.setattr(
        NIEncoderExecutor, "_configure_counter_tasks", lambda self: None
    )
    executor._configure_counter_tasks()
    for role, terminal in zip(
        executor._LATCH,
        (
            "/PXI1Slot3/PFI39",
            "/PXI1Slot3/PFI35",
            "/PXI1Slot3/PFI31",
            "/PXI1Slot3/100kHzTimebase",
        ),
    ):
        channel = executor._tasks[role].ci_channels.add_ci_count_edges_chan.return_value
        assert channel.ci_count_edges_term == terminal
