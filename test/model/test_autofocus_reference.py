"""Autofocus origins retain the channel and completed calibration they describe."""

from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from navigate.controller.autofocus_calibration import AutofocusCalibrationController
from navigate.model.autofocus_reference import (
    AutofocusStageReference,
    record_autofocus_calibration,
    resolve_autofocus_focus,
)


@pytest.fixture
def reference_scope():
    channels = {
        "channel_1": {"is_selected": True, "defocus": 0.0},
        "channel_2": {"is_selected": True, "defocus": 3.0},
        "channel_3": {"is_selected": False, "defocus": -2.0},
    }
    scope = SimpleNamespace(
        microscope_name="scope",
        autofocus_stage_reference=AutofocusStageReference(
            "scope", "f", "channel_2", 103.0
        ),
    )
    return scope, channels


def test_origin_uses_autofocused_channel_even_when_it_is_deselected(reference_scope):
    scope, channels = reference_scope
    channels["channel_2"]["is_selected"] = False

    assert resolve_autofocus_focus(scope, "f", 103.0, channels) == 100.0
    assert channels["channel_2"]["defocus"] == 3.0


def test_origin_retains_readback_quantization_and_nonzero_first_channel(
    reference_scope,
):
    scope, channels = reference_scope
    channels["channel_1"]["defocus"] = 1.5

    assert resolve_autofocus_focus(scope, "f", 103.2, channels) == pytest.approx(101.7)


@pytest.mark.parametrize(
    "scope_name,axis,position",
    [("another", "f", 103.0), ("scope", "x", 103.0), ("scope", "f", 104.0)],
)
def test_reference_does_not_reanchor_another_scope_axis_or_position(
    reference_scope, scope_name, axis, position
):
    scope, channels = reference_scope
    scope.microscope_name = scope_name

    assert resolve_autofocus_focus(scope, axis, position, channels) == position


def test_reference_is_immutable_and_requires_its_channel(reference_scope):
    scope, channels = reference_scope
    with pytest.raises(FrozenInstanceError):
        scope.autofocus_stage_reference.channel = "channel_1"
    del channels["channel_2"]
    with pytest.raises(ValueError, match="no longer configured"):
        resolve_autofocus_focus(scope, "f", 103.0, channels)


def test_calibration_is_ready_before_delayed_controller_events(reference_scope):
    scope, channels = reference_scope
    for channel in channels.values():
        channel["defocus"] = 0.0
    parent = SimpleNamespace(
        configuration={"experiment": {"MicroscopeState": {"channels": channels}}},
        event_listeners={},
    )
    controller = AutofocusCalibrationController(parent)
    capture = AutofocusStageReference("scope", "f", "channel_1", 100.0)
    record_autofocus_calibration(scope, capture, "capture_reference", channels)
    for channel, focus in [("channel_2", 103.0), ("channel_3", 98.0)]:
        result = AutofocusStageReference("scope", "f", channel, focus)
        record_autofocus_calibration(scope, result, "populate_defocus", channels)
    scope.autofocus_stage_reference = result

    # Stack planning can use the complete calibration before the GUI drains events.
    assert [channel["defocus"] for channel in channels.values()] == [0, 3, -2]
    assert resolve_autofocus_focus(scope, "f", 98.0, channels) == 100.0

    # Later GUI events must not overwrite intentional edits or newer calibration.
    channels["channel_1"]["defocus"] = 1.0
    channels["channel_2"]["defocus"] = 4.0
    controller.handle_autofocus_complete(
        {
            "channel": "channel_1",
            "focus_position": 100,
            "calibration_action": "capture_reference",
            "calibration_applied": True,
        }
    )
    controller.handle_autofocus_complete(
        {
            "channel": "channel_2",
            "focus_position": 103,
            "calibration_action": "populate_defocus",
            "calibration_applied": True,
        }
    )
    assert [channel["defocus"] for channel in channels.values()] == [1, 4, -2]
    assert resolve_autofocus_focus(scope, "f", 98.0, channels) == 101.0


def test_populate_rejects_a_reference_from_another_axis(reference_scope):
    scope, channels = reference_scope
    record_autofocus_calibration(
        scope,
        AutofocusStageReference("scope", "f", "channel_1", 100),
        "capture_reference",
        channels,
    )
    with pytest.raises(ValueError, match="this microscope and axis"):
        record_autofocus_calibration(
            scope,
            AutofocusStageReference("scope", "x", "channel_2", 103),
            "populate_defocus",
            channels,
        )


def test_invalid_calibration_does_not_partially_rebase_channels(reference_scope):
    scope, channels = reference_scope
    channels["channel_1"]["defocus"] = 1.5
    channels["channel_3"]["defocus"] = float("nan")

    with pytest.raises(ValueError, match="finite"):
        record_autofocus_calibration(
            scope,
            AutofocusStageReference("scope", "f", "channel_1", 100),
            "capture_reference",
            channels,
        )
    assert channels["channel_1"]["defocus"] == 1.5
    assert channels["channel_2"]["defocus"] == 3.0


def test_microscope_switch_discards_both_scopes_previous_origins(reference_scope):
    from navigate.model.model import Model

    scope, _ = reference_scope
    other = SimpleNamespace(
        microscope_name="other",
        autofocus_stage_reference=AutofocusStageReference(
            "other", "f", "channel_1", 50
        ),
    )
    model = SimpleNamespace(
        active_microscope=scope,
        active_microscope_name="scope",
        microscopes={"scope": scope, "other": other},
        configuration={"experiment": {"MicroscopeState": {"microscope_name": "other"}}},
    )
    Model.get_active_microscope(model)

    assert model.active_microscope is other
    assert scope.autofocus_stage_reference is None
    assert other.autofocus_stage_reference is None
