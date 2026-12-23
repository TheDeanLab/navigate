"""Native eligibility and shared-controller staging without physical motion."""

from copy import deepcopy
from dataclasses import replace
from typing import Any, cast

import pytest

from navigate.model.devices.APIs.asi import native_raster
from navigate.model.devices.APIs.asi.asi_tiger_controller import (
    ASIException,
    TigerController,
)
from navigate.model.devices.APIs.asi.native_raster import (
    NativeRasterCandidate,
    NativeRasterProgram,
    compile_native_raster,
    native_raster_candidates,
    native_execution_groups,
    stage_native_raster,
)
from navigate.model.devices.APIs.asi.scan_protocol import ScanError, ScanProgram
from navigate.tools.slab_geometry import plan_slab, plan_sweep_groups
from test.model.devices.APIs.asi.test_asi_scan import ScanSerial, capabilities
from test.model.test_synthetic_slab_acquisition import make_slab


@pytest.mark.parametrize("rows, sizes", [(9, [5, 4]), (13, [7, 6]), (17, [6, 6, 5])])
def test_native_batches_partition_rows_without_singletons(rows, sizes):
    from navigate.tools.slab_geometry import Bounds3D

    source = make_slab()
    plan = plan_slab(
        source.calibration,
        replace(
            source.request,
            bounds=Bounds3D((0, -3 * rows, -1), (3, 3 * rows, 1)),
        ),
    )
    groups = native_execution_groups(plan)
    assert [len(group) for group in groups] == sizes
    assert tuple(i for group in groups for i in group) == tuple(range(rows))
    for group in groups:
        compiled = compile_native_raster(plan, tuple((i,) for i in group))
        assert compiled.line_sweep_ids == tuple((str(i),) for i in group)
    limited = native_execution_groups(plan, max_frames=plan.sweeps[0].frame_count * 3)
    assert all(2 <= len(group) <= 3 for group in limited)
    with pytest.raises(ValueError, match="singleton"):
        native_execution_groups(plan, max_rows=2)


def test_native_long_strip_uses_configured_frame_budget():
    from navigate.tools.slab_geometry import Bounds3D

    source = make_slab(multi=True)
    calibration = replace(
        source.calibration,
        axes=tuple(
            replace(axis, limits_um=(-400000, 400000))
            for axis in source.calibration.axes
        ),
    )
    plan = plan_slab(
        calibration,
        replace(
            source.request,
            bounds=Bounds3D((0, -5, -1), (300000, 5, 1)),
            focus_positions_um=(7,),
            spacing_um=1.4,
        ),
    )
    assert plan.sweeps[0].frame_count > 214000
    assert native_execution_groups(plan, max_frames=500000) == ((0, 1),)
    with pytest.raises(ValueError, match="two complete rows"):
        native_execution_groups(plan, max_frames=600)


def program(**changes: Any) -> NativeRasterProgram:
    return replace(
        NativeRasterProgram(
            ScanProgram(
                0.25, 0.75, 0.1, (-1, 2), encoder_divider=100, acceleration_ms=20
            ),
            (-0.1, 0.1),
            (-1, 1),
            (("0",), ("1",)),
            501,
            10_000_000,
        ),
        **changes,
    )


@pytest.fixture
def tiger():
    controller = TigerController("native-emulator", 115200)
    controller.serial = cast(Any, ScanSerial())
    controller.default_axes_sequence = ["X", "Y", "Z"]
    return controller


def axes(controller):
    return capabilities(controller, "X"), controller.discover_scan_capabilities(
        "Y", encoder_output="ENC_INT_2", encoder_axis="X"
    )


