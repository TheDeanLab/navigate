# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Commissioning limits, timestamp validation, and dual-camera cleanup."""

from __future__ import annotations

from importlib.resources import files
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import yaml

from navigate.config.slab_instrument import SlabInstrument, QUEST_SCOPE_ILLUMINATION
from navigate.model.devices.camera.slab_hamamatsu import HamamatsuSlabAdapter
from navigate.model.devices.daq.ni_pair import (
    NIPairExecutor,
    PairProgram,
    PairTiming,
    verify_pair_timing,
)
from navigate.model.physical_pair import (
    PhysicalPairBackend,
    PairSession,
    _secondary_dcam,
)
from navigate.model.slab_acquisition import SlabAcquisitionService


@pytest.fixture
def instrument():
    path = files("navigate.config").joinpath("slab_instrument_quest_pair.yml")
    return SlabInstrument.from_dict(yaml.safe_load(path.read_text(encoding="utf-8")))


@pytest.fixture
def ticks():
    enc = [5000, 7667, 10333]
    return dict(
        sync=[10000, 20335],
        enc=enc,
        **{
            k: [n + delay for n in enc]
            for k, delay in dict(At=1, Ax=4, Ae=934, Bx=1046, Be=1976).items()
        },
    )


def test_exposure_timing_per_pair_and_across_boundary(ticks):
    r = verify_pair_timing(ticks, 3)
    assert r["sync_to_encoder_ms"] == 50
    assert r["gap_ab_ms"] == [1.12] * 3
    assert r["gap_ba_ms"] == [6.95, 6.94]
    assert r["phase_ms"] == [10.42] * 3


@pytest.mark.parametrize(
    "field,delta,reason",
    [
        ("enc", 0, "Incomplete"),
        ("sync", 19, "bracket"),
        ("sync", -4, "bracket"),
        ("At", 5, "out of phase"),
        ("Ax", 5, "out of phase"),
        ("Ae", -15, "any-row"),
        ("Bx", 5, "phase"),
        ("Be", 10, "any-row"),
    ],
)
def test_reject_bad_edge(ticks, field, delta, reason):
    if delta:
        ticks[field][-1] += delta
    else:
        ticks[field].pop()
    with pytest.raises(RuntimeError, match=reason):
        verify_pair_timing(ticks, 3)


def test_reject_early_sync_and_short_wrap(ticks):
    early = {k: [n + 210000 for n in v] for k, v in ticks.items()}
    early["sync"][0] -= 210000
    with pytest.raises(RuntimeError, match="bracket"):
        verify_pair_timing(early, 3)
    for k in ticks:
        ticks[k][-1] -= 594
    assert verify_pair_timing(ticks, 3)["gap_ba_ms"][-1] == 1.0
    for k in ticks:
        ticks[k][-1] -= 1
    with pytest.raises(
        RuntimeError,
        match=r"gap below 1 ms from B frame 2 to A frame 3 \(0\.99 ms, encoder interval 20\.71 ms\)",
    ):
        verify_pair_timing(ticks, 3)


@pytest.mark.parametrize("arrived", [False, True])
def test_pair_detects_premature_sync_before_imaging(
    monkeypatch: pytest.MonkeyPatch, arrived: bool
) -> None:
    """Do not wait through a two-second run-in with SYNC already high."""
    session = object.__new__(PairSession)
    session._waiting_for_encoder_since = None
    session.ni = Mock()
    session.evidence = {}
    now = iter((0.0, 0.099, 0.101))
    monkeypatch.setattr(
        "navigate.model.physical_pair.time.monotonic", lambda: next(now)
    )
    session._check_encoder_start({"sync": 0, "enc": 0})
    waiting = {"sync": 1, "enc": 0}
    assert session._check_encoder_start(waiting) == waiting
    assert session._check_encoder_start(waiting) == waiting
    session.ni.counts.assert_not_called()
    session.ni.counts.return_value = {"sync": 1, "enc": int(arrived)}
    if arrived:
        assert session._check_encoder_start(waiting)["enc"] == 1
        assert not session.evidence
    else:
        with pytest.raises(RuntimeError, match="without a first encoder pulse"):
            session._check_encoder_start(waiting)
        assert session.evidence["counts"] == session.counts == waiting
        assert session.evidence["sync_without_encoder_ms"] == pytest.approx(101)
    session.ni.counts.assert_called_once()


def test_shortest_recorded_encoder_interval_preserves_both_gaps(ticks) -> None:
    # The rejected 80-pair reverse run contained a 20.84 ms interval.
    for key in ticks:
        ticks[key][-1] -= 582
    report = verify_pair_timing(ticks, 3)
    assert report["encoder_intervals_ms"][-1] == 20.84
    assert report["gap_ab_ms"][-1] == report["gap_ba_ms"][-1] == 1.12
    for key in ("Bx", "Be"):
        ticks[key][1] += 13
    with pytest.raises(RuntimeError, match="phase"):
        verify_pair_timing(ticks, 3)


