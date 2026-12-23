"""Independent streams sharing one trigger trajectory, with grouped recovery."""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, cast

import numpy as np
import pytest
import zarr

from navigate.model import multiview_sweep
from navigate.model.frame_pipeline import FrameStream
from navigate.model.multiview_sweep import run_group_attempt, validate_group
from navigate.model.sweep_contract import CoordinatorOptions, SweepSpec
from navigate.model.sweep_coordinator import _simulation_writer
from navigate.model.synthetic_multiview import SyntheticMultiViewBackend
from navigate.model.synthetic_sweep import SyntheticSweepConfig
from navigate.tools.slab_geometry import plan_slab, plan_sweep_groups
from test.model.test_synthetic_slab_acquisition import make_slab


def grouped_plan(*, mode="encoder", direction=1, multi=False):
    original = make_slab(multi=multi, timing_mode=mode, direction=direction)
    left = original.calibration.views[0]
    right = replace(left, view_id="right", shape=(6, 8), center_um=(0.5, 0, 0))
    return plan_slab(
        replace(original.calibration, views=(left, right)),
        replace(
            original.request, spacing_view="left", view_groups=(("left", "right"),)
        ),
    )


def members(plan, backend, *, group_index=0, attempt_id=0):
    positions = tuple(dict.fromkeys((s.height_index, s.row_index) for s in plan.sweeps))
    indices = plan_sweep_groups(plan)[group_index]
    specs, caps = [], []
    for index in indices:
        sweep = plan.sweeps[index]
        capability = backend.describe(sweep)
        caps.append(capability)
        specs.append(
            SweepSpec(
                sweep,
                FrameStream(
                    "group-test", str(sweep.sweep_id), attempt_id, capability.camera_id
                ),
                plan.request.timing_mode,
                round(1e9 / plan.sampling.frame_rate_hz),
                positions.index((sweep.height_index, sweep.row_index)),
                plan.request.channels.index(sweep.channel),
                (len(positions), len(plan.request.channels), 1, sweep.frame_count),
            )
        )
    return tuple(specs), tuple(caps), indices


def run(
    tmp_path, *, backend=None, plan=None, options=None, writer_factory=None, **kwargs
):
    backend = SyntheticMultiViewBackend() if backend is None else backend
    plan = grouped_plan() if plan is None else plan
    options = CoordinatorOptions() if options is None else options
    specs, caps, indices = members(plan, backend)
    paths = tuple(tmp_path / f"view-{spec.stream.camera_id}" for spec in specs)
    result = run_group_attempt(
        backend,
        specs,
        caps,
        paths,
        options,
        _simulation_writer if writer_factory is None else writer_factory,
        sweep_indices=indices,
        total_sweeps=len(plan.sweeps),
        **kwargs,
    )
    return result, backend, specs, paths


