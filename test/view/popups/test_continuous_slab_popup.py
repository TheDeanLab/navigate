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
    assert str(popup.inputs["settling_time_ms"].cget("state")) == "disabled"
    assert str(popup.inputs["timing_mode"].cget("state")) == "disabled"
    assert popup.buttons["use_current_position"].instate(["disabled"])
    popup.set_busy(False)
    assert str(popup.inputs["spacing_um"].cget("state")) == "normal"
    assert str(popup.inputs["timing_mode"].cget("state")) == "readonly"


def test_current_position_button_updates_reference_and_fits_calibration_tab(tk_root):
    from navigate.controller.sub_controllers.continuous_slab import (
        ContinuousSlabController,
    )
    from test.controller.sub_controllers.test_continuous_slab import make_controller
    from test.tools.test_slab_geometry import make_calibration

    calibration = make_calibration().to_dict()
    _, parent, _, _ = make_controller({"calibration": calibration})
    view = ContinuousSlabPopup(tk_root)
    controller = ContinuousSlabController(view, parent)
    try:
        button = view.buttons["use_current_position"]
        assert button.instate(["!disabled"])
        button.invoke()
        assert parent.execute.call_args.args[0] == "slab_reference"
        assert button.instate(["disabled"])
        assert view.buttons["preview"].instate(["disabled"])
        calibration["axes"][2]["reference_um"] = -23808
        controller.handle_status(
            dict(
                request_id=controller._request_id,
                operation="reference",
                status="calibration",
                calibration=calibration,
                microscope="",
            )
        )
        assert button.instate(["!disabled"])
        assert "reference -23808 µm" in view.calibration_summary.get()
        assert view.variables["height_mode"].get() == "auto"
        assert view.buttons["acquire"].instate(["disabled"])
        view.notebook.select(button.master)
        view.popup.geometry("1020x820")
        tk_root.update()
        for widget in button.master.winfo_children():
            assert widget.winfo_y() >= 0
            assert (
                widget.winfo_y() + widget.winfo_height() <= button.master.winfo_height()
            )
    finally:
        controller.close_popup()


def test_metadata_only_bigstitcher_control_is_opt_in_and_locks_with_acquisition(popup):
    assert popup.variables["create_bigstitcher_project"].get() == "no"
    widget = popup.inputs["create_bigstitcher_project"]
    assert "Create BigStitcher project" in str(widget.cget("text"))
    assert "Data" in [popup.notebook.tab(tab, "text") for tab in popup.notebook.tabs()]
    popup.set_busy(True)
    assert widget.instate(["disabled"])
    popup.set_busy(False)
    assert widget.instate(["!disabled"])


def test_real_tk_preferences_sampling_and_data_layout_survive_reopening(tk_root):
    import yaml
    from navigate.controller.sub_controllers.continuous_slab import (
        ContinuousSlabController,
    )
    from test.controller.sub_controllers.test_continuous_slab import (
        make_controller,
        nominal_optics,
    )
    from test.tools.test_slab_geometry import make_calibration

    tk_root.withdraw()
    calibration = make_calibration()
    _mock_controller, parent, _mock_view, _ = make_controller(
        {"calibration": calibration.to_dict()}, nominal_optics(calibration), "scope"
    )
    view = ContinuousSlabPopup(tk_root)
    controller = ContinuousSlabController(view, parent)
    parent.continuous_slab_controller = controller
    try:
        view.variables["spacing_mode"].set("mechanical")
        view.variables["spacing_um"].set("1.4")
        view.variables["x_min"].set("unfinished")
        view.variables["exposure_time_ms"].set("")
        assert view.variables["compress_pixels"].get() == "no"
        view.inputs["compress_pixels"].invoke()
        view.variables["create_bigstitcher_project"].set("yes")
        # Run the actual Tk timer, rather than invoking the callback directly.
        tk_root.after(220, tk_root.quit)
        tk_root.mainloop()
        assert "plane spacing 0.989949" in view.sampling_summary.get()
        view.optical_variables["angle_xz_deg"].set("150")
        tk_root.after(220, tk_root.quit)
        tk_root.mainloop()
        assert "plane spacing 0.7" in view.sampling_summary.get()
        view.popup.geometry("1020x820")
        for field in ("spacing_um", "x_min"):
            tab = view.inputs[field].master
            if field == "x_min":
                tab = tab.master
            view.notebook.select(tab)
            tk_root.update()
            widgets = list(tab.winfo_children())
            for widget in widgets:
                assert widget.winfo_y() + widget.winfo_height() <= tab.winfo_height()
        assert not controller.preview()
        parent.execute.assert_not_called()
        controller.close_popup()
        saved = yaml.safe_load(yaml.safe_dump(parent.configuration["experiment"]))
        parent.configuration["experiment"] = saved
        view = ContinuousSlabPopup(tk_root)
        controller = ContinuousSlabController(view, parent)
        parent.continuous_slab_controller = controller
        assert view.variables["create_bigstitcher_project"].get() == "yes"
        assert view.variables["compress_pixels"].get() == "yes"
        data_tab = view.inputs["create_bigstitcher_project"].master
        view.notebook.select(data_tab)
        view.popup.geometry("1020x820")
        tk_root.update()
        for widget in data_tab.winfo_children():
            assert widget.winfo_y() >= 0
            assert widget.winfo_y() + widget.winfo_height() <= data_tab.winfo_height()
        view.variables["create_bigstitcher_project"].set("no")
        controller.close_popup()
        view = ContinuousSlabPopup(tk_root)
        controller = ContinuousSlabController(view, parent)
        parent.continuous_slab_controller = controller
        assert view.variables["create_bigstitcher_project"].get() == "no"
        parent.execute.assert_not_called()
    finally:
        if not controller._closed:
            controller.close_popup()