@pytest.mark.parametrize("traversal", ["unidirectional", "serpentine"])
@pytest.mark.parametrize("direction", [-1, 1])
def test_native_compiler_preserves_all_line_identity_and_direction(
    traversal, direction
):
    original = make_slab(multi=True, direction=direction)
    plan = plan_slab(
        original.calibration, replace(original.request, traversal=traversal)
    )
    candidates = native_raster_candidates(plan)
    assert len(candidates) == 2 and all(item.eligible for item in candidates)
    for candidate in candidates:
        native = candidate.program
        assert native is not None
        assert native.pattern == (
            "raster" if traversal == "unidirectional" else traversal
        )
        summary = candidate.to_dict()
        assert summary["eligible"] and not summary["physical_execution_enabled"]
        assert summary["line_count"] == 2
        for index, group in enumerate(candidate.line_groups):
            sweep = plan.sweeps[group[0]]
            assert native.line_endpoints_mm(index) == pytest.approx(
                (sweep.fast_start_um / 1000, sweep.fast_end_um / 1000)
            )
            assert native.slow_positions_mm[index] == sweep.slow_um / 1000
            assert native.line_sweep_ids[index] == (str(sweep.sweep_id),)


def test_row_interleaved_channels_are_not_silently_reordered_into_native_runs():
    original = make_slab(multi=True, channels=("green", "red"))
    plan = plan_slab(
        original.calibration, replace(original.request, sweep_order="row_channel_view")
    )
    assert all(not item.eligible for item in native_raster_candidates(plan))
    groups = plan_sweep_groups(plan)
    with pytest.raises(ValueError, match="consecutive"):
        compile_native_raster(plan, (groups[0], groups[2]))


@pytest.mark.parametrize("direction", [-1, 1])
def test_native_physical_start_requires_receivers_and_keeps_logical_endpoints(
    tiger, direction
):
    fast, slow = axes(tiger)
    tiger.serial.overrides["1SCANR F?"] = b":A F=501\r\n"
    logical = program()
    if direction < 0:
        logical = replace(
            logical, fast=replace(logical.fast, start_mm=0.75, stop_mm=0.25)
        )
    staged = stage_native_raster(tiger, fast, slow, logical, terminal_margin_mm=0.0005)
    assert staged.program.stop_mm == pytest.approx(
        logical.fast.stop_mm + direction * 0.0005
    )
    assert staged.program.expected_encoder_pulses == logical.frames_per_line
    assert staged.raster_program == logical
    with pytest.raises(ScanError, match="staged only"):
        staged.start(receivers_ready=False)
    staged.start(receivers_ready=True)
    assert tiger.serial.commands.count("1SCAN X=83") == 1
    staged.stop()
    staged.restore()
    assert not tiger._scan_sessions


def test_native_compiler_rejects_height_changes_and_duplicate_groups():
    plan = make_slab(multi=True)
    groups = plan_sweep_groups(plan)
    with pytest.raises(ValueError, match="common settings"):
        compile_native_raster(plan, groups)
    with pytest.raises(ValueError, match="duplicate"):
        compile_native_raster(plan, (groups[0], groups[0]))


@pytest.mark.parametrize(
    "changes",
    [
        {"slow_positions_mm": (0,)},
        {"slow_positions_mm": (0, 0)},
        {"slow_positions_mm": (0, 0.1, 0.21)},
        {"slow_positions_mm": (0, 1e-12)},
        {"slow_positions_mm": (0, 2)},
        {"slow_travel_limits_mm": (1, 0)},
        {"pattern": "bad"},
        {"frames_per_line": True},
        {"period_ns": 0},
        {"line_sweep_ids": (("same",), ("same",))},
        {"line_sweep_ids": ("ab", "cd")},
    ],
)
def test_native_program_rejects_ambiguous_or_unrepresentable_geometry(changes):
    with pytest.raises((TypeError, ValueError)):
        program(**changes)