@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
@pytest.mark.parametrize("direction", [-1, 1])
def test_group_arms_all_cameras_then_launches_one_shared_motion(
    tmp_path, mode, direction
):
    result, backend, specs, paths = run(
        tmp_path, plan=grouped_plan(mode=mode, direction=direction)
    )
    assert all(item.complete for item in result)
    assert len(backend.group_sessions) == 1 and len(backend.sessions) == 2
    group = backend.group_sessions[0]
    assert group.restored
    operations = [event[1] for event in backend.trace]
    assert operations.count("start_scan") == operations.count("arm_daq") == 1
    start = operations.index("start_scan")
    assert (
        operations[:start].count("arm_camera")
        == operations[:start].count("arm_receiver")
        == 2
    )
    for name in ("stop_stage", "restore_stage", "restore_daq", "restore_polling"):
        assert operations.count(name) == 1
    triggers = [
        [item.trigger_ns for item in member.exposures] for member in group.members
    ]
    assert triggers[0] == triggers[1]
    assert len(triggers[0]) == specs[0].sweep.frame_count
    assert (
        sum(event[1] == "encoder" for event in backend.trace)
        == specs[0].sweep.frame_count
    )
    for result_item, spec, path in zip(result, specs, paths):
        store = zarr.open_group(str(path), mode="r")
        pixels, records, valid = store["pixels"], store["records"], store["valid"]
        assert (
            isinstance(pixels, zarr.Array)
            and isinstance(records, zarr.Array)
            and isinstance(valid, zarr.Array)
        )
        for k in range(spec.sweep.frame_count):
            address = (spec.position_index, 0, spec.channel_index, k)
            row, col = np.indices(spec.sweep.view.shape)
            np.testing.assert_array_equal(pixels[address], 17 * k + 3 * row + col)
            serialized = records[address]
            assert isinstance(serialized, str)
            record = json.loads(serialized)
            assert record["receipt"]["stream"]["camera_id"] == spec.stream.camera_id
            assert record["receipt"]["timestamp"]["value_ns"] == triggers[0][k]
            assert tuple(record["planned_position_um"]) == spec.sweep.image_center(k)
            assert valid[address]
        saved = json.loads((path / "group.json").read_text())
        assert saved["mode"] == "simultaneous" and saved["trigger_offsets_ns"] == [0, 0]
        assert saved["members"][0]["sweep_id"] == specs[0].stream.sweep_id
        assert saved["shared_start_ns"] == result_item.started_ns
        assert json.loads((path / "attempt_result.json").read_text())["complete"]
    assert json.loads((paths[0] / "group.json").read_text()) == json.loads(
        (paths[1] / "group.json").read_text()
    )


def test_slower_camera_drains_before_either_camera_is_stopped(tmp_path):
    base = SyntheticSweepConfig()
    backend = SyntheticMultiViewBackend(
        base,
        view_configs={
            "right": replace(base, readout_ns=120_000_000, camera_busy_ns=1_000_000)
        },
    )
    result, backend, specs, _ = run(tmp_path, backend=backend)
    assert all(item.complete for item in result)
    group = backend.group_sessions[0]
    left, right = group.members
    assert right.exposures[-1].completion_ns > left.exposures[-1].completion_ns
    first_stop = min(time for time, event, _ in backend.trace if event == "stop_camera")
    assert first_stop >= right.exposures[-1].completion_ns
    assert result[0].finished_ns == result[1].finished_ns
    assert right.camera_frames == left.camera_frames == specs[0].sweep.frame_count


@pytest.mark.parametrize(
    "fault", ["drop", "duplicate", "copy", "collect", "arm", "busy"]
)
def test_member_fault_invalidates_whole_group_and_restores_both_cameras(
    tmp_path, fault
):
    base = SyntheticSweepConfig(allow_busy_rejection=fault == "busy")
    changes: dict[str, Any] = {
        "drop": {"drop_launches": (1,)},
        "duplicate": {"duplicate_sequences": (1,)},
        "copy": {"fail_methods": ("copy_frame",)},
        "collect": {"fail_methods": ("collect_status",)},
        "arm": {"fail_methods": ("arm_camera",)},
        "busy": {"camera_busy_ns": 100_000_000},
    }[fault]
    backend = SyntheticMultiViewBackend(
        base, view_configs={"right": replace(base, **changes)}
    )
    result, backend, _, paths = run(tmp_path, backend=backend)
    assert all(item.status == "failed" and not item.complete for item in result)
    assert backend.group_sessions[0].restored
    for item in result:
        assert item.reconciliation is not None
        assert any(
            issue.code == "group_incomplete" for issue in item.reconciliation.issues
        )
    for path in paths:
        assert not json.loads((path / "attempt_result.json").read_text())["complete"]


