# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Commissioning limits, timestamp validation, and dual-camera cleanup."""

from __future__ import annotations

from importlib.resources import files
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.devices.daq.ni_pair import (
    NIPairExecutor,
    PairProgram,
    verify_pair_timing,
)
from navigate.model.physical_pair import PhysicalPairBackend, PairSession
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


def test_all_tasks_on_timestamp_boards_reserve_same_reference(instrument) -> None:
    """Even on-demand edge monitors reserve their board's clock in DAQmx."""
    ni = executor(instrument)

    def task() -> Mock:
        t = Mock()
        t.write.side_effect = lambda data, **kwargs: 1 if data is False else len(data)
        start = t.triggers.start_trigger
        start.cfg_dig_edge_start_trig.side_effect = lambda terminal: setattr(
            start, "dig_edge_src", terminal
        )
        t.co_channels.add_co_pulse_chan_time.return_value.co_pulse_time_initial_delay = (
            0.01043
        )
        return t

    ni.ni.Task.side_effect = task
    ni.arm()
    try:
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
