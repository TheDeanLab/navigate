"""Guard the legacy KST entry point without loading a Kinesis installation."""

import ctypes
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest

from navigate.model.devices.APIs import thorlabs


@pytest.mark.parametrize("params", [(120,), (120, 100)])
def test_kst_legacy_write_rejects_unconfirmed_idle_status(
    monkeypatch: pytest.MonkeyPatch, params: tuple[int, ...]
) -> None:
    """A recent packet and a cached idle bit cannot authorize either write."""
    dll = Mock()
    monkeypatch.setattr(ctypes, "WinDLL", lambda path: dll, raising=False)
    api = runpy.run_path(
        str(Path(thorlabs.__file__).with_name("kcube_steppermotor.py"))
    )
    dll.SCC_TimeSinceLastMsgReceived.return_value = True
    dll.SCC_GetStatusBits.return_value = 0
    with pytest.raises(NotImplementedError, match="idle status"):
        api["KST_SetVelocityParams"]("123", *params)
    dll.SCC_TimeSinceLastMsgReceived.assert_not_called()
    dll.SCC_SetVelParams.assert_not_called()