def test_only_exact_profile_and_supported_hardware(instrument):
    profile = instrument.to_dict()
    inventory = [
        dict(d, is_simulated=False) for d in profile["daq"]["devices"].values()
    ]
    assert instrument.resolved(inventory) == instrument
    with pytest.raises(ValueError, match="identity"):
        instrument.resolved(inventory[:-1])
    with pytest.raises(ValueError, match="identity"):
        instrument.resolved(inventory * 2)
    profile["paths"]["path_b"]["camera"]["serial_number"] = "PHX1"
    with pytest.raises(ValueError, match="Quest pair"):
        SlabInstrument.from_dict(profile).require_quest_pair()
    with pytest.raises(ValueError, match="Unqualified"):
        PairProgram(instrument, 3, (10000, 10560000))
    with pytest.raises(ValueError, match="Unqualified"):
        PairProgram(instrument, 601, (10000, 10430000))


def test_pair_request_checks_wiring_before_backend_or_motion(instrument):
    factory = Mock()
    service = SlabAcquisitionService(
        physical_backend_factory=factory,
        instrument_configuration=lambda: {
            "profile": None,
            "pair_profile": instrument.to_dict(),
        },
    )
    req = dict(backend="physical", path_mode="interleaved", scope_only=True)
    with pytest.raises(ValueError, match="SYNC"):
        service.preview(req)
    with pytest.raises(ValueError, match="Caller-supplied"):
        service.preview(
            dict(req, native_sync_confirmed=True, instrument=instrument.to_dict())
        )
    assert service._installed(req)["profile"] == instrument.to_dict()
    assert service._installed({})["profile"] is None
    factory.assert_not_called()


def executor(instrument):
    return NIPairExecutor(
        PairProgram(instrument, 3, (10000, 10430000)),
        driver=Mock(),
        release_owner=Mock(),
    )


def test_retrace_requires_complete_monitors_and_final_falling_edges(instrument) -> None:
    ni = executor(instrument)
    counts = dict(enc=3, filtered=3, At=3, Ax=3, Bt=3, Bx=3, sync=2)
    for key in ("Ae", "Be"):
        ni.clocks[key] = Mock()
        ni.clocks[key].in_stream.total_samp_per_chan_acquired = 3
    assert ni.exposures_finished(counts)
    for key, value in counts.items():
        assert not ni.exposures_finished({**counts, key: value - 1})
    for key in ("Ae", "Be"):
        ni.clocks[key].in_stream.total_samp_per_chan_acquired = 2
        assert not ni.exposures_finished(counts)
        ni.clocks[key].in_stream.total_samp_per_chan_acquired = 3


def test_preserve_timestamps_on_short_scan(instrument, ticks):
    ni = executor(instrument)
    ni.tasks["row"] = Mock()
    ni.tasks["row"].read.return_value = [True, False]
    ni.counts = Mock(return_value={"enc": 2, "sync": 2})
    for key, v in ticks.items():
        task = ni.clocks[key] = Mock()
        task.in_stream.avail_samp_per_chan = 2
        task.read.return_value = v[:2]
    evidence = {}
    with pytest.raises(RuntimeError, match="count mismatch"):
        ni.finish(evidence)
    assert evidence["ticks_10us"]["enc"] == ticks["enc"][:2]
    assert evidence["sync_levels"] == [True, False]
    assert evidence["sync_to_encoder_ms"] == 50


def test_unconfirmed_clear_never_releases_boards(instrument):
    ni = executor(instrument)
    failed = ni.tasks["out_b"] = Mock()
    failed.close.side_effect = [RuntimeError("clear failed"), None]
    other = ni.tasks["enc"] = Mock()
    for _ in range(2):
        with pytest.raises(RuntimeError, match="cleanup failed"):
            ni.close()
    failed.close.assert_called_once()
    other.close.assert_called_once()
    ni.release_owner.assert_not_called()


@pytest.mark.parametrize("axis", ["Y", "Z"])
def test_pair_rejects_fixed_axis_movement(axis):
    backend = object.__new__(PhysicalPairBackend)
    backend.motion_adapter = Mock()
    backend.motion_adapter.tiger.get_axis_position_um.side_effect = lambda k: (
        0.4 if k == axis else 0
    )
    with pytest.raises(ValueError, match="fixed " + axis):
        backend.check_stationary_axes(SimpleNamespace(slow_um=0, height_um=0))


def test_cancel_before_launch_and_recovery_requires_both_camera_stops():
    session = object.__new__(PairSession)
    session.backend = Mock()
    session.specs = [Mock()]
    session.is_ready = Mock(return_value=True)
    session.motion = Mock()
    session.set_cancel_check(Mock(side_effect=RuntimeError("cancel")))
    with pytest.raises(RuntimeError, match="cancel"):
        session.start_scan()
    session.motion.start.assert_not_called()
    session.inhibited = session.stopped = True
    session.members = {
        "a": SimpleNamespace(_camera_stopped=True),
        "b": SimpleNamespace(_camera_stopped=False),
    }
    with pytest.raises(RuntimeError, match="stop"):
        session.restore_stage()
    session.motion.restore.assert_not_called()


