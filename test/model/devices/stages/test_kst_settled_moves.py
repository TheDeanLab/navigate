"""KST completion and Boolean movement contracts without the vendor SDK."""

from collections import deque
from typing import Any

import pytest

from navigate.model.devices.stage.thorlabs import KST101Stage


class EmulatedKST:
    """Record motion commands and return deterministic integer encoder units."""

    def __init__(self, readbacks: list[int]) -> None:
        self.readbacks = deque(readbacks)
        self.position = 0
        self.events: list[tuple[Any, ...]] = []

    def KST_SetAbsolutePosition(self, serial: str, position: int) -> None:
        self.events.append(("target", serial, position))

    def KST_MoveAbsolute(self, serial: str) -> None:
        self.events.append(("move", serial))

    def KST_GetCurrentPosition(self, serial: str) -> int:
        self.events.append(("read", serial))
        if self.readbacks:
            self.position = self.readbacks.popleft()
        return self.position

    def KST_MoveStop(self, serial: str) -> None:
        pass

    def KST_Close(self, serial: str) -> None:
        pass


def make_stage(readbacks: list[int]) -> tuple[KST101Stage, EmulatedKST]:
    """Create a KST focus stage with a nontrivial encoder conversion."""
    controller = EmulatedKST(readbacks)
    configuration = {
        "configuration": {
            "microscopes": {
                "scope": {
                    "stage": {
                        "hardware": {
                            "axes": ["f"],
                            "serial_number": "1234",
                            "device_units_per_mm": 34304,
                        },
                        "f_min": -100.0,
                        "f_max": 100.0,
                    }
                }
            }
        }
    }
    return KST101Stage("scope", controller, configuration), controller


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("position", [10.123, -10.123, 10.0])
def test_blocking_move_accepts_the_commanded_integer_target(
    monkeypatch: pytest.MonkeyPatch, combined: bool, position: float
) -> None:
    """Settling is measured against device units, including quantized targets."""
    target = int(position * 34304)
    stage, controller = make_stage([target - 5, target - 1, target])
    monkeypatch.setattr(
        "navigate.model.devices.stage.thorlabs.time.sleep", lambda _: None
    )

    if combined:
        succeeded = stage.move_absolute({"f_abs": position}, wait_until_done=True)
    else:
        succeeded = stage.move_axis_absolute("f", position, wait_until_done=True)

    assert succeeded is True
    assert controller.events == [
        ("target", "1234", target),
        ("move", "1234"),
        ("read", "1234"),
        ("read", "1234"),
        ("read", "1234"),
    ]


@pytest.mark.parametrize("combined", [False, True])
def test_blocking_move_returns_false_if_encoder_never_reaches_target(
    monkeypatch: pytest.MonkeyPatch, combined: bool
) -> None:
    """A timeout stays bounded and propagates through either movement method."""
    stage, controller = make_stage([0])
    monkeypatch.setattr(
        "navigate.model.devices.stage.thorlabs.time.sleep", lambda _: None
    )

    if combined:
        succeeded = stage.move_absolute({"f_abs": 10.0}, wait_until_done=True)
    else:
        succeeded = stage.move_axis_absolute("f", 10.0, wait_until_done=True)

    assert succeeded is False
    assert (
        controller.events
        == [
            ("target", "1234", 343040),
            ("move", "1234"),
        ]
        + [("read", "1234")] * 1000
    )


def test_nonblocking_combined_move_returns_bool_without_polling() -> None:
    """A submitted move succeeds without claiming a settled readback."""
    stage, controller = make_stage([])

    assert stage.move_absolute({"f_abs": 10.0}, wait_until_done=False) is True
    assert controller.events == [
        ("target", "1234", 343040),
        ("move", "1234"),
    ]


def test_combined_move_propagates_limit_rejection() -> None:
    """An invalid target is a Boolean failure without a hardware command."""
    stage, controller = make_stage([])

    assert stage.move_absolute({"f_abs": 101.0}, wait_until_done=True) is False
    assert controller.events == []
