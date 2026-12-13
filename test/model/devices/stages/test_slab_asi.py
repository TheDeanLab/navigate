"""ASI height travel boundaries, without connecting to physical devices."""

import pytest

from navigate.model.devices.stage.slab_asi import _height_travel_window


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