def test_preflight_rejects_camera_swap_and_duplicate_handle(instrument):
    backend = object.__new__(PhysicalPairBackend)
    backend.paths = instrument.paths_for("interleaved")
    b = SimpleNamespace(camera_controller=SimpleNamespace(_serial_number="PHX2"))
    backend.camera = b
    backend.other_cameras = []
    with pytest.raises(ValueError, match="Active camera"):
        with backend.cameras():
            pytest.fail("wrong primary camera")
    backend.camera = SimpleNamespace(
        camera_controller=SimpleNamespace(_serial_number="PHX3")
    )
    backend.other_cameras = [b, b]
    with pytest.raises(ValueError, match="unique DCAM"):
        with backend.cameras():
            pytest.fail("ambiguous camera B")


def test_pair_ingests_final_counts_independently_and_routes_pixels():
    from navigate.model.frame_pipeline import FrameStream, FrameBatch

    session = object.__new__(PairSession)
    a, b = [
        FrameStream("run", str(i), 0, cam) for i, cam in enumerate(("PHX3", "PHX2"))
    ]
    session.specs = [SimpleNamespace(stream=stream) for stream in (a, b)]
    session.arms = "AB"
    session.members = {s: Mock() for s in (a, b)}
    session.started = session.natural = True
    session.stopped = session.inhibited = False
    session.expected = 16
    session.counts = dict(enc=16, At=16, Ax=16, Bt=16, Bx=15)
    for k, expected in ((a, 16), (b, 15)):
        member = session.members[k]
        member._camera_count = expected
        member.poll.return_value = FrameBatch(camera_count=expected)
        observed = session.collect_status(k, 1)
        assert observed.exposure_events == observed.batch.camera_count == expected
        assert observed.camera_done is (expected == 16)
    receipt = SimpleNamespace(stream=b)
    target = object()
    session.copy_frame(receipt, target)
    session.members[b]._camera.copy_frame.assert_called_once_with(receipt, target)
    session.members[a]._camera.copy_frame.assert_not_called()


@pytest.mark.parametrize(
    "active,unexpected", [("A", "Bt"), ("A", "Bx"), ("B", "At"), ("B", "Ax")]
)
def test_single_path_rejects_inactive_edges(active: str, unexpected: str) -> None:
    session = object.__new__(PairSession)
    session.members = {"stream": Mock()}
    session.started = True
    session.inhibited = session.natural = False
    session.arms = active
    session.ni = Mock()
    session.ni.counts.return_value = {"sync": 1, "enc": 1, unexpected: 1}
    session._check_encoder_start = lambda counts: counts
    with pytest.raises(RuntimeError, match="inactive camera"):
        session.collect_status("stream", 1)
    session.ni.exposures_finished.assert_not_called()


def test_installed_and_runtime_device_names_are_local(instrument) -> None:
    data = instrument.to_dict()
    inventory = []
    for alias, board in data["daq"]["devices"].items():
        board["name"] = "installed_" + alias
        inventory.append(dict(board, is_simulated=False, name="actual_" + alias))
    renamed = SlabInstrument.from_dict(data).resolved(inventory)
    program = PairProgram(renamed, 600, (10000, 10430000))
    assert set(program.resources) == {
        f"actual_{key}/ctr0" for key in data["daq"]["devices"]
    }
    data["daq"]["devices"]["sync"]["serial_number"] += 1
    with pytest.raises(ValueError, match="Quest pair"):
        SlabInstrument.from_dict(data).require_quest_pair()


@pytest.mark.parametrize("target", ["A", "B"])
def test_pair_refuses_usb_restart_before_arming(instrument, target) -> None:
    backend = object.__new__(PhysicalPairBackend)
    backend.paths = instrument.paths_for("interleaved")
    backend.camera, other = [
        SimpleNamespace(
            camera_controller=SimpleNamespace(_serial_number=identity),
            camera_parameters={"reinitialize_on_restart": target == key},
        )
        for key, identity in (("A", "PHX3"), ("B", "PHX2"))
    ]
    backend.other_cameras = [] if target == "A" else [other]
    with pytest.raises(ValueError, match=f"Camera {target}.*reinitialize_on_restart"):
        with backend.cameras():
            pytest.fail("restart policy must be rejected before camera access")


