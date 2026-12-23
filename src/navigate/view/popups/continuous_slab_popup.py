# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Separate setup and preview surface for calibrated continuous slab acquisition."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any

from navigate.view.custom_widgets.popup import PopUp
from navigate.view.theme import get_theme_color
from navigate.view.popups.slab_help import HELP


class ContinuousSlabPopup:
    """Build Tk controls; planning, files, and hardware belong to the model worker."""

    def __init__(self, root: tk.Tk) -> None:
        self.popup = PopUp(
            root,
            name="Continuous Slab",
            size="1020x820+120+80",
            top=False,
            transient=False,
        )
        self.popup.resizable(True, True)
        self.variables: dict[str, tk.StringVar] = {}
        self.inputs: dict[str, ttk.Entry] = {}
        self.buttons: dict[str, ttk.Button] = {}
        self._choice_fields: set[str] = set()
        self._busy = False
        self.optical_variables: dict[str, tk.StringVar] = {}
        self.optical_inputs: dict[str, ttk.Entry] = {}
        self._optical_choices: set[str] = set()
        self._optical_available = False
        frame = self.popup.get_frame()
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)

        ttk.Label(
            frame,
            text="Simulation or configured encoder acquisition: "
            "scope-only output. Physical acquisition requires verified readiness.",
            wraplength=850,
        ).grid(row=0, column=0, sticky="w", padx=12, pady=8)
        self.notebook = ttk.Notebook(frame)
        self.notebook.grid(row=1, column=0, sticky="nsew", padx=12)
        tabs = {}
        for title in (
            "Calibration",
            "Optical geometry",
            "Volume and heights",
            "Acquisition",
            "Scheduling",
            "Data",
            "Preview",
            "Readiness",
        ):
            tab = ttk.Frame(self.notebook, padding=12)
            tab.columnconfigure(1, weight=1)
            self.notebook.add(tab, text=title)
            tabs[title] = tab

        calibration = tabs["Calibration"]
        self._field(calibration, 0, "calibration_path", "Calibration JSON")
        self.buttons["browse_calibration"] = ttk.Button(calibration, text="Browse…")
        self.buttons["browse_calibration"].grid(row=0, column=2, padx=6)
        self.buttons["load_calibration"] = ttk.Button(calibration, text="Load")
        self.buttons["load_calibration"].grid(row=0, column=3, padx=6)
        ttk.Label(
            calibration,
            text="Load measured axes and views, choose their roles, then Preview.",
            wraplength=780,
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=8)
        for row, role in enumerate(("fast", "slow", "height", "focus"), 2):
            self._field(calibration, row, role + "_axis", role.title() + " axis", ())
        self.calibration_summary = tk.StringVar(
            master=frame, value="No calibration loaded."
        )
        ttk.Label(
            calibration, textvariable=self.calibration_summary, wraplength=800
        ).grid(row=6, column=0, columnspan=4, sticky="nw", pady=12)
        self.buttons["use_current_position"] = ttk.Button(
            calibration, text="Use current stage position"
        )
        self.buttons["use_current_position"].grid(
            row=7, column=0, columnspan=2, sticky="w", pady=4
        )
        ttk.Label(
            calibration,
            text="Capture the current stage coordinates as the specimen reference. "
            "Uses automatic heights and the captured focus reference. Preview again before acquiring.",
            wraplength=800,
        ).grid(row=8, column=0, columnspan=4, sticky="w", pady=4)

        optical_host = tabs["Optical geometry"]
        optical_host.columnconfigure(0, weight=1)
        optical_host.columnconfigure(1, weight=0)
        optical_host.rowconfigure(0, weight=1)
        self.optical_canvas = tk.Canvas(
            optical_host,
            highlightthickness=0,
            background=get_theme_color("panel_bg"),
        )
        self.optical_canvas.grid(row=0, column=0, sticky="nsew")
        optical_scrollbar = ttk.Scrollbar(
            optical_host, orient="vertical", command=self.optical_canvas.yview
        )
        optical_scrollbar.grid(row=0, column=1, sticky="ns")
        optical_horizontal = ttk.Scrollbar(
            optical_host, orient="horizontal", command=self.optical_canvas.xview
        )
        optical_horizontal.grid(row=1, column=0, sticky="ew")
        self.optical_canvas.configure(
            yscrollcommand=optical_scrollbar.set,
            xscrollcommand=optical_horizontal.set,
        )
        optical = ttk.Frame(self.optical_canvas)
        optical_window = self.optical_canvas.create_window(
            (0, 0), window=optical, anchor="nw"
        )
        optical.bind(
            "<Configure>",
            lambda event: self.optical_canvas.configure(
                scrollregion=self.optical_canvas.bbox("all")
            ),
        )
        self.optical_canvas.bind(
            "<Configure>",
            lambda event: self.optical_canvas.itemconfigure(
                optical_window, width=max(event.width, optical.winfo_reqwidth())
            ),
        )
        optical.columnconfigure(0, weight=1)
        optical.columnconfigure(1, weight=1)
        ttk.Label(
            optical,
            text="Camera orientation in specimen XYZ. Angles run from +X toward +Z; "
            "stage command signs remain in Calibration. Imported vectors are preserved.",
            wraplength=920,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        optical_left, optical_right = ttk.Frame(optical), ttk.Frame(optical)
        optical_left.grid(row=1, column=0, sticky="nsew", padx=(0, 14))
        optical_right.grid(row=1, column=1, sticky="nsew")
        for panel in (optical_left, optical_right):
            panel.columnconfigure(1, weight=1)
        optical_fields = (
            ("view_id", "Acquisition view", ()),
            ("mode", "Geometry entry", ("vectors", "angle_xz")),
            ("angle_xz_deg", "Row angle in XZ (°)", None),
            ("camera_roll_deg", "Camera roll (°)", None),
            ("row_sign", "Increasing row direction", ("+1", "-1")),
            ("column_sign", "Increasing column direction", ("+1", "-1")),
            ("row_pixel_size_um", "Row pixel size (µm)", None),
            ("column_pixel_size_um", "Column pixel size (µm)", None),
            ("illumination_arm", "Illumination arm", None),
            ("detection_arm", "Detection arm", None),
        )
        for row, (name, label, choices) in enumerate(optical_fields):
            self._optical_field(optical_left, row, name, label, choices)
        for row, (name, label) in enumerate(
            (
                ("camera_identity", "Camera identity"),
                ("row_vector_um", "Row vector XYZ (µm/pixel)"),
                ("column_vector_um", "Column vector XYZ (µm/pixel)"),
                ("center_um", "View center XYZ (µm)"),
            )
        ):
            self._optical_field(optical_right, row, name, label)
        self.optical_summary = tk.StringVar(
            master=frame, value="Load a calibration first."
        )
        ttk.Label(
            optical_right,
            textvariable=self.optical_summary,
            wraplength=410,
        ).grid(row=4, column=0, columnspan=2, sticky="nw", pady=12)
        optical_actions = ttk.Frame(optical)
        optical_actions.grid(row=2, column=0, columnspan=2, sticky="ew", pady=12)
        for column, (name, label) in enumerate(
            (
                ("optical_preset", "Load microscope preset"),
                ("optical_apply", "Apply view"),
                ("optical_load", "Load optical JSON…"),
                ("optical_save", "Save optical JSON…"),
            )
        ):
            self.buttons[name] = ttk.Button(optical_actions, text=label)
            self.buttons[name].grid(row=0, column=column, padx=(0, 8))
        ttk.Label(
            optical,
            text="The microscope preset restores this view's configured optics; "
            "loading a specimen keeps those optics. Angle mode derives the pixel vectors. "
            "Vector mode preserves measured orientation. Edits invalidate prior "
            "qualification and the slab preview. Load a measured optical JSON to "
            "retain its evidence and residuals.",
            wraplength=920,
        ).grid(row=3, column=0, columnspan=2, sticky="w")
        self.optical_variables["mode"].trace_add("write", self._update_optical_controls)
        self._update_optical_controls()
        self.sampling_summary = tk.StringVar(
            master=frame, value="Load a calibration to see physical sampling."
        )
        self.sampling_details = tk.StringVar(master=frame, value="")
        ttk.Label(optical, textvariable=self.sampling_summary, wraplength=920).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(12, 0)
        )
        ttk.Label(optical, textvariable=self.sampling_details, wraplength=920).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(6, 12)
        )

        volume = tabs["Volume and heights"]
        left, right = ttk.Frame(volume), ttk.Frame(volume)
        left.grid(row=0, column=0, sticky="nw", padx=(0, 18))
        right.grid(row=0, column=1, sticky="nw")
        ttk.Label(left, text="Specimen bounds (not motor coordinates)").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 8)
        )
        for index, axis in enumerate("xyz"):
            for offset, end in enumerate(("min", "max")):
                self._field(
                    left,
                    1 + index * 2 + offset,
                    f"{axis}_{end}",
                    f"Specimen {axis.upper()} {end} (µm)",
                )
        self._field(left, 7, "slow_overlap_percent", "Minimum row overlap (%)")
        self._field(left, 8, "height_overlap_percent", "Minimum height overlap (%)")
        self.overlap_summary = tk.StringVar(
            master=frame, value="Load a calibration to see usable coverage and overlap."
        )
        ttk.Label(left, textvariable=self.overlap_summary, wraplength=410).grid(
            row=9, column=0, columnspan=2, sticky="nw", pady=12
        )
        self._field(
            right, 0, "height_mode", "Physical heights", ("auto", "list", "range")
        )
        self._field(
            right, 1, "height_positions_um", "Height list (µm, comma-separated)"
        )
        self._field(right, 2, "height_start_um", "Range start (µm)")
        self._field(right, 3, "height_end_um", "Range end (µm)")
        self._field(right, 4, "height_step_um", "Range step (µm)")
        height_style = ttk.Style(self.popup)
        height_style.map(
            "Slab.Height.TEntry",
            fieldbackground=[("disabled", get_theme_color("panel_bg"))],
            foreground=[("disabled", get_theme_color("muted_text"))],
        )
        for name in (
            "height_positions_um",
            "height_start_um",
            "height_end_um",
            "height_step_um",
        ):
            self.inputs[name].configure(style="Slab.Height.TEntry")
        self.variables["height_mode"].trace_add("write", self._update_height_controls)
        self._update_height_controls()
        self._field(
            right, 5, "focus_positions_um", "Focus targets (µm, comma-separated)"
        )
        ttk.Label(
            right,
            text="Auto covers the specimen volume. Heights are absolute motor targets. "
            "Focus: blank uses calibration, one value applies to all heights, "
            "or provide one per height.",
            wraplength=350,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=12)

        acquisition = tabs["Acquisition"]
        fields = (
            (
                "path_mode",
                "Camera paths",
                ("Default", "Camera A", "Camera B", "Interleaved A + B"),
            ),
            ("spacing_um", "Sampling pitch (µm)", None),
            ("spacing_mode", "Pitch coordinate", ("normal", "mechanical")),
            ("spacing_view", "Normal-pitch reference view", ()),
            ("frame_rate_hz", "Requested frame rate (Hz)", None),
            ("exposure_time_ms", "Common exposure for all channels (ms)", None),
            ("timing_mode", "Timing", ("encoder", "cyclic")),
            ("view_ids", "Views (comma-separated; blank = all)", None),
            ("channels", "Channels (comma-separated)", None),
            ("direction", "Initial fast direction", ("+1", "-1")),
            ("overscan_um", "Extra travel per end (µm)", None),
            ("padding_frames", "Padding frames per end", None),
            ("backend", "Execution", ("synthetic", "physical")),
            ("output_directory", "Run folder (new, or existing for resume)", None),
            ("resume", "Run action", ("new", "resume")),
            ("acquisition_id", "Acquisition ID (blank = automatic)", None),
        )
        for row, (name, label, choices) in enumerate(fields):
            self._field(acquisition, row, name, label, choices)
            if name == "frame_rate_hz":
                self.rate_label = acquisition.grid_slaves(row=row, column=0)[0]
        self.buttons["browse_output"] = ttk.Button(acquisition, text="Browse…")
        self.buttons["browse_output"].grid(row=13, column=2, padx=6)

        self.variables["scope_only"] = tk.StringVar(master=frame, value="no")
        self.inputs["scope_only"] = ttk.Checkbutton(
            acquisition,
            text="I confirm all illumination outputs are isolated from lasers and wired only to the scope",
            variable=self.variables["scope_only"],
            onvalue="yes",
            offvalue="no",
        )
        self.inputs["scope_only"].grid(
            row=16, column=0, columnspan=3, sticky="w", pady=4
        )
        ttk.Label(acquisition, textvariable=self.sampling_summary, wraplength=900).grid(
            row=17, column=0, columnspan=3, sticky="w", pady=4
        )

        data = tabs["Data"]
        self.variables["save_neuroglancer"] = tk.StringVar(master=frame, value="yes")
        self.inputs["save_neuroglancer"] = ttk.Checkbutton(
            data,
            text="Save Neuroglancer visualization after acquisition",
            variable=self.variables["save_neuroglancer"],
            onvalue="yes",
            offvalue="no",
        )
        self.inputs["save_neuroglancer"].grid(row=0, column=0, columnspan=2, sticky="w")
        self.buttons["open_neuroglancer"] = ttk.Button(data, text="Open Neuroglancer")
        self.buttons["open_neuroglancer"].grid(row=0, column=2, padx=6)
        self.buttons["stop_neuroglancer"] = ttk.Button(data, text="Stop viewer")
        self.buttons["stop_neuroglancer"].grid(row=2, column=2, padx=6, sticky="e")
        ttk.Label(
            data,
            text="Physical visualization without a reconstruction profile uses "
            "assumed global exposure timing and is labeled approximate.",
            wraplength=900,
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=6)
        self.variables["create_bigstitcher_project"] = tk.StringVar(
            master=frame, value="no"
        )
        self.inputs["create_bigstitcher_project"] = ttk.Checkbutton(
            data,
            text="Create BigStitcher project after acquisition",
            variable=self.variables["create_bigstitcher_project"],
            onvalue="yes",
            offvalue="no",
        )
        self.inputs["create_bigstitcher_project"].grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(18, 6)
        )
        ttk.Label(
            data,
            text="Save XML and metadata referring to the original Zarr images; "
            "no pixel copy. Keep the original acquisition with this project. "
            "Pyramids, registration and fusion can be processed separately on the cluster.",
            wraplength=900,
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=6)

        self.variables["compress_pixels"] = tk.StringVar(master=frame, value="no")
        self.inputs["compress_pixels"] = ttk.Checkbutton(
            data,
            text="Compress Zarr images during acquisition (lossless Blosc LZ4 with bitshuffle)",
            variable=self.variables["compress_pixels"],
            onvalue="yes",
            offvalue="no",
        )
        self.inputs["compress_pixels"].grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(18, 6)
        )
        ttk.Label(
            data,
            text="Compression uses CPU time and can limit acquisition speed. "
            "Plan for the full uncompressed size shown in Preview. "
            "Resume requires the original setting.",
            wraplength=900,
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=6)

        scheduling = tabs["Scheduling"]
        self._field(
            scheduling,
            3,
            "scan_execution",
            "Row execution",
            ("Independent rows", "Native raster"),
        )
        self.variables["native_sync_confirmed"] = tk.StringVar(master=frame, value="no")
        self.inputs["native_sync_confirmed"] = ttk.Checkbutton(
            scheduling,
            text="I have checked Tiger row-SYNC wiring for native raster or paired cameras",
            variable=self.variables["native_sync_confirmed"],
            onvalue="yes",
            offvalue="no",
        )
        self.inputs["native_sync_confirmed"].grid(
            row=4, column=0, columnspan=3, sticky="w", pady=8
        )
        self._field(
            scheduling,
            0,
            "traversal",
            "Fast traversal",
            ("One direction", "Alternate rows"),
        )
        self._field(
            scheduling,
            1,
            "sweep_order",
            "Acquisition order",
            ("Channel, view, row", "View, channel, row", "Row, channel, view"),
        )
        self._field(scheduling, 2, "view_groups", "Simultaneous view groups")
        self._field(
            scheduling, 5, "settling_time_ms", "Additional velocity settling (ms)"
        )
        ttk.Label(
            scheduling,
            text="ASI physical scans: extra time at scan speed before imaging. "
            "100 ms is a starting point; verify with your sample mount. "
            "0 uses only the acceleration ramp. Preview again after changing.",
            wraplength=780,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Label(
            scheduling,
            text="Views separated by commas share one pass; separate groups with "
            "semicolons (for example: left, right). Blank acquires each view "
            "separately. Each group uses one channel and a common fast trajectory. "
            "Heights remain the outer order.\n\n"
            "Alternate rows reverses fast travel on every other spatial row, starting "
            "with the chosen initial direction at each height. Physical reverse "
            "scanning and simultaneous cameras still require instrument qualification. "
            "Native raster uses one acquisition per camera for 2–8 uniformly spaced "
            "rows per batch, within the configured frame budget. It requires a "
            "configured scope-only profile, one-direction traversal, and a separate "
            "stage row-SYNC connection to PXIe-6363 P0.0. Check that wiring before "
            "enabling it.",
            wraplength=780,
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=16)

        preview = tabs["Preview"]
        preview.rowconfigure(1, weight=1)
        preview.columnconfigure(0, weight=1)
        self.preview_summary = tk.StringVar(
            master=frame, value="Preview is required before acquisition."
        )
        ttk.Label(preview, textvariable=self.preview_summary, wraplength=820).grid(
            row=0, column=0, sticky="w", pady=(0, 12)
        )
        columns = ("height", "row", "view", "channel", "frames", "imaging", "travel")
        style = ttk.Style(preview)
        background = style.lookup("TFrame", "background") or get_theme_color("panel_bg")
        foreground = style.lookup("TLabel", "foreground") or get_theme_color("text")
        selection = get_theme_color("accent")
        components = [value / 65535 for value in preview.winfo_rgb(selection)]
        linear = [
            value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
            for value in components
        ]
        luminance = sum(
            value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722))
        )
        selection_text = (
            "#000000"
            if (luminance + 0.05) / 0.05 >= 1.05 / (luminance + 0.05)
            else "#ffffff"
        )
        style.configure(
            "Slab.Treeview",
            background=background,
            fieldbackground=background,
            foreground=foreground,
        )
        style.configure(
            "Slab.Treeview.Heading", background=background, foreground=foreground
        )
        style.map(
            "Slab.Treeview",
            background=[("selected", selection)],
            foreground=[("selected", selection_text)],
        )
        self.sweeps = ttk.Treeview(
            preview, columns=columns, show="headings", height=12, style="Slab.Treeview"
        )
        labels = (
            "Height",
            "Row",
            "View",
            "Channel",
            "Frames",
            "Imaging fast (µm)",
            "Travel fast (µm)",
        )
        for name, label in zip(columns, labels):
            self.sweeps.heading(name, text=label)
            self.sweeps.column(
                name, width=90 if name not in ("imaging", "travel") else 160
            )
        self.sweeps.grid(row=1, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(preview, orient="vertical", command=self.sweeps.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        self.sweeps.configure(yscrollcommand=scrollbar.set)
        self.preview_tab = preview

        readiness = tabs["Readiness"]
        readiness.rowconfigure(0, weight=1)
        readiness.columnconfigure(0, weight=1)
        self.readiness_text = tk.Text(readiness, wrap="word", state="disabled")
        self.readiness_text.grid(row=0, column=0, sticky="nsew")
        readiness_scroll = ttk.Scrollbar(
            readiness, orient="vertical", command=self.readiness_text.yview
        )
        readiness_scroll.grid(row=0, column=1, sticky="ns")
        self.readiness_text.configure(yscrollcommand=readiness_scroll.set)

        self.help_text = tk.StringVar(
            master=frame,
            value="Select a field for guidance. Preview checks the complete plan before acquisition.",
        )
        self.variables["path_mode"].trace_add("write", self._update_path_controls)
        for name, widget in {**self.inputs, **self.optical_inputs}.items():
            for event in ("<FocusIn>", "<Button-1>", "<<ComboboxSelected>>"):
                widget.bind(
                    event,
                    lambda _event, key=name: self.help_text.set(HELP[key]),
                    add="+",
                )
        footer = ttk.Frame(frame, padding=(12, 4))
        self.guidance = ttk.Label(
            footer,
            textvariable=self.help_text,
            wraplength=940,
            justify="left",
            anchor="w",
        )
        self.guidance.grid(row=0, column=0, columnspan=6, sticky="ew", pady=(2, 6))
        self.live_summary = tk.StringVar(master=frame)
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        self.status = tk.StringVar(
            master=frame, value="Load a calibration and preview the slab."
        )
        ttk.Label(footer, textvariable=self.status, wraplength=820).grid(
            row=1, column=0, columnspan=6, sticky="w", pady=(0, 8)
        )
        for column, (name, label) in enumerate(
            (
                ("preview", "Preview"),
                ("acquire", "Acquire slab"),
                ("cancel", "Cancel"),
                ("status", "Refresh status"),
                ("recover", "Recover hardware"),
                ("close", "Close"),
            )
        ):
            self.buttons[name] = ttk.Button(footer, text=label)
            self.buttons[name].grid(row=2, column=column, padx=4, sticky="e")

    def show_telemetry(self, data: dict[str, Any] | None) -> None:
        """Use the guidance area for live batch diagnostics during paired scans."""
        if data is None:
            self.guidance.configure(textvariable=self.help_text)
            return
        edges = data["edges"]
        fps = data.get("fps")
        cameras = []
        for i, name in enumerate(data.get("arms", "AB")):
            rate = f"{fps[i]:.1f} Hz" if fps else "sampling"
            cameras.append(
                f"{name} {rate} · {edges.get(name+'t',0)} triggers / {edges.get(name+'x',0)} exposures / {data['cameras'][i]} frames"
            )
        gap = data.get("min_gap_ms")
        clearance = f"{gap:.2f} ms" if gap is not None else "pending"
        rate = data.get("bytes_per_second")
        speed = f"{rate/1e6:.0f} MB/s" if rate is not None else "sampling"
        encoded = data.get("encoded_bytes_per_second")
        if encoded is not None:
            speed = f"{speed} raw · {encoded/1e6:.0f} MB/s compressed"
        space = data.get("free_bytes")
        free = f"{space/1e9:.1f} GB free" if space is not None else "free space unknown"
        units = "pairs" if len(cameras) == 2 else "frames"
        self.live_summary.set(
            "     ".join(cameras)
            + f"\nBatch · ENC {edges.get('enc',0)} · SYNC edges {edges.get('sync',0)} · min gap {clearance} ({data['verified_pairs']} verified {units})"
            + f" · ~{data['imaging_seconds_left']:.1f} s imaging left"
            + f"\nWriter {speed} · saved {data['saved']}/{data['batch_frames']} · queued {data['backlog']} · buffers {data['staging']}/{data['capacity']} · {free}"
        )
        self.guidance.configure(textvariable=self.live_summary)

    def _field(
        self,
        frame: ttk.Frame,
        row: int,
        name: str,
        label: str,
        choices: tuple[str, ...] | None = None,
    ) -> None:
        """Create a labelled string entry or constrained choice."""
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=2)
        variable = tk.StringVar(master=self.popup)
        self.variables[name] = variable
        if choices is None:
            widget = ttk.Entry(frame, textvariable=variable, width=26)
        else:
            widget = ttk.Combobox(
                frame, textvariable=variable, values=choices, state="readonly", width=24
            )
            self._choice_fields.add(name)
        widget.grid(row=row, column=1, sticky="ew", padx=(10, 0), pady=2)
        self.inputs[name] = widget

    def _update_path_controls(self, *_args: str) -> None:
        """Let the installed profile own view selection on named paths."""
        mode = self.variables["path_mode"].get()
        self.rate_label.configure(
            text=(
                "Combined frame rate (Hz)"
                if mode == "Interleaved A + B"
                else "Requested frame rate (Hz)"
            )
        )
        for key in ("view_ids", "view_groups"):
            self.inputs[key].configure(
                state=(
                    "disabled"
                    if self._busy or mode not in ("", "Default")
                    else "normal"
                )
            )

    def set_busy(self, busy: bool) -> None:
        """Disable editable settings while a frozen acquisition is active."""
        self._busy = busy
        for name, widget in self.inputs.items():
            widget.configure(
                state=(
                    "disabled"
                    if busy
                    else "readonly" if name in self._choice_fields else "normal"
                )
            )
        for name in (
            "browse_calibration",
            "load_calibration",
            "use_current_position",
            "browse_output",
        ):
            self.buttons[name].configure(state="disabled" if busy else "normal")
        self._update_height_controls()
        self._update_path_controls()
        self._update_optical_controls()
        for name in (
            "optical_preset",
            "optical_apply",
            "optical_load",
            "optical_save",
            "open_neuroglancer",
        ):
            enabled = not busy and (
                name == "open_neuroglancer" or self._optical_available
            )
            self.buttons[name].configure(state="normal" if enabled else "disabled")

    def set_optical_available(self, available: bool) -> None:
        """Enable optical editing only after a specimen calibration is loaded."""
        self._optical_available = available
        self._update_optical_controls()

    def _optical_field(
        self,
        frame: ttk.Frame,
        row: int,
        name: str,
        label: str,
        choices: tuple[str, ...] | None = None,
    ) -> None:
        """Create an optical editor field separate from acquisition settings."""
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=2)
        variable = tk.StringVar(master=self.popup)
        self.optical_variables[name] = variable
        if choices is None:
            widget = ttk.Entry(frame, textvariable=variable, width=22)
        else:
            widget = ttk.Combobox(
                frame, textvariable=variable, values=choices, width=20, state="readonly"
            )
            self._optical_choices.add(name)
        widget.grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=4)
        self.optical_inputs[name] = widget

    def _update_optical_controls(self, *_args: str) -> None:
        """Keep inactive authoring modes and all busy fields noneditable."""
        mode = self.optical_variables["mode"].get()
        angles = {
            "angle_xz_deg",
            "camera_roll_deg",
            "row_sign",
            "column_sign",
            "row_pixel_size_um",
            "column_pixel_size_um",
        }
        vectors = {"row_vector_um", "column_vector_um"}
        for name, widget in self.optical_inputs.items():
            enabled = (
                self._optical_available
                and not self._busy
                and not (
                    (name in angles and mode != "angle_xz")
                    or (name in vectors and mode != "vectors")
                )
            )
            widget.configure(
                state=(
                    ("readonly" if name in self._optical_choices else "normal")
                    if enabled
                    else "disabled"
                ),
                takefocus=enabled,
            )

    def _update_height_controls(self, *_args: str) -> None:
        """Enable only the selected height mode's inputs without clearing values."""
        mode = self.variables["height_mode"].get()
        for name, required_mode in (
            ("height_positions_um", "list"),
            ("height_start_um", "range"),
            ("height_end_um", "range"),
            ("height_step_um", "range"),
        ):
            enabled = not self._busy and mode == required_mode
            self.inputs[name].configure(
                state="normal" if enabled else "disabled", takefocus=enabled
            )

    def show_sweeps(self, rows: list[tuple[object, ...]]) -> None:
        """Replace the bounded preview table on the Tk thread."""
        self.sweeps.delete(*self.sweeps.get_children())
        for row in rows:
            self.sweeps.insert("", "end", values=row)
        self.notebook.select(self.preview_tab)

    def show_readiness(self, text: str) -> None:
        """Show checked settings and all blockers without hiding long reports."""
        self.readiness_text.configure(state="normal")
        self.readiness_text.delete("1.0", "end")
        self.readiness_text.insert("1.0", text)
        self.readiness_text.configure(state="disabled")