def test_transport_fault_in_first_camera_still_drains_second_camera(tmp_path):
    base = SyntheticSweepConfig()
    backend = SyntheticMultiViewBackend(
        base,
        view_configs={
            "left": replace(base, fail_methods=("copy_frame",)),
            "right": replace(base, readout_ns=80_000_000, camera_busy_ns=1_000_000),
        },
    )
    result, backend, _, _ = run(tmp_path, backend=backend)
    assert all(not item.complete for item in result)
    right = backend.group_sessions[0].members[1]
    assert right.exposures
    assert right.camera_frames == len(right.exposures)
    stop = next(
        time
        for time, event, member in backend.trace
        if event == "stop_camera" and member == right.spec.sweep.sweep_id
    )
    assert stop >= right.exposures[-1].completion_ns
    assert result[1].reconciliation is not None
    assert result[1].reconciliation.written_frames == right.camera_frames


@pytest.mark.parametrize("initial", [False, True])
def test_cancellation_is_group_wide_and_preserves_all_attempts(tmp_path, initial):
    state = [initial]

    def progress(value):
        if value.received_frames:
            state[0] = True

    result, backend, _, paths = run(
        tmp_path, cancelled=lambda: state[0], progress=progress
    )
    assert all(item.status == "cancelled" for item in result)
    assert not backend.sessions if initial else backend.group_sessions[0].restored
    assert all((path / "attempt_result.json").exists() for path in paths)


@pytest.mark.parametrize("cancel", [True, False])
def test_pair_correction_keeps_stop_reason_and_requires_recovery(
    tmp_path: Path, cancel: bool
) -> None:
    """Distinguish an interrupted correction from a motor fault after disk drain."""
    backend = SyntheticMultiViewBackend()
    backend.physical_interleaved = True
    specs, caps, indices = members(grouped_plan(), backend)
    paths = tuple(tmp_path / spec.stream.camera_id for spec in specs)
    create = backend.create_group_session
    correcting = False

    def create_pair(group: tuple[SweepSpec, ...], capacity: int) -> Any:
        session = create(group, capacity)

        def bind(check: Callable[[], None]) -> None:
            def finalize(*, success: bool) -> None:
                nonlocal correcting
                assert success
                correcting = True
                check()
                raise RuntimeError("Correction failed")

            session.finalize_position = finalize

        session.set_cancel_check = bind
        return session

    backend.create_group_session = create_pair
    results = run_group_attempt(
        backend,
        specs,
        tuple(replace(cap, simulation=False) for cap in caps),
        paths,
        CoordinatorOptions(),
        _simulation_writer,
        sweep_indices=indices,
        physical_pair=True,
        cancelled=lambda: correcting and cancel,
    )
    assert correcting
    reason = "Multiview group cancelled" if cancel else "Correction failed"
    for result, path in zip(results, paths):
        assert result.status == ("cancelled" if cancel else "failed")
        assert not result.complete
        assert result.cleanup_errors == (f"finalize_position: {reason}",)
        saved = json.loads((path / "attempt_result.json").read_bytes())
        assert saved["status"] == result.status
        assert saved["cleanup_errors"] == list(result.cleanup_errors)


def test_cleanup_failure_is_shared_and_prevents_another_group(tmp_path):
    base = SyntheticSweepConfig()
    backend = SyntheticMultiViewBackend(
        base, view_configs={"right": replace(base, fail_methods=("restore_camera",))}
    )
    result, backend, specs, _ = run(tmp_path, backend=backend)
    assert all(item.status == "failed" and item.cleanup_errors for item in result)
    assert result[0].cleanup_errors == result[1].cleanup_errors
    assert not backend.group_sessions[0].restored
    with pytest.raises(RuntimeError, match="Restore"):
        backend.create_group_session(specs, 2)