@pytest.mark.parametrize("operation", ["restore_pair_row", "finalize_position"])
@pytest.mark.parametrize("failed_stop", [True, False])
def test_return_failure_rechecks_stage_stop_before_releasing_pair(
    operation, failed_stop
) -> None:
    backend = object.__new__(PhysicalPairBackend)
    backend.check_stationary_axes = Mock()
    session = object.__new__(PairSession)
    backend.sessions = [session]
    session.backend = backend
    session.restored = False
    session.suspended = False
    session.inhibited = session.natural = True
    session.stopped = session.stage_restored = True
    session.motion = Mock()
    getattr(session.motion, operation).side_effect = RuntimeError("return timeout")
    session.specs = [Mock()]
    camera = Mock(_camera_stopped=True, _camera_restored=True)
    session.members = {"B": camera}
    session.handles = Mock()
    session.evidence = {}
    session.ni = None
    if failed_stop:
        session.motion.stop.side_effect = [RuntimeError("still moving"), None]
    with pytest.raises(RuntimeError, match="return timeout"):
        session.finalize_position(success=True)
    session.motion.stop.assert_called_once_with(natural=False)
    assert session.evidence["position_interruption"] == "return timeout"
    if operation == "restore_pair_row":
        session.motion.finalize_position.assert_not_called()
    if failed_stop:
        assert not session.stopped and not session.stage_restored
        session.motion.restore.assert_not_called()
        with pytest.raises(RuntimeError, match="recovery required"):
            session.restore_polling()
        session.handles.close.assert_called_once()
        session.motion.release.assert_not_called()
    else:
        assert session.stopped and session.stage_restored
        session.restore_polling()
    assert backend.recover()
    assert backend.recover()
    assert session.motion.stop.call_count == 1 + int(failed_stop)
    session.motion.restore.assert_called_once()
    session.motion.release.assert_called_once()
    camera.stop_camera.assert_not_called()
    camera.restore_camera.assert_not_called()
    assert session.restored


@pytest.mark.parametrize(
    "reference,rate",
    [
        ("/Board/PXIe_Clk100", 1e8),
        ("PXIe_Clk100", 1e8),
        ("/Board/None", 0),
        ("/Other/PXIe_Clk100", 1e8),
        ("PXIe_Clk100", 1e7),
    ],
)
def test_pair_timestamp_needs_verified_chassis_reference(
    instrument, reference, rate
) -> None:
    ni = executor(instrument)
    task = Mock()

    def commit() -> None:
        assert task.timing.ref_clk_src == "PXIe_Clk100"
        assert task.timing.ref_clk_rate == 100_000_000
        task.timing.ref_clk_src = reference
        task.timing.ref_clk_rate = rate

    task.start.side_effect = commit
    if reference in ("/Board/PXIe_Clk100", "PXIe_Clk100") and rate == 1e8:
        ni._start_synchronized(task, "Board")
        assert ni.references == {"Board": reference}
    else:
        with pytest.raises(RuntimeError, match="PXIe_Clk100"):
            ni._start_synchronized(task, "Board")
        assert not ni.references


def pair_task() -> Mock:
    """Reflect the pulse and trigger settings committed by the executor."""
    t = Mock()
    t.read.return_value = False
    t.write.side_effect = lambda data, **kwargs: 1 if data is False else data.shape[-1]
    start = t.triggers.start_trigger
    start.cfg_dig_edge_start_trig.side_effect = lambda terminal: setattr(
        start, "dig_edge_src", terminal
    )

    def pulse(counter: str, **kwargs) -> Mock:
        return Mock(
            co_pulse_time_initial_delay=kwargs["initial_delay"],
            co_pulse_high_time=kwargs["high_time"],
            co_pulse_idle_state=kwargs["idle_state"],
        )

    t.co_channels.add_co_pulse_chan_time.side_effect = pulse
    return t


@pytest.fixture
def scope_pair(instrument: SlabInstrument) -> SlabInstrument:
    data = instrument.to_dict()
    data["daq"]["scope_illumination"] = dict(QUEST_SCOPE_ILLUMINATION)
    return SlabInstrument.from_dict(data)


@pytest.mark.parametrize(
    "key,value",
    [
        ("width_us", 1000),
        ("delay_from_trigger_us", 80.0),
        ("path_b_counter", "waveform/ctr1"),
        ("path_b_terminal", "/waveform/PFI2"),
    ],
)
def test_reject_unqualified_scope_pair(
    scope_pair: SlabInstrument, key: str, value: object
) -> None:
    data = scope_pair.to_dict()
    data["daq"]["scope_illumination"][key] = value
    with pytest.raises(ValueError, match="scope illumination"):
        SlabInstrument.from_dict(data)


def test_scope_gate_cannot_alias_inhibit(scope_pair: SlabInstrument) -> None:
    data = scope_pair.to_dict()
    data["daq"]["inhibit_line"] = "waveform/port1/line5"
    with pytest.raises(ValueError, match="conflicts"):
        SlabInstrument.from_dict(data)