@pytest.mark.parametrize("pattern", ["raster", "serpentine"])
def test_stage_native_settings_readback_ownership_and_full_restore(tiger, pattern):
    before = deepcopy(tiger.serial.settings)
    fast, slow = axes(tiger)
    staged = stage_native_raster(tiger, fast, slow, program(pattern=pattern))
    assert tiger.serial.settings["1", "SCAN"] == {
        "Y": 0,
        "Z": 1,
        "F": int(pattern == "serpentine"),
    }
    assert tiger.serial.settings["1", "SCANV"] == {
        "X": -0.1,
        "Y": 0.1,
        "Z": 2,
        "F": 0,
        "T": 0,
    }
    with pytest.raises(ScanError, match="staged only"):
        staged.start()
    assert "1SCAN X=83" not in tiger.serial.commands
    with pytest.raises(ASIException, match="active prepared"):
        tiger.send_command("MOVE Y=1")
    staged.restore()
    assert staged.closed and not tiger._scan_sessions
    assert tiger.serial.settings == before and tiger.serial.close_count == 0


def test_native_rounded_endpoints_prepare_start_and_restore(tiger) -> None:
    """Native slow endpoints use the same reporting tolerance before start."""
    tiger.serial.scan_endpoint_decimal_places = 5
    before = deepcopy(tiger.serial.settings)
    fast, slow = axes(tiger)
    start = -17.297868984687316
    staged = stage_native_raster(
        tiger,
        fast,
        slow,
        program(
            slow_positions_mm=(start, start + 0.2),
            slow_travel_limits_mm=(-30, 30),
        ),
    )
    staged.start(receivers_ready=True)
    assert "1SCAN X=83" in tiger.serial.commands
    staged.stop()
    staged.restore()
    assert tiger.serial.settings == before
    assert not tiger._scan_sessions


def test_stage_native_blocks_other_card_and_z_stage_before_mutation(tiger):
    fast, slow = capabilities(tiger, "Z"), capabilities(tiger, "Y")
    with pytest.raises(ScanError, match="same-card Tiger XY"):
        stage_native_raster(tiger, fast, slow, program())
    assert tiger.serial.mutations == []


@pytest.mark.parametrize(
    "fault", ["moving", "limits", "capabilities", "wiring", "frames"]
)
def test_stage_native_rejects_untrusted_slow_or_encoder_state_before_mutation(
    tiger, fault
):
    fast, slow = axes(tiger)
    requested = program()
    if fault == "moving":
        tiger.serial.overrides["RS Y?"] = b":A Y=B\r\n"
    elif fault == "limits":
        requested = program(slow_travel_limits_mm=(-0.1, 0.1))
    elif fault == "capabilities":
        slow = replace(slow, firmware_version="v3.44")
    elif fault == "wiring":
        fast = replace(fast, encoder_output=None)
    else:
        requested = program(frames_per_line=65535, period_ns=round(5e9 / 65534))
    with pytest.raises(ScanError):
        stage_native_raster(tiger, fast, slow, requested)
    assert tiger.serial.mutations == []


def test_native_configuration_failure_restores_original_single_scan_settings(tiger):
    before = deepcopy(tiger.serial.settings)
    tiger.serial.fail_once["1SCANV X=-0.1 Y=0.1 Z=2 F=0 T=0"] = b":N-1\r\n"
    fast, slow = axes(tiger)
    with pytest.raises(ScanError):
        stage_native_raster(tiger, fast, slow, program())
    assert tiger.serial.settings == before and not tiger._scan_sessions
    assert "1SCAN X=83" not in tiger.serial.commands


def test_native_failed_restore_retains_card_until_existing_retry_interface_succeeds(
    tiger,
):
    before = deepcopy(tiger.serial.settings)
    fast, slow = axes(tiger)
    staged = stage_native_raster(tiger, fast, slow, program())
    tiger.serial.fail_once["SPEED X=0.5"] = b":N-1\r\n"
    with pytest.raises(ScanError, match="restoration incomplete"):
        staged.restore()
    assert not staged.closed and tiger._scan_sessions["1"] is staged
    tiger.restore_scan("X")
    assert staged.closed and tiger.serial.settings == before