def test_aggregate_memory_limit_prevents_any_output_or_session(tmp_path):
    backend = SyntheticMultiViewBackend()
    plan = grouped_plan()
    specs, caps, _ = members(plan, backend)
    required = [np.prod(spec.sweep.view.shape) * 2 * 16 for spec in specs]
    options = CoordinatorOptions(max_buffer_bytes=int(max(required)))
    paths = tuple(tmp_path / f"camera-{index}" for index in range(2))
    with pytest.raises(ValueError, match="memory budget"):
        run_group_attempt(backend, specs, caps, paths, options, _simulation_writer)
    assert backend.sessions == [] and not any(path.exists() for path in paths)


@pytest.mark.parametrize(
    "field,value",
    [
        ("fast_start_um", 30),
        ("height_um", 2),
        ("channel", "other"),
        ("speed_um_s", 10),
        ("frame_count", 2),
    ],
)
def test_group_refuses_incompatible_trajectory_before_session(field, value):
    backend = SyntheticMultiViewBackend()
    specs, caps, _ = members(grouped_plan(), backend)
    changed = replace(specs[1], sweep=replace(specs[1].sweep, **{field: value}))
    with pytest.raises(ValueError, match="trajectory"):
        validate_group((specs[0], changed), caps, CoordinatorOptions())
    assert backend.sessions == []


@pytest.mark.parametrize(
    "fault",
    [
        "same_camera",
        "same_view",
        "same_sweep",
        "period",
        "epoch",
        "physical",
        "unstable",
    ],
)
def test_group_capabilities_and_identity_are_explicit(fault):
    backend = SyntheticMultiViewBackend()
    specs, caps, _ = members(grouped_plan(), backend)
    second = specs[1]
    if fault == "same_camera":
        second = replace(
            second, stream=replace(second.stream, camera_id=specs[0].stream.camera_id)
        )
    elif fault == "same_view":
        second = replace(second, sweep=replace(second.sweep, view=specs[0].sweep.view))
    elif fault == "same_sweep":
        second = replace(
            second, stream=replace(second.stream, sweep_id=specs[0].stream.sweep_id)
        )
    elif fault == "period":
        second = replace(second, period_ns=second.period_ns + 1)
    elif fault == "epoch":
        second = replace(second, stream=replace(second.stream, attempt_id=1))
    else:
        caps = (
            caps[0],
            replace(
                caps[1],
                **(
                    {"simulation": False}
                    if fault == "physical"
                    else {"stable_copy": False}
                ),
            ),
        )
    with pytest.raises(ValueError):
        validate_group((specs[0], second), caps, CoordinatorOptions())


@pytest.mark.parametrize(
    "field,value",
    [
        ("speed_scale", 1.1),
        ("waveform_ns", 2000),
        ("missing_start", True),
        ("rearm_ns", 1),
        ("hang_motion", True),
    ],
)
def test_view_overrides_cannot_silently_replace_shared_motion_or_daq(field, value):
    with pytest.raises(ValueError, match="shared motion"):
        SyntheticMultiViewBackend(
            view_configs={"right": replace(SyntheticSweepConfig(), **{field: value})}
        )


def test_per_view_fault_cannot_claim_shared_stage_restore():
    with pytest.raises(ValueError, match="camera lifecycle"):
        SyntheticMultiViewBackend(
            view_configs={
                "right": SyntheticSweepConfig(fail_methods=("restore_stage",))
            }
        )


def test_view_configuration_snapshot_cannot_be_mutated_after_preflight():
    config = SyntheticSweepConfig(exposure_ns=2_000_000)
    requested = {"right": config}
    backend = SyntheticMultiViewBackend(view_configs=requested)
    requested.clear()
    assert backend.configuration_for("right") == config
    with pytest.raises(TypeError):
        cast(Any, backend.view_configs)["right"] = SyntheticSweepConfig()
    with pytest.raises(TypeError, match="mapping"):
        SyntheticMultiViewBackend(view_configs=cast(Any, False))