@pytest.mark.parametrize("mode", ["auto", "list", "range"])
def test_height_mode_controls_only_relevant_inputs_and_preserves_values(popup, mode):
    values = {
        "height_positions_um": "-35500, -34000",
        "height_start_um": "-35500",
        "height_end_um": "-34000",
        "height_step_um": "375",
    }
    for name, value in values.items():
        popup.variables[name].set(value)

    # Exercise variable writes used both by the dropdown and saved settings.
    for selected in ("list", "range", "auto", mode):
        popup.variables["height_mode"].set(selected)
        for name, value in values.items():
            enabled = selected == ("list" if name == "height_positions_um" else "range")
            assert popup.inputs[name].instate(["!disabled" if enabled else "disabled"])
            assert int(popup.inputs[name].cget("takefocus")) == int(enabled)
            assert popup.variables[name].get() == value
        assert popup.inputs["focus_positions_um"].instate(["!disabled"])

    popup.set_busy(True)
    popup.variables["height_mode"].set(mode)
    assert all(popup.inputs[name].instate(["disabled"]) for name in values)
    assert popup.inputs["focus_positions_um"].instate(["disabled"])
    popup.set_busy(False)
    for name in values:
        enabled = mode == ("list" if name == "height_positions_um" else "range")
        assert popup.inputs[name].instate(["!disabled" if enabled else "disabled"])
        assert popup.variables[name].get() == values[name]
    assert popup.inputs["height_mode"].instate(["readonly", "!disabled"])
    assert popup.inputs["focus_positions_um"].instate(["!disabled"])


def test_disabled_height_style_is_dimmed_without_changing_other_entries(tk_root):
    from tkinter import ttk
    from navigate.view.theme import get_theme_color

    style = ttk.Style(tk_root)
    entry_map = style.map("TEntry")
    view = ContinuousSlabPopup(tk_root)
    try:
        for name in (
            "height_positions_um",
            "height_start_um",
            "height_end_um",
            "height_step_um",
        ):
            entry_style = view.inputs[name].cget("style")
            assert style.lookup(entry_style, "fieldbackground", ("disabled",)) == (
                get_theme_color("panel_bg")
            )
            assert style.lookup(entry_style, "foreground", ("disabled",)) == (
                get_theme_color("muted_text")
            )
        assert style.map("TEntry") == entry_map
    finally:
        view.popup.destroy()


def test_native_controls_are_opt_in_and_do_not_overlap_help(
    popup: ContinuousSlabPopup,
) -> None:
    assert popup.inputs["scan_execution"].cget("values") == (
        "Independent rows",
        "Native raster",
    )
    assert popup.variables["native_sync_confirmed"].get() == "no"
    scheduling = popup.inputs["scan_execution"].master
    help_labels = [
        w
        for w in scheduling.winfo_children()
        if w.winfo_class() == "TLabel" and "Native raster uses" in str(w.cget("text"))
    ]
    assert len(help_labels) == 1
    assert help_labels[0].grid_info()["row"] == 7
    assert popup.inputs["settling_time_ms"].grid_info()["row"] == 5
    popup.notebook.select(scheduling)
    # Windows needs window mapping/configure events, not just idle layout work,
    # before the selected notebook tab has its actual on-screen dimensions.
    popup.popup.update()
    assert scheduling.winfo_ismapped()
    entry = popup.inputs["settling_time_ms"]
    assert entry.winfo_y() + entry.winfo_height() < help_labels[0].winfo_y()
    assert (
        help_labels[0].winfo_y() + help_labels[0].winfo_height()
        <= scheduling.winfo_height()
    )
    popup.set_busy(True)
    assert str(popup.inputs["scan_execution"].cget("state")) == "disabled"
    assert str(popup.inputs["native_sync_confirmed"].cget("state")) == "disabled"


