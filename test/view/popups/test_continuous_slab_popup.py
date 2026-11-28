"""The slab setup exposes calibration, explicit intent, and separate travel preview."""

import pytest

from navigate.controller.sub_controllers.continuous_slab import DEFAULT_VALUES
from navigate.view.popups.continuous_slab_popup import ContinuousSlabPopup


@pytest.fixture
def popup(tk_root):
    view = ContinuousSlabPopup(tk_root)
    yield view
    view.popup.destroy()


def test_all_fields_and_calibration_choices_exist(popup):
    assert set(popup.variables) == set(DEFAULT_VALUES)
    assert popup.inputs["backend"].cget("values") == ("synthetic", "physical")
    assert popup.inputs["timing_mode"].cget("values") == ("encoder", "cyclic")
    assert popup.inputs["height_mode"].cget("values") == ("auto", "list", "range")
    assert not popup.inputs["fast_axis"].cget("values")
    assert "imaging" in popup.sweeps.cget("columns")
    assert "travel" in popup.sweeps.cget("columns")


def test_active_run_locks_entries_and_restores_readonly_choices(popup):
    popup.set_busy(True)
    assert str(popup.inputs["spacing_um"].cget("state")) == "disabled"
    assert str(popup.inputs["timing_mode"].cget("state")) == "disabled"
    popup.set_busy(False)
    assert str(popup.inputs["spacing_um"].cget("state")) == "normal"
    assert str(popup.inputs["timing_mode"].cget("state")) == "readonly"


def test_preview_replaces_rows_without_leaking_old_sweep_items(popup):
    popup.show_sweeps([(0, 0, "left", "channel_1", 5, "0 → 4", "-2 → 6")])
    assert len(popup.sweeps.get_children()) == 1
    popup.show_sweeps([])
    assert popup.sweeps.get_children() == ()