@pytest.mark.parametrize("method", ["prepare", "start_scan", "restore_daq"])
def test_leader_camera_override_preserves_shared_failure_injection(tmp_path, method):
    config = SyntheticSweepConfig(fail_methods=(method,))
    camera = replace(config, exposure_ns=2_000_000, fail_methods=())
    backend = SyntheticMultiViewBackend(
        config, view_configs={"left": camera, "right": camera}
    )
    results, backend, _, _ = run(tmp_path, backend=backend)
    assert all(result.status == "failed" for result in results)
    assert method in backend.group_sessions[0].leader.config.fail_methods
    if method == "restore_daq":
        assert all(result.cleanup_errors for result in results)
    else:
        assert all(
            result.error is not None and method in result.error for result in results
        )


def test_shared_failure_merge_keeps_camera_specific_overrides_independent():
    config = SyntheticSweepConfig(fail_methods=("start_scan", "arm_camera"))
    backend = SyntheticMultiViewBackend(
        config,
        view_configs={
            "left": replace(config, fail_methods=("copy_frame",)),
            "right": replace(config, fail_methods=("collect_status",)),
        },
    )
    specs, _, _ = members(grouped_plan(), backend)
    session = backend.create_group_session(specs, 2)
    assert session.leader.config.fail_methods == ("start_scan", "copy_frame")
    assert session.followers[0].config.fail_methods == ("collect_status",)


def test_readiness_requires_every_camera_and_receiver():
    backend = SyntheticMultiViewBackend()
    specs, _, _ = members(grouped_plan(), backend)
    session = backend.create_group_session(specs, 2)
    session.prepare()
    session.arm_camera(specs[0].stream)
    session.arm_receiver(specs[0].stream)
    session.arm_daq()
    assert not session.is_ready()
    with pytest.raises(RuntimeError, match="Every camera"):
        session.start_scan()
    assert not any(event[1] == "start_scan" for event in backend.trace)
    session.arm_camera(specs[1].stream)
    session.arm_receiver(specs[1].stream)
    assert session.is_ready()
    session.start_scan()
    with pytest.raises(RuntimeError):
        session.start_scan()


def test_unknown_camera_cannot_copy_or_collect_another_stream():
    backend = SyntheticMultiViewBackend()
    specs, _, _ = members(grouped_plan(), backend)
    session = backend.create_group_session(specs, 2)
    with pytest.raises(ValueError, match="does not belong"):
        session.collect_status(replace(specs[0].stream, attempt_id=1), 1)


def test_writer_failure_invalidates_sibling_with_retained_owned_images(tmp_path):
    writers = []

    def factory(path, spec, caps, options, clock):
        writer = _simulation_writer(path, spec, caps, options, clock)
        writers.append(writer)
        if spec.stream.camera_id == "right":
            original = writer.submit

            def fail(frame):
                if frame.record.frame_ordinal == 1:
                    raise RuntimeError("writer disconnected")
                original(frame)

            cast(Any, writer).submit = fail
        return writer

    results, backend, _, _ = run(tmp_path, writer_factory=factory)
    assert all(not item.complete for item in results)
    assert all(writer.pending == 0 for writer in writers)
    assert backend.group_sessions[0].restored


def test_progress_observer_fault_is_advisory(tmp_path):
    def disconnected(_value):
        raise BrokenPipeError("observer left")

    results, _, _, _ = run(tmp_path, progress=disconnected)
    assert all(item.complete for item in results)


@pytest.mark.parametrize("failure", ["motion", "drain", "start", "restore_daq"])
def test_shared_failures_and_deadlines_invalidate_all_members(tmp_path, failure):
    options = CoordinatorOptions(
        sweep_timeout_ns=400_000_000, drain_timeout_ns=10_000_000
    )
    config = SyntheticSweepConfig()
    overrides = {}
    if failure == "motion":
        config = replace(config, hang_motion=True)
    elif failure == "drain":
        overrides = {
            "right": replace(config, readout_ns=300_000_000, camera_busy_ns=1_000_000)
        }
    else:
        config = replace(
            config, fail_methods=("start_scan" if failure == "start" else failure,)
        )
    backend = SyntheticMultiViewBackend(config, view_configs=overrides)
    results, backend, _, _ = run(tmp_path, backend=backend, options=options)
    assert all(item.status == "failed" and not item.complete for item in results)
    assert results[0].finished_ns == results[1].finished_ns
    assert backend.group_sessions[0].restored is (failure != "restore_daq")