def test_native_handle_construction_failure_restores_the_existing_reserved_session(
    tiger, monkeypatch
):
    before = deepcopy(tiger.serial.settings)
    fast, slow = axes(tiger)

    def fail(*args):
        raise RuntimeError("allocation failed")

    monkeypatch.setattr(native_raster, "StagedNativeRaster", fail)
    with pytest.raises(RuntimeError, match="allocation"):
        stage_native_raster(tiger, fast, slow, program())
    assert tiger.serial.settings == before and not tiger._scan_sessions


def test_same_card_cannot_claim_encoder_wiring_on_two_axes(tiger):
    with pytest.raises(ScanError, match="wiring declarations"):
        stage_native_raster(
            tiger, capabilities(tiger, "X"), capabilities(tiger, "Y"), program()
        )
    assert tiger.serial.mutations == []


def test_preview_is_bounded_and_explicitly_geometry_only():
    candidate = NativeRasterCandidate(
        tuple((index,) for index in range(100)), None, "not qualified"
    )
    summary = candidate.to_dict()
    assert len(summary["line_groups"]) == 32
    assert summary["line_count"] == 100 and summary["omitted_lines"] == 68
    assert not summary["eligible"] and not summary["physical_execution_enabled"]


def test_explicit_multiview_native_lines_preserve_each_original_sweep_identity():
    original = make_slab(multi=True)
    second = replace(original.calibration.views[0], view_id="right")
    plan = plan_slab(
        replace(original.calibration, views=(*original.calibration.views, second)),
        replace(
            original.request, spacing_view="left", view_groups=(("left", "right"),)
        ),
    )
    candidates = native_raster_candidates(plan)
    assert all(item.eligible for item in candidates)
    for candidate in candidates:
        assert candidate.program is not None
        assert all(len(group) == 2 for group in candidate.program.line_sweep_ids)
        assert candidate.program.line_sweep_ids == tuple(
            tuple(str(plan.sweeps[index].sweep_id) for index in group)
            for group in candidate.line_groups
        )


@pytest.mark.parametrize("entry", ["compile", "candidates"])
def test_native_entrypoints_reject_modified_immutable_geometry(entry):
    plan = make_slab(multi=True)
    changed = replace(
        plan, sweeps=(replace(plan.sweeps[0], sweep_id=999), *plan.sweeps[1:])
    )
    with pytest.raises(ValueError, match="frozen calibrated geometry"):
        if entry == "compile":
            compile_native_raster(changed, ((0,), (1,)))
        else:
            native_raster_candidates(changed)


def test_native_preview_validates_and_groups_once_for_many_singleton_candidates(
    monkeypatch,
):
    original = make_slab(multi=True, channels=("green", "red"))
    plan = plan_slab(
        original.calibration, replace(original.request, sweep_order="row_channel_view")
    )
    counts = {"plan": 0, "groups": 0}
    original_plan, original_groups = (
        native_raster.plan_slab,
        native_raster.plan_sweep_groups,
    )

    def checked_plan(*args, **kwargs):
        counts["plan"] += 1
        return original_plan(*args, **kwargs)

    def checked_groups(*args):
        counts["groups"] += 1
        return original_groups(*args)

    monkeypatch.setattr(native_raster, "plan_slab", checked_plan)
    monkeypatch.setattr(native_raster, "plan_sweep_groups", checked_groups)
    assert len(native_raster_candidates(plan)) == 8
    assert counts == {"plan": 1, "groups": 1}


@pytest.mark.parametrize(
    "changes", [{"frames_per_line": 500}, {"period_ns": 10_000_001}]
)
def test_native_period_must_match_geometry_and_speed(changes):
    with pytest.raises(ValueError, match="frame period"):
        program(**changes)


def test_native_period_allows_only_integer_nanosecond_rounding():
    requested = program(
        frames_per_line=4,
        period_ns=333_333_333,
        fast=replace(program().fast, speed_mm_s=0.5),
    )
    assert requested.period_ns == 333_333_333