@pytest.mark.parametrize("level", [True, None])
def test_pair_requires_low_sync_before_arming(
    instrument: SlabInstrument, level: bool | None
) -> None:
    ni = executor(instrument)
    baseline = pair_task()
    baseline.read.return_value = level
    ni.ni.Task.return_value = baseline
    ni._low = Mock()
    ni._arm_outputs = Mock()
    with pytest.raises(RuntimeError, match="SYNC must be low"):
        ni.arm()
    baseline.di_channels.add_di_chan.assert_called_once_with("PXI1Slot2/port0/line0")
    baseline.close.assert_called_once()
    ni._arm_outputs.assert_not_called()
    assert not ni.armed and not ni.tasks
    ni.close()
    ni.release_owner.assert_called_once()


def test_scope_pair_program(
    scope_pair: SlabInstrument, instrument: SlabInstrument, ticks: dict
) -> None:
    assert scope_pair.fingerprint != instrument.fingerprint
    for path in ("path_a", "path_b"):
        camera = HamamatsuSlabAdapter(camera=Mock(), profile=scope_pair, path=path)
        assert camera.config["exposure_output"]["connectors"] == {
            "1": {"kind": "any_row_exposure", "polarity": "positive"},
            "3": {"kind": "global_exposure", "polarity": "positive"},
        }
        assert list(
            HamamatsuSlabAdapter(camera=Mock(), profile=instrument, path=path).config[
                "exposure_output"
            ]["connectors"]
        ) == ["1"]
    ni = executor(scope_pair)
    ni.ni.Task.side_effect = pair_task
    ni.arm()
    a = ni.tasks["out_a"]
    assert [c.args[0] for c in a.do_channels.add_do_chan.call_args_list] == [
        "PXI1Slot4/port0/line0",
        "PXI1Slot4/port0/line1",
    ]
    wave = a.write.call_args.args[0]
    assert wave.shape == (2, 200)
    np.testing.assert_array_equal(np.flatnonzero(wave[0]), np.arange(1, 11))
    np.testing.assert_array_equal(np.flatnonzero(wave[1]), np.arange(9, 99))
    for name, ctr, delay, width in (
        ("out_b", 1, 10430, 100),
        ("gate_b", 3, 10510, 900),
    ):
        task = ni.tasks[name]
        task.start.assert_called_once()
        start = task.triggers.start_trigger
        assert start.dig_edge_src == "/PXI1Slot4/PFI0" and start.retriggerable
        assert start.dig_edge_dig_fltr_enable
        pulse = task.co_channels.add_co_pulse_chan_time.call_args
        assert pulse.args[0] == f"PXI1Slot4/ctr{ctr}"
        assert pulse.kwargs["initial_delay"] == pytest.approx(delay * 1e-6)
        assert pulse.kwargs["high_time"] == pytest.approx(width * 1e-6)
    ni.counts = Mock(
        return_value=dict(enc=3, filtered=3, At=3, Ax=3, Bt=3, Bx=3, sync=2)
    )
    ni.tasks["row"].read.return_value = [True, False]
    for key, task in ni.clocks.items():
        task.in_stream.avail_samp_per_chan = len(ticks[key])
        task.read.return_value = ticks[key]
    evidence = {}
    ni.finish(evidence)
    gates = evidence["programmed_scope_gates"]
    assert [gate["delay_from_encoder_us"] for gate in gates.values()] == [90, 10510]
    assert gates["path_b"]["terminal"] == "PXI1Slot4/PFI5"
    assert not ni.armed
    ni.close()
    ni.release_owner.assert_called_once()


def test_scope_pair_rejects_bad_counter_before_start_and_drives_low(
    scope_pair: SlabInstrument,
) -> None:
    ni = executor(scope_pair)
    tasks = []

    def factory() -> Mock:
        task = pair_task()
        tasks.append(task)
        pulse = task.co_channels.add_co_pulse_chan_time
        normal = pulse.side_effect

        def changed(counter: str, **kwargs) -> Mock:
            ch = normal(counter, **kwargs)
            if counter.endswith("ctr3"):
                ch.co_pulse_high_time = 0.001
            return ch

        pulse.side_effect = changed
        return task

    ni.ni.Task.side_effect = factory
    with pytest.raises(RuntimeError, match="gate_b"):
        ni.arm()
    for key in ("out_a", "out_b", "gate_b"):
        ni.tasks[key].start.assert_not_called()
    ni.close()
    for task in tasks:
        task.close.assert_called_once()
    for task, line in zip(tasks[-3:], ("port0/line0", "port0/line1", "port1/line5")):
        assert task.do_channels.add_do_chan.call_args.args[0] == "PXI1Slot4/" + line
        task.write.assert_called_once_with(False, timeout=1)