@pytest.mark.parametrize("kind", ["existing", "alias", "nested"])
def test_paths_cannot_overwrite_or_overlap_before_reserving_a_session(tmp_path, kind):
    backend = SyntheticMultiViewBackend()
    specs, caps, _ = members(grouped_plan(), backend)
    first = tmp_path / "first"
    second = tmp_path / "second"
    if kind == "existing":
        first.mkdir()
        (first / "keep").write_text("original")
    elif kind == "alias":
        second = tmp_path / "intermediate" / ".." / "first"
    else:
        second = first / "nested"
    with pytest.raises((ValueError, FileExistsError)):
        run_group_attempt(
            backend,
            specs,
            caps,
            (first, second),
            CoordinatorOptions(),
            _simulation_writer,
        )
    assert backend.sessions == []
    if kind == "existing":
        assert (first / "keep").read_text() == "original"
    else:
        assert not first.exists()


def test_result_publication_failure_invalidates_every_member(tmp_path, monkeypatch):
    original = multiview_sweep._atomic_json

    def fail(path, value):
        if path.name == "attempt_result.json" and "right" in str(path):
            raise OSError("result journal unavailable")
        original(path, value)

    monkeypatch.setattr(multiview_sweep, "_atomic_json", fail)
    results, backend, _, _ = run(tmp_path)
    assert all(item.status == "failed" and item.cleanup_errors for item in results)
    assert results[0].cleanup_errors == results[1].cleanup_errors
    assert backend.group_sessions[0].restored


def test_writer_creation_failure_cleans_up_already_created_sibling(tmp_path):
    writers = []

    def factory(path, spec, caps, options, clock):
        if spec.stream.camera_id == "right":
            raise OSError("cannot allocate second writer")
        writer = _simulation_writer(path, spec, caps, options, clock)
        writers.append(writer)
        return writer

    results, backend, _, _ = run(tmp_path, writer_factory=factory)
    assert all(item.status == "failed" for item in results)
    assert all(writer.pending == 0 for writer in writers)
    assert backend.group_sessions[0].restored
    assert not any(event[1] == "start_scan" for event in backend.trace)


def test_camera_count_mismatch_discovered_at_checkpoint_invalidates_sibling(
    tmp_path, monkeypatch
):
    backend = SyntheticMultiViewBackend()
    original = backend.create_group_session

    def create(specs, capacity):
        session = original(specs, capacity)
        collect = session.collect_status

        def mismatch(stream, max_frames):
            status = collect(stream, max_frames)
            if stream.camera_id == "right" and status.camera_done:
                return replace(status, position_events=999)
            return status

        monkeypatch.setattr(session, "collect_status", mismatch)
        return session

    monkeypatch.setattr(backend, "create_group_session", create)
    results, _, _, _ = run(tmp_path, backend=backend)
    assert all(item.status == "failed" and not item.complete for item in results)


def test_stalled_clock_fails_with_bounded_cleanup(tmp_path, monkeypatch):
    backend = SyntheticMultiViewBackend()
    original = backend.clock.advance_to

    def stalled(target_ns):
        assert target_ns > backend.clock.now_ns

    monkeypatch.setattr(backend.clock, "advance_to", stalled)
    results, _, _, _ = run(tmp_path, backend=backend)
    assert all(item.status == "failed" for item in results)
    assert results[0].error is not None and "clock failed" in results[0].error
    monkeypatch.setattr(backend.clock, "advance_to", original)


