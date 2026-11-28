"""KIM completion contracts against a simulated integer-position controller."""

from itertools import chain, repeat
from unittest.mock import Mock, call

import pytest

from navigate.model.devices.stage.thorlabs import KIM001Stage


def make_stage(readbacks: list[int]) -> tuple[KIM001Stage, Mock]:
    """Create a focus stage mapped to a nondefault KIM channel."""
    controller = Mock()
    controller.KIM_GetCurrentPosition.side_effect = chain(
        readbacks, repeat(readbacks[-1] if readbacks else 0)
    )
    configuration = {
        "configuration": {
            "microscopes": {
                "scope": {
                    "stage": {
                        "hardware": {
                            "axes": ["f"],
                            "axes_mapping": [3],
                            "serial_number": "1234",
                        },
                        "f_min": -100.0,
                        "f_max": 100.0,
                    }
                }
            }
        }
    }
    return KIM001Stage("scope", controller, configuration), controller


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("position", [10.75, -10.75, 10.0])
def test_blocking_move_compares_the_commanded_integer_target(
    monkeypatch: pytest.MonkeyPatch, combined: bool, position: float
) -> None:
    """Fractional targets settle when the mapped channel reaches its command."""
    target = int(position)
    stage, controller = make_stage([target - 2, target - 1, target])
    monkeypatch.setattr(
        "navigate.model.devices.stage.thorlabs.time.sleep", lambda _: None
    )

    if combined:
        succeeded = stage.move_absolute({"f_abs": position}, wait_until_done=True)
    else:
        succeeded = stage.move_axis_absolute("f", position, wait_until_done=True)

    assert succeeded is True
    controller.KIM_MoveAbsolute.assert_called_once_with("1234", 3, target)
    assert controller.KIM_GetCurrentPosition.call_args_list == [call("1234", 3)] * 3


@pytest.mark.parametrize("combined", [False, True])
def test_blocking_move_times_out_after_bounded_readbacks(
    monkeypatch: pytest.MonkeyPatch, combined: bool
) -> None:
    """A nonsettling stage remains a failure through both motion entry points."""
    stage, controller = make_stage([0])
    monkeypatch.setattr(
        "navigate.model.devices.stage.thorlabs.time.sleep", lambda _: None
    )

    if combined:
        succeeded = stage.move_absolute({"f_abs": 10.0}, wait_until_done=True)
    else:
        succeeded = stage.move_axis_absolute("f", 10.0, wait_until_done=True)

    assert succeeded is False
    controller.KIM_MoveAbsolute.assert_called_once_with("1234", 3, 10)
    assert controller.KIM_GetCurrentPosition.call_count == 10


def test_nonblocking_move_skips_readback() -> None:
    """Nonblocking calls preserve their existing command-submission behavior."""
    stage, controller = make_stage([])

    assert stage.move_axis_absolute("f", 10.75, wait_until_done=False) is True
    controller.KIM_MoveAbsolute.assert_called_once_with("1234", 3, 10)
    controller.KIM_GetCurrentPosition.assert_not_called()


def test_limit_rejection_does_not_command_or_poll() -> None:
    """Invalid stage targets still fail before touching the transport."""
    stage, controller = make_stage([])

    assert stage.move_absolute({"f_abs": 101.0}, wait_until_done=True) is False
    controller.KIM_MoveAbsolute.assert_not_called()
    controller.KIM_GetCurrentPosition.assert_not_called()