@pytest.mark.parametrize(
    "failed,available",
    [
        ("gate_b", ["port0/line0", "port0/line1"]),
        ("out_a", ["port1/line5"]),
    ],
)
def test_gate_clear_failure_keeps_ownership_but_resets_other_lines(
    scope_pair: SlabInstrument, failed: str, available: list[str]
) -> None:
    ni = executor(scope_pair)
    ni.ni.Task.side_effect = pair_task
    ni.arm()
    stuck = ni.tasks[failed]
    stuck.close.side_effect = RuntimeError("uncertain clear")
    for _ in range(2):
        writes = []

        def low_task() -> Mock:
            task = pair_task()
            writes.append(task)
            return task

        ni.ni.Task.side_effect = low_task
        with pytest.raises(RuntimeError, match="cleanup failed"):
            ni.close()
        assert [task.do_channels.add_do_chan.call_args.args[0] for task in writes] == [
            "PXI1Slot4/" + pin for pin in available
        ]
        for task in writes:
            task.write.assert_called_once_with(False, timeout=1)
    stuck.close.assert_called_once()
    ni.release_owner.assert_not_called()


def test_all_tasks_on_timestamp_boards_reserve_same_reference(instrument) -> None:
    """Even on-demand edge monitors reserve their board's clock in DAQmx."""
    ni = executor(instrument)
    ni.ni.Task.side_effect = pair_task
    ni.arm()
    try:
        assert "gate_b" not in ni.tasks
        assert ni.tasks["out_a"].write.call_args.args[0].shape == (200,)
        assert len(ni.references) == 2
        for key in (
            "row",
            "enc",
            "At",
            "Ax",
            "Bt",
            "Bx",
            *("ticks_" + k for k in ("enc", "At", "Ax", "Ae", "Bx", "Be", "sync")),
        ):
            active = ni.tasks[key]
            active.start.assert_called_once()
            assert active.timing.ref_clk_src == "PXIe_Clk100"
            assert active.timing.ref_clk_rate == 100_000_000
    finally:
        ni.close()


@pytest.mark.parametrize("lag_ticks", [-1, 0, 14, 15, 20])
def test_sync_end_uses_one_raw_encoder_count(ticks, lag_ticks):
    ticks["sync"][-1] = ticks["sync"][0] + ticks["enc"][-1] + lag_ticks
    assert verify_pair_timing(ticks, 3)["sync_trailing_lag_us"] == 10 * lag_ticks
    ticks["Bx"][1] -= 5
    with pytest.raises(RuntimeError, match="phase"):
        verify_pair_timing(ticks, 3)


@pytest.mark.parametrize("direction", [-1, 1])
def test_profile_delay_matches_daq_and_signed_placement(
    instrument, direction, tmp_path
) -> None:
    from navigate.model.slab_acquisition import _normalize
    from navigate.model.slab_interleaving import timing_report
    from navigate.tools.simulate_dual_slab import example_settings

    settings = example_settings(tmp_path, direction=direction)
    settings.update(
        backend="physical",
        instrument=instrument.to_dict(),
        settling_time_ms=2000,
        height_mode="list",
        scope_only=True,
        native_sync_confirmed=True,
    )
    settings["request"]["height_positions_um"] = [0]
    for view, optics, path in zip(
        settings["calibration"]["views"],
        settings["optical_geometry"]["views"],
        instrument.paths_for("interleaved"),
    ):
        view["shape"] = optics["shape"] = path["camera"]["shape"]
        optics["camera_identity"] = path["camera"]["serial_number"]
    _, plan = _normalize(settings)
    paths = timing_report(plan, "interleaved", instrument)["paths"]
    delays = tuple(path["timing"]["trigger_delay_ns"] for path in paths)
    assert PairProgram(instrument, plan.sweeps[0].frame_count, delays).delays_ns == (
        10_000,
        10_430_000,
    )
    assert paths[1]["first_group_relative_motion_um"][str(direction)] == pytest.approx(
        direction * 0.54705
    )


@pytest.fixture
def discovery(monkeypatch):
    """Model the two possible DCAM discovery orders without loading an SDK."""
    import sys
    from navigate.model.device_startup_functions import SequenceDeviceFactory
    from navigate.model.devices.camera.frame_receipts import CameraReceiptState

    opened = []

    class Camera:
        def __init__(self, index, *, preserve_subarray=False):
            self.device_index = index
            self._serial_number = "PHX2"
            self.dev_close = Mock()
            self.get_camera_handler = Mock(return_value=object())
            self._slab_allocated = False
            self._receipt_state = Mock(return_value=CameraReceiptState())
            opened.append((self, preserve_subarray))

    registry = SimpleNamespace(maxCameras=2, numCameras=2)
    monkeypatch.setitem(
        sys.modules,
        "navigate.model.devices.APIs.hamamatsu.HamamatsuAPI",
        SimpleNamespace(DCAM=Camera, camReg=registry),
    )
    a = Camera(1)
    a._serial_number = "PHX3"
    b = Camera(0)
    cache = {"PHX2": b, "PHX3": a}
    monkeypatch.setattr(SequenceDeviceFactory, "_connections", {"camera": cache})
    opened.clear()
    return a, b, registry, cache, opened


