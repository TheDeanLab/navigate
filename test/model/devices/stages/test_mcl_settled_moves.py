"""Blocking MCL movement contracts exercised without a vendor SDK or hardware."""

from collections import deque
from typing import Any

import pytest

from navigate.model.devices.stage.mcl import MCLStage


class EmulatedMCL:
    """Record mapped-axis commands and provide deterministic device readbacks."""

    MadlibError = RuntimeError

    def __init__(self, readbacks: list[float]) -> None:
        self.readbacks = deque(readbacks)
        self.position = 0.0
        self.events: list[tuple[Any, ...]] = []

    def MCL_SingleWriteN(self, position: float, axis: str, handle: int) -> None:
        self.events.append(("write", position, axis, handle))

    def MCL_SingleReadN(self, axis: str, handle: int) -> float:
        self.events.append(("read", axis, handle))
        if self.readbacks:
            self.position = self.readbacks.popleft()
        return self.position

    def MCL_ReleaseHandle(self, handle: int) -> None:
        pass


def make_stage(readbacks: list[float]) -> tuple[MCLStage, EmulatedMCL]:
    """Create a focus stage mapped to the controller's Z channel."""
    controller = EmulatedMCL(readbacks)
    configuration = {
        "configuration": {
            "microscopes": {
                "scope": {
                    "stage": {
                        "hardware": {"axes": ["f"], "axes_mapping": ["z"]},
                        "f_min": 0.0,
                        "f_max": 100.0,
                    }
                }
            }
        }
    }
    stage = MCLStage("scope", {"controller": controller, "handle": 17}, configuration)
    return stage, controller


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("readbacks", [[10.0], [0.0, 5.0, 9.995], [float("nan"), 10.0]])
def test_blocking_move_confirms_mapped_axis_before_success(
    monkeypatch: pytest.MonkeyPatch, combined: bool, readbacks: list[float]
) -> None:
    """Both stage entry points must read the mapped channel until it settles."""
    stage, controller = make_stage(readbacks)
    monkeypatch.setattr("navigate.model.devices.stage.mcl.time.sleep", lambda _: None)

    if combined:
        succeeded = stage.move_absolute({"f_abs": 10.0}, wait_until_done=True)
    else:
        succeeded = stage.move_axis_absolute("f", 10.0, wait_until_done=True)

    assert succeeded is True
    assert controller.events == [("write", 10.0, "z", 17)] + [("read", "z", 17)] * len(
        readbacks
    )


@pytest.mark.parametrize("readback", [0.0, float("nan")])
def test_blocking_move_times_out_without_reissuing_motion(
    monkeypatch: pytest.MonkeyPatch, readback: float
) -> None:
    """A missing or nonfinite settled readback must remain a bounded failure."""
    stage, controller = make_stage([readback])
    monkeypatch.setattr("navigate.model.devices.stage.mcl.time.sleep", lambda _: None)

    assert stage.move_axis_absolute("f", 10.0, wait_until_done=True) is False
    assert controller.events == [("write", 10.0, "z", 17)] + [("read", "z", 17)] * 10


def test_nonblocking_move_does_not_poll() -> None:
    """Callers opting out of settling receive command submission immediately."""
    stage, controller = make_stage([])

    assert stage.move_axis_absolute("f", 10.0, wait_until_done=False) is True
    assert controller.events == [("write", 10.0, "z", 17)]


def test_rejected_target_does_not_write_or_poll() -> None:
    """Stage limits still reject invalid motion before communicating."""
    stage, controller = make_stage([])

    assert stage.move_axis_absolute("f", 101.0, wait_until_done=True) is False
    assert controller.events == []