def test_native_compiler_rejects_unrepresentable_period_without_clamping():
    original = make_slab(multi=True)
    plan = plan_slab(original.calibration, replace(original.request, frame_rate_hz=2e9))
    candidates = native_raster_candidates(plan)
    assert candidates and all(not item.eligible for item in candidates)
    assert all("not representable" in str(item.reason) for item in candidates)
    with pytest.raises(ValueError, match="not representable"):
        compile_native_raster(plan, plan_sweep_groups(plan)[:2])


@pytest.mark.parametrize("persistent", [False, True])
def test_native_endpoint_retry_still_requires_exact_readback(tiger, persistent):
    """A one-increment-per-row round-trip error is retried, never accepted."""
    respond = tiger.serial.respond
    writes = []

    def rounded_scanv(command):
        reply = respond(command)
        if command.startswith("1SCANV X=-0.1 Y=0.1 Z=2"):
            writes.append(command)
            if persistent or len(writes) == 1:
                tiger.serial.settings["1", "SCANV"]["Y"] -= 0.00001
        return reply

    tiger.serial.respond = rounded_scanv
    fast, slow = axes(tiger)
    if persistent:
        with pytest.raises(ScanError, match="readback mismatch"):
            stage_native_raster(tiger, fast, slow, program())
        assert not tiger._scan_sessions
    else:
        staged = stage_native_raster(tiger, fast, slow, program())
        assert tiger.serial.settings["1", "SCANV"]["Y"] == 0.1
        staged.restore()
    assert len(writes) == 2
    assert "1SCAN X=83" not in tiger.serial.commands


@pytest.mark.parametrize("field,error", [("Y", 0.00002), ("Z", 1), ("F", 1)])
def test_native_endpoint_retry_rejects_other_or_large_errors(tiger, field, error):
    respond = tiger.serial.respond
    writes = []

    def changed_scanv(command):
        reply = respond(command)
        if command.startswith("1SCANV X=-0.1 Y=0.1 Z=2"):
            writes.append(command)
            tiger.serial.settings["1", "SCANV"][field] -= error
        return reply

    tiger.serial.respond = changed_scanv
    fast, slow = axes(tiger)
    with pytest.raises(ScanError, match="readback mismatch"):
        stage_native_raster(tiger, fast, slow, program())
    assert len(writes) == 1
    assert "1SCAN X=83" not in tiger.serial.commands
    assert not tiger._scan_sessions


def test_native_restoration_retries_line_increment_rounding(tiger):
    before = deepcopy(tiger.serial.settings)
    fast, slow = axes(tiger)
    staged = stage_native_raster(tiger, fast, slow, program())
    respond = tiger.serial.respond
    writes = []

    def rounded_restore(command):
        reply = respond(command)
        if command.startswith("1SCANV X=0 Y=1 Z=3"):
            writes.append(command)
            if len(writes) == 1:
                tiger.serial.settings["1", "SCANV"]["Y"] -= 0.00002
        return reply

    tiger.serial.respond = rounded_restore
    staged.restore()
    assert len(writes) == 2
    assert tiger.serial.settings == before
    assert staged.closed and not tiger._scan_sessions


@pytest.mark.parametrize("persistent", [False, True])
def test_native_restore_single_row_rechecks_outgoing_rounding(
    tiger, persistent: bool
) -> None:
    tiger.serial.settings["1", "SCANV"]["Z"] = 1
    before = deepcopy(tiger.serial.settings)
    fast, slow = axes(tiger)
    staged = stage_native_raster(tiger, fast, slow, program())
    respond = tiger.serial.respond
    writes = []

    def rounded(command: str) -> str:
        reply = respond(command)
        if command.startswith("1SCANV X=0 Y=1 Z=1"):
            writes.append(command)
            if persistent or len(writes) == 1:
                tiger.serial.settings["1", "SCANV"]["Y"] -= 0.00001
        return reply

    tiger.serial.respond = rounded
    if persistent:
        with pytest.raises(ScanError, match="readback mismatch"):
            staged.restore()
        assert not staged.closed
        tiger.serial.respond = respond
    staged.restore()
    assert len(writes) == 2 and tiger.serial.settings == before