@pytest.mark.parametrize(
    "method", ["prepare", "arm_camera", "arm_receiver", "is_ready"]
)
def test_partial_follower_preparation_attempts_all_cleanup_owners(tmp_path, method):
    base = SyntheticSweepConfig()
    backend = SyntheticMultiViewBackend(
        base, view_configs={"right": replace(base, fail_methods=(method,))}
    )
    results, backend, _, _ = run(tmp_path, backend=backend)
    assert all(item.status == "failed" for item in results)
    assert backend.group_sessions[0].restored
    assert not any(event[1] == "start_scan" for event in backend.trace)
    assert sum(event[1] == "restore_camera" for event in backend.trace) == 2


def test_retained_serpentine_groups_move_shared_stage_once_per_pass(tmp_path):
    baseline = grouped_plan(multi=True)
    plan = plan_slab(
        baseline.calibration, replace(baseline.request, traversal="serpentine")
    )
    backend = SyntheticMultiViewBackend(retain_stage_position=True)
    planned_dark_travel = 0.0
    previous_fast = 0.0
    groups = plan_sweep_groups(plan)
    for group_index in range(len(groups)):
        specs, caps, indices = members(plan, backend, group_index=group_index)
        paths = tuple(
            tmp_path / f"group-{group_index}" / spec.stream.camera_id for spec in specs
        )
        results = run_group_attempt(
            backend,
            specs,
            caps,
            paths,
            CoordinatorOptions(),
            _simulation_writer,
            sweep_indices=indices,
            total_sweeps=len(plan.sweeps),
        )
        assert all(item.complete for item in results)
        sweep = specs[0].sweep
        planned_dark_travel += abs(sweep.approach_um - previous_fast)
        previous_fast = sweep.departure_um
        assert backend.settings["fast_um"] == pytest.approx(previous_fast)
    summary = backend.stage_transition_summary()
    assert summary["retain_stage_position"] and summary["position_confirmed"]
    assert summary["prepared_passes"] == len(groups)
    assert summary["distance_um"]["fast"] == pytest.approx(planned_dark_travel)
    assert sum(event[1] == "start_scan" for event in backend.trace) == len(groups)
    assert sum(event[1] == "restore_stage" for event in backend.trace) == len(groups)


def test_cancel_during_row_correction_preserves_failed_stop(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    from navigate.model.physical_pair import PairSession

    backend = SyntheticMultiViewBackend()
    backend.physical_interleaved = True
    specs, caps, indices = members(grouped_plan(), backend)
    paths = tuple(tmp_path / spec.stream.camera_id for spec in specs)
    create = backend.create_group_session
    correcting = False

    def create_pair(group: tuple[SweepSpec, ...], capacity: int) -> Any:
        session = create(group, capacity)

        def bind(check: Callable[[], None]) -> None:
            def correction() -> None:
                nonlocal correcting
                correcting = True
                check()

            def finalize(*, success: bool) -> None:
                owner = SimpleNamespace(
                    inhibited=True,
                    stopped=True,
                    stage_restored=True,
                    natural=True,
                    motion=SimpleNamespace(restore_pair_row=correction),
                    evidence={},
                    stop_stage=Mock(side_effect=RuntimeError("stop failed")),
                    restore_stage=Mock(),
                )
                PairSession.finalize_position(owner, success=success)

            session.finalize_position = finalize

        session.set_cancel_check = bind
        return session

    backend.create_group_session = create_pair
    results = run_group_attempt(
        backend,
        specs,
        tuple(replace(c, simulation=False) for c in caps),
        paths,
        CoordinatorOptions(),
        _simulation_writer,
        sweep_indices=indices,
        physical_pair=True,
        cancelled=lambda: correcting,
    )
    for item, path in zip(results, paths):
        assert item.status == "cancelled" and not item.complete
        assert "stop failed" in item.cleanup_errors[0]
        assert (
            json.loads((path / "attempt_result.json").read_bytes())["status"]
            == "cancelled"
        )
