"""ASI physical preflight boundaries, without connecting to physical devices."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.devices.APIs.asi.native_raster import native_execution_groups
from navigate.model.devices.stage.slab_asi import (
    ASISlabStageAdapter,
    _height_travel_window,
)
from navigate.tools.slab_calibration import AxisRoles
from navigate.tools.slab_geometry import Bounds3D, plan_slab
from test.model.slab_instrument_helpers import instrument
from test.model.test_synthetic_slab_acquisition import make_slab


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize(
    "frames, native, accepted",
    [(65534, True, True), (65535, True, False), (65535, False, True)],
)
def test_native_firmware_row_limit_precedes_hardware_preparation(
    direction, frames, native, accepted
):
    source = make_slab(direction=direction)
    plan = plan_slab(
        replace(
            source.calibration,
            axes=tuple(
                replace(axis, limits_um=(-200000, 200000))
                for axis in source.calibration.axes
            ),
            roles=AxisRoles("travel", "across", "vertical"),
            encoder_step_um=0.01,
        ),
        replace(
            source.request,
            bounds=Bounds3D((1000, -5, -1), (1000 + (frames - 1) * 1.4, 5, 1)),
            spacing_um=1.4,
            overscan_um=0,
            focus_positions_um=(),
        ),
    )
    assert [sweep.frame_count for sweep in plan.sweeps] == [frames, frames]
    # Longer strips remain valid geometry; the controller-specific restriction
    # belongs to physical preflight, not the planner or batch frame budget.
    assert native_execution_groups(plan, max_frames=200000) == ((0, 1),)

    profile = instrument().to_dict()
    profile["stage"]["axes"] = {
        "fast": "travel",
        "slow": "across",
        "height": "vertical",
    }
    profile["motion"]["max_frames"] = 200000
    tiger = MagicMock()
    tiger._physical_sweep_owner = None
    tiger._scan_sessions = {}
    tiger.default_axes_sequence = ["X", "Y", "Z"]
    tiger.discover_scan_capabilities.return_value = SimpleNamespace(
        card_address="1", encoder_counts_per_mm=100000, axis_type="x"
    )
    tiger.get_axis_position_um.return_value = 0

    def exchange(command: str, **kwargs: object) -> str:
        if command.startswith("RS "):
            return ":A N"
        if command.startswith("INFO "):
            return "enc_backlash: 0\nenc_overshoot: 0"
        return f":A {command.split()[1][0]}=0"

    tiger._scan_exchange.side_effect = exchange
    adapter = ASISlabStageAdapter(
        stage=SimpleNamespace(
            asi_controller=tiger,
            axes_mapping={"travel": "X", "across": "Y", "vertical": "Z"},
        ),
        profile=SlabInstrument.from_dict(profile),
        controller_exclusive=True,
    )
    if accepted:
        adapter.preflight(plan, native=native)
        assert adapter.plan is plan
    else:
        with pytest.raises(
            ValueError,
            match="ASI native row 0 requires 65535 frames;.*limit is 65534",
        ):
            adapter.preflight(plan, native=native)
        assert adapter.plan is None
        assert tiger.mock_calls == []
        with pytest.raises(RuntimeError, match="Preflight stage"):
            adapter.create_session((), {})
    tiger.move_axis.assert_not_called()
    tiger._scan_ack.assert_not_called()
    tiger.prepare_scan.assert_not_called()


@pytest.mark.parametrize(
    "current", [-35500.5, -35500.1, -35500, -34750, -34000, -33999.9, -33999.5]
)
def test_height_readback_tolerance_preserves_full_planned_span(current):
    targets = [-35500, -35125, -34750, -34375, -34000]
    lower, upper = _height_travel_window(targets, current, 1501, "Height")
    assert (lower, upper) == (-35500.5, -33999.5)
    assert lower <= current <= upper
    assert upper - lower <= 1501


@pytest.mark.parametrize("current", [-35500.5001, -33999.4999])
def test_readback_outside_tolerance_reports_actual_span_and_allowance(current):
    with pytest.raises(ValueError) as error:
        _height_travel_window([-35500, -34000], current, 1501, "Height")
    message = str(error.value)
    assert "planned span 1500 µm" in message
    assert "span including current readback 1500.5001 µm" in message
    assert "configured travel allowance 1500 µm" in message
    assert "window 1501 µm, readback tolerance ±0.5 µm" in message
    assert f"current readback {current:.9g} µm" in message
    assert "2 mm maximum" not in message


def test_readback_tolerance_does_not_expand_planned_height_allowance():
    with pytest.raises(ValueError, match="planned span 1500.1 µm"):
        _height_travel_window([-35500, -33999.9], -34750, 1501, "Height")


@pytest.mark.parametrize("current", [-35500.5, -33999.5])
def test_initial_approach_window_includes_readback_but_stays_bounded(current):
    lower, upper = _height_travel_window([-34750], current, 751, "Height")
    assert lower <= current <= upper
    assert lower <= -34750.5 and upper >= -34749.5
    assert upper - lower <= 751


def test_initial_readback_keeps_positioning_margin_when_space_permits():
    assert _height_travel_window([0, 30], 100, 1501, "Height") == (-0.5, 100.5)


@pytest.mark.parametrize("current", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_readback_fails_closed(current):
    with pytest.raises(ValueError, match="finite targets and current readback"):
        _height_travel_window([-35500, -34000], current, 1501, "Height")


@pytest.mark.parametrize("targets", [[], [float("nan")], [float("inf")]])
def test_missing_or_nonfinite_height_targets_fail_closed(targets):
    with pytest.raises(ValueError, match="finite targets and current readback"):
        _height_travel_window(targets, -34000, 1501, "Height")