def test_discovered_camera_b_borrowed_across_failures(discovery):
    a, b, _, _, opened = discovery
    with pytest.raises(ValueError, match="later preflight failed"):
        with _secondary_dcam(a, "PHX2") as other:
            assert other is b
            raise ValueError("later preflight failed")
    with _secondary_dcam(a, "PHX2") as other:
        assert other is b
    assert not opened
    b.dev_close.assert_not_called()
    a.dev_close.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "active",
        "stale",
        "wrong_serial",
        "closed",
        "wrong_index",
        "missing",
        "registry",
        "enabled",
        "running",
        "legacy_cleanup_unconfirmed",
        "blocked_reason",
        "allocated",
    ],
)
def test_refuse_unverified_discovery_handles(discovery, fault):
    a, b, registry, cache, opened = discovery
    if fault == "active":
        cache["PHX2"] = a
    elif fault == "stale":
        cache["PHX3"] = object()
    elif fault == "wrong_serial":
        b._serial_number = "PHX9"
    elif fault == "closed":
        b.get_camera_handler.return_value = None
    elif fault == "wrong_index":
        b.device_index = a.device_index
    elif fault == "missing":
        del cache["PHX2"]
    elif fault == "registry":
        registry.numCameras = 1
    elif fault == "allocated":
        b._slab_allocated = True
    else:
        setattr(b._receipt_state(), fault, True)
    with pytest.raises(RuntimeError, match="Camera B|second DCAM"):
        with _secondary_dcam(a, "PHX2"):
            pytest.fail("borrowed invalid handle")
    assert not opened
    b.dev_close.assert_not_called()
    a.dev_close.assert_not_called()


def test_session_owned_camera_released_on_failure(discovery):
    a, _, registry, cache, opened = discovery
    a.device_index = 0
    del cache["PHX2"]
    registry.numCameras = 1
    with pytest.raises(ValueError, match="later preflight failed"):
        with _secondary_dcam(a, "PHX2") as other:
            assert opened == [(other, True)]
            assert other.device_index == 1
            raise ValueError("later preflight failed")
    other.dev_close.assert_called_once_with()
    a.dev_close.assert_not_called()
    assert "PHX2" not in cache


