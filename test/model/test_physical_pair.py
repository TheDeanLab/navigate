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
            for k, delay in dict(At=1, Ax=4, Ae=934, Bx=1059, Be=1989).items()
        },
    )


def test_exposure_timing_per_pair_and_across_boundary(ticks):
    r = verify_pair_timing(ticks, 3)
    assert r["sync_to_encoder_ms"] == 50
    assert r["gap_ab_ms"] == [1.25] * 3
    assert r["gap_ba_ms"] == [6.82, 6.81]
    assert r["phase_ms"] == [10.55] * 3


@pytest.mark.parametrize(
    "field,delta,reason",
    [
        ("enc", 0, "Incomplete"),
        ("sync", 12, "bracket"),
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
        ticks[k][-1] -= 590
    with pytest.raises(RuntimeError, match="gap"):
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
        PairProgram(instrument, 3, (10000, 10550000))
    with pytest.raises(ValueError, match="Unqualified"):
        PairProgram(instrument, 601, (10000, 10560000))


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
        PairProgram(instrument, 3, (10000, 10560000)),
        driver=Mock(),
        release_owner=Mock(),
    )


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