def test_preview_replaces_rows_without_leaking_old_sweep_items(popup):
    popup.show_sweeps([(0, 0, "left", "channel_1", 5, "0 → 4", "-2 → 6")])
    assert len(popup.sweeps.get_children()) == 1
    popup.show_sweeps([])
    assert popup.sweeps.get_children() == ()


def test_slab_table_inherits_readable_theme_without_changing_other_tables(tk_root):
    from tkinter import ttk
    from navigate.view.theme import get_theme_color

    style = ttk.Style(tk_root)
    previous_theme = style.theme_use()
    from uuid import uuid4

    test_theme = "slab-style-test-" + uuid4().hex
    style.theme_create(test_theme, parent=previous_theme)
    style.theme_use(test_theme)
    tree = style.configure("Treeview") or {}
    tree_map = style.map("Treeview")
    view = None
    try:
        style.configure("TFrame", background="#18212b")
        style.configure("TLabel", foreground="#e5edf5")
        view = ContinuousSlabPopup(tk_root)
        assert view.sweeps.cget("style") == "Slab.Treeview"
        assert style.lookup("Slab.Treeview", "background") == "#18212b"
        assert style.lookup("Slab.Treeview", "fieldbackground") == "#18212b"
        assert style.lookup("Slab.Treeview", "foreground") == "#e5edf5"
        assert style.lookup("Slab.Treeview.Heading", "foreground") == "#e5edf5"
        selected_bg = style.lookup("Slab.Treeview", "background", ("selected",))
        selected_fg = style.lookup("Slab.Treeview", "foreground", ("selected",))
        assert selected_bg == get_theme_color("accent")

        def luminance(color):
            values = [v / 65535 for v in tk_root.winfo_rgb(color)]
            linear = [
                v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
                for v in values
            ]
            return sum(v * w for v, w in zip(linear, (0.2126, 0.7152, 0.0722)))

        first, second = sorted((luminance(selected_bg), luminance(selected_fg)))
        assert (second + 0.05) / (first + 0.05) >= 4.5
        assert (style.configure("Treeview") or {}) == tree
        assert style.map("Treeview") == tree_map
    finally:
        if view is not None:
            view.popup.destroy()
        style.theme_use(previous_theme)


@pytest.mark.parametrize("mode", ["vectors", "angle_xz"])
def test_optical_mode_inputs_and_busy_lock(popup, mode):
    assert all(widget.instate(["disabled"]) for widget in popup.optical_inputs.values())
    popup.set_optical_available(True)
    assert "Optical geometry" in [
        popup.notebook.tab(tab, "text") for tab in popup.notebook.tabs()
    ]
    popup.optical_variables["mode"].set(mode)
    assert popup.optical_inputs["angle_xz_deg"].instate(
        ["!disabled" if mode == "angle_xz" else "disabled"]
    )
    assert popup.optical_inputs["row_vector_um"].instate(
        ["!disabled" if mode == "vectors" else "disabled"]
    )
    popup.set_busy(True)
    assert all(widget.instate(["disabled"]) for widget in popup.optical_inputs.values())
    assert popup.buttons["optical_preset"].instate(["disabled"])
    assert popup.buttons["open_neuroglancer"].instate(["disabled"])
    popup.set_busy(False)
    assert popup.optical_inputs["mode"].instate(["readonly", "!disabled"])
    assert popup.optical_inputs["center_um"].instate(["!disabled"])
    assert popup.optical_inputs["angle_xz_deg"].instate(
        ["!disabled" if mode == "angle_xz" else "disabled"]
    )


def test_pair_controls_and_contextual_help(popup, tk_root):
    from navigate.view.popups.slab_help import HELP

    assert set(popup.inputs) | set(popup.optical_inputs) <= set(HELP)
    popup.variables["path_mode"].set("Interleaved A + B")
    assert "Combined" in popup.rate_label.cget("text")
    popup.notebook.select(popup.inputs["path_mode"].master)
    tk_root.update()
    for key in ("path_mode", "frame_rate_hz", "spacing_um"):
        popup.inputs[key].event_generate("<FocusIn>")
        tk_root.update()
        assert popup.help_text.get() == HELP[key]
    popup.set_busy(True)
    popup.set_busy(False)
    for name in ("view_ids", "view_groups"):
        assert popup.inputs[name].instate(["disabled"])
    popup.variables["path_mode"].set("Default")
    assert "Requested" in popup.rate_label.cget("text")
    assert popup.inputs["view_ids"].instate(["!disabled"])