def test_pair_long_stream_limits_and_row_boundaries(instrument) -> None:
    profile = instrument.to_dict()
    profile["motion"]["max_frames"] = 8 * 65534
    extended = SlabInstrument.from_dict(profile)
    PairProgram(extended, 8 * 65534, (10000, 10430000), 8)
    with pytest.raises(ValueError, match="Unqualified"):
        PairProgram(extended, 65535, (10000, 10430000))
    profile["motion"]["max_frames"] += 1
    with pytest.raises(ValueError, match="Quest pair"):
        SlabInstrument.from_dict(profile).require_quest_pair()

    t = PairTiming(2 * 65534, 2)
    sync = []
    for first in range(0, t.frames, 127):
        enc = [
            5000 + i * 2667 + (i // 65534) * 800000
            for i in range(first, min(first + 127, t.frames))
        ]
        t.append(
            dict(
                enc=enc,
                **{
                    k: [n + delay for n in enc]
                    for k, delay in dict(At=1, Ax=4, Ae=934, Bx=1046, Be=1976).items()
                },
            )
        )
        assert t.trace is None and t.minimum_gap_ms == 1.12
    for start, end in zip(t.first_enc, t.last_enc):
        sync.extend([int(start) + 5000, int(end) + 10001])
    r = t.finish(sync)
    assert r["verified_pairs"] == 131068 and r["timing_detail"] == "summary"
    assert r["row_min_gap_ba_ms"] == [6.95, 6.95]
    assert r["measured_combined_hz"] == pytest.approx(200000 / 2667)
    sync[2] += 5001
    with pytest.raises(RuntimeError, match="bracket"):
        t.finish(sync)


def test_pair_block_boundary_rejects_short_gap(ticks) -> None:
    t = PairTiming(3, 1)
    t.append({k: v[:2] for k, v in ticks.items()})
    bad = {k: [v[1] + 2071] for k, v in ticks.items()}
    with pytest.raises(RuntimeError, match="B frame 2.*A frame 3.*0.99 ms"):
        t.append(bad)
    assert t.count == 2
    t.append({k: v[2:] for k, v in ticks.items()})
    assert t.finish(ticks["sync"]) == verify_pair_timing(ticks, 3)


def test_ni_live_drain_keeps_cumulative_counts(instrument) -> None:
    config = instrument.to_dict()
    config["motion"]["max_frames"] = 4096
    n = 2048
    ni = NIPairExecutor(
        PairProgram(SlabInstrument.from_dict(config), n, (10000, 10430000), 2),
        driver=Mock(),
        release_owner=Mock(),
    )
    ticks = [5000 + i * 2667 + int(i >= 1024) * 70000 for i in range(n)]
    sync = [5000, ticks[1023] + 5001, ticks[1024], ticks[-1] + 5001]

    class Clock:
        def __init__(self, values: list[int]) -> None:
            self.values = values
            self.in_stream = self
            self.avail_samp_per_chan = 0
            self.taken = 0

        def read(self, number_of_samples_per_channel: int, timeout: float) -> list[int]:
            assert (
                0 < number_of_samples_per_channel <= min(128, self.avail_samp_per_chan)
            )
            start = self.taken
            self.avail_samp_per_chan -= number_of_samples_per_channel
            self.taken += number_of_samples_per_channel
            return self.values[start : self.taken]

    for key, delay in dict(enc=0, At=1, Ax=4, Ae=934, Bx=1046, Be=1976).items():
        ni.clocks[key] = Clock([v + delay for v in ticks])
    ni.clocks["sync"] = Clock(sync)
    ni.clocks["sync"].avail_samp_per_chan = 4
    ni.monitors = {k: Mock() for k in ("enc", "filtered", "At", "Ax", "Bt", "Bx")}
    row = ni.tasks["row"] = Mock()
    row.in_stream.total_samp_per_chan_acquired = 4
    row.read.return_value = [True, False] * 2
    for i in range(16, n + 1, 16):
        for task in ni.monitors.values():
            task.read.return_value = i
        for k, clock in ni.clocks.items():
            if k != "sync":
                clock.avail_samp_per_chan = i - clock.taken - int(k == "Be" and i < n)
                clock.total_samp_per_chan_acquired = (
                    clock.taken + clock.avail_samp_per_chan
                )
        assert ni.counts()["enc"] == i
        assert ni.timing.count == i - int(i < n)
    assert ni.exposures_finished(ni.counts())
    result = {}
    ni.finish(result)
    assert result["counts"]["enc"] == result["verified_pairs"] == n
    assert "ticks_10us" not in result and result["timing_detail"] == "summary"
    assert result["min_gap_ab_ms"] == 1.12


@pytest.mark.parametrize("arm", ["A", "B"])
def test_one_active_path_owns_trigger_and_gate(scope_pair, ticks, arm: str) -> None:
    mode = "path_" + arm.lower()
    with pytest.raises(ValueError, match="delay"):
        PairProgram(scope_pair, 3, (10430000,), path_mode=mode)
    program = PairProgram(scope_pair, 3, (10000,), path_mode=mode)
    ni = NIPairExecutor(program, driver=Mock(), release_owner=Mock())
    ni.ni.Task.side_effect = pair_task
    ni.arm()
    assert set(ni.monitors) == {"At", "Ax", "Bt", "Bx", "enc", "filtered"}
    assert ("out_a" in ni.tasks) == (arm == "A")
    assert ("out_b" in ni.tasks) == ("gate_b" in ni.tasks) == (arm == "B")
    if arm == "B":
        for key, delay in (("out_b", 10), ("gate_b", 90)):
            call = ni.tasks[key].co_channels.add_co_pulse_chan_time.call_args
            assert call.kwargs["initial_delay"] == pytest.approx(delay * 1e-6)
        ticks["Bx"] = ticks["Ax"]
        ticks["Be"] = ticks["Ae"]
    else:
        wave = ni.tasks["out_a"].write.call_args.args[0]
        np.testing.assert_array_equal(np.flatnonzero(wave[0]), np.arange(1, 11))
        np.testing.assert_array_equal(np.flatnonzero(wave[1]), np.arange(9, 99))
    inactive = "B" if arm == "A" else "A"
    counts = program.expected_counts()
    assert counts[inactive + "x"] == counts[inactive + "t"] == 0
    assert counts[arm + "x"] == counts[arm + "t"] == 3
    ni.counts = Mock(return_value=counts)
    ni.tasks["row"].read.return_value = [True, False]
    for key, task in ni.clocks.items():
        assert not key.startswith(inactive)
        task.in_stream.avail_samp_per_chan = len(ticks[key])
        task.in_stream.total_samp_per_chan_acquired = len(ticks[key])
        task.read.return_value = ticks[key]
    assert ni.exposures_finished(counts)
    assert not ni.exposures_finished(dict(counts, **{inactive + "t": 1}))
    evidence = {}
    ni.finish(evidence)
    assert evidence["verified_frames"] == 3
    assert evidence["min_gap_ms"] == 17.36
    assert set(evidence["programmed_scope_gates"]) == {mode}
    assert evidence["programmed_scope_gates"][mode]["delay_from_encoder_us"] == 90
    assert evidence["measured_combined_hz"] == pytest.approx(37.5, rel=0.001)
    ni.close()
    ni.release_owner.assert_called_once()


@pytest.mark.parametrize("arm", ["A", "B"])
def test_solo_timing_checks_across_blocks(arm: str) -> None:
    timing = PairTiming(3, 1, "path_" + arm.lower())

    def block(edge: int) -> dict[str, list[int]]:
        ticks = {"enc": [edge], arm + "x": [edge + 4], arm + "e": [edge + 934]}
        if arm == "A":
            ticks["At"] = [edge + 1]
        return ticks

    timing.append(block(5000))
    assert timing.minimum_gap_ms is None
    with pytest.raises(RuntimeError, match="gap below"):
        timing.append(block(6029))
