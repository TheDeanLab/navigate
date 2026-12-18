# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Optical pixel size calibration controls and measurement plots."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk, font as tkfont

import numpy as np
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

from navigate.view.custom_widgets.popup import PopUp
from navigate.view.theme import get_theme_color


class PixelSizeCalibrationPopup:
    """Build the calibration popup without performing hardware or image work.

    Parameters
    ----------
    root : tkinter.Misc
        Main application window.
    """

    def __init__(self, root: tk.Misc) -> None:
        self.popup = PopUp(
            root,
            "Optical Magnification Calibration",
            "1100x1000+100+30",
            top=False,
            transient=False,
        )
        self.popup.resizable(True, True)
        self.popup.minsize(1000, 760)
        frame = self.popup.get_frame()
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        self.context = tk.StringVar(master=frame)
        ttk.Label(frame, textvariable=self.context, wraplength=870).grid(
            row=0, column=0, sticky="w", padx=12, pady=8
        )
        ttk.Label(
            frame,
            text="Choose an axis that translates the specimen within the focal plane. "
            "Use dense, irregular texture, stable focus and unsaturated exposure. "
            "Keep total travel within 35% of the smaller field of view.",
            wraplength=870,
        ).grid(row=1, column=0, sticky="w", padx=12)
        controls = ttk.Frame(frame, padding=12)
        controls.grid(row=2, column=0, sticky="ew")
        self.variables: dict[str, tk.Variable] = {}
        self.inputs: dict[str, ttk.Widget] = {}
        fields = [
            ("axis", "In-plane axis", ()),
            ("channel", "Selected channel", ()),
            ("start", "Start coordinate (µm)", None),
            ("step", "Step size (µm)", None),
            ("distance", "Signed distance (µm)", None),
            ("settle", "Settling time (s)", None),
            ("average", "Frames per position", None),
            ("backlash", "Backlash approach (µm)", None),
        ]
        for i, (name, label, choices) in enumerate(fields):
            row, col = i % 4, (i // 4) * 3
            ttk.Label(controls, text=label).grid(
                row=row, column=col, sticky="w", pady=3
            )
            variable = tk.StringVar(master=frame)
            self.variables[name] = variable
            widget = (
                ttk.Entry(controls, textvariable=variable, width=16)
                if choices is None
                else ttk.Combobox(
                    controls,
                    textvariable=variable,
                    values=choices,
                    state="readonly",
                    width=14,
                )
            )
            self.inputs[name] = widget
            widget.grid(row=row, column=col + 1, sticky="ew", padx=(8, 22), pady=3)
        self.buttons = {}
        self.buttons["current"] = ttk.Button(controls, text="Use current position")
        self.buttons["current"].grid(row=2, column=2, padx=(0, 16))
        for col, (name, label) in enumerate(
            (
                ("reverse", "Measure reverse pass"),
                ("return_to_start", "Return to original position on success"),
            )
        ):
            variable = tk.BooleanVar(master=frame, value=True)
            self.variables[name] = variable
            widget = ttk.Checkbutton(controls, text=label, variable=variable)
            self.inputs[name] = widget
            widget.grid(row=4, column=col * 3, columnspan=3, sticky="w", pady=8)
        self.figure = Figure(figsize=(10, 5), dpi=100, layout="constrained")
        grid = self.figure.add_gridspec(2, 2, height_ratios=(4, 1))
        self.axes = [
            self.figure.add_subplot(grid[0, 0]),
            self.figure.add_subplot(grid[0, 1]),
            self.figure.add_subplot(grid[1, :]),
        ]
        toolbar_frame = ttk.Frame(frame)
        toolbar_frame.grid(row=4, column=0, sticky="ew", padx=12)

        self.canvas = FigureCanvasTkAgg(self.figure, master=frame)
        self.canvas.get_tk_widget().grid(row=3, column=0, sticky="nsew", padx=12)
        self.toolbar = NavigationToolbar2Tk(
            self.canvas, toolbar_frame, pack_toolbar=False
        )
        self.toolbar.pack(side="left")
        diagnostics = ttk.LabelFrame(
            frame,
            text="Excluded positions — stage displacement relative to first image (µm)",
        )
        diagnostics.grid(row=5, column=0, sticky="ew", padx=12, pady=4)
        diagnostics.columnconfigure(0, weight=1)
        # Scope the palette to this table, including native theme state maps.
        style = ttk.Style(frame)
        table_style = "Calibration.Treeview"
        background = get_theme_color("input_bg", "#202833")
        foreground = get_theme_color("text", "#edf2f7")
        selection = get_theme_color("accent", "#2463a0")
        style.configure(
            table_style,
            background=background,
            fieldbackground=background,
            foreground=foreground,
            font="TkDefaultFont",
            rowheight=tkfont.Font(
                root=frame, name="TkDefaultFont", exists=True
            ).metrics("linespace")
            + 10,
        )
        style.map(
            table_style,
            background=[("selected", selection), ("!selected", background)],
            foreground=[("selected", "#ffffff"), ("!selected", foreground)],
        )
        style.configure(
            table_style + ".Heading",
            background=background,
            foreground=foreground,
            font="TkHeadingFont",
        )
        style.map(
            table_style + ".Heading",
            background=[("active", background), ("!active", background)],
            foreground=[("active", foreground), ("!active", foreground)],
        )
        self.rejections = ttk.Treeview(
            diagnostics,
            style=table_style,
            columns=("pass", "position", "reason"),
            show="headings",
            height=4,
        )
        for key, title, width in (
            ("pass", "Pass", 90),
            ("position", "Displacement (µm)", 140),
            ("reason", "Reason", 650),
        ):
            self.rejections.heading(key, text=title)
            self.rejections.column(key, width=width, stretch=key == "reason")
        self.rejections.grid(row=0, column=0, sticky="ew")
        scrollbar = ttk.Scrollbar(
            diagnostics, orient="vertical", command=self.rejections.yview
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar = ttk.Scrollbar(
            diagnostics, orient="horizontal", command=self.rejections.xview
        )
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        self.rejections.configure(
            yscrollcommand=scrollbar.set, xscrollcommand=horizontal_scrollbar.set
        )
        self.status = tk.StringVar(
            master=frame, value="Ready. No calibration has been measured."
        )
        ttk.Label(frame, textvariable=self.status, wraplength=870).grid(
            row=6, column=0, sticky="w", padx=12, pady=8
        )
        buttons = ttk.Frame(frame, padding=12)
        buttons.grid(row=7, column=0, sticky="e")
        for index, (name, label) in enumerate(
            (
                ("run", "Run calibration"),
                ("cancel", "Cancel scan"),
                ("accept", "Accept and save"),
                ("reject", "Reject"),
                ("close", "Close"),
            )
        ):
            self.buttons[name] = ttk.Button(buttons, text=label)
            self.buttons[name].grid(row=0, column=index, padx=4)
        self.plot(None)
        self.set_busy(False)

    def set_busy(self, busy: bool, acceptable: bool = False) -> None:
        """Update controls on the Tk owner thread."""
        for name, widget in self.inputs.items():
            widget.configure(
                state=(
                    "disabled"
                    if busy
                    else ("readonly" if name in ("axis", "channel") else "normal")
                )
            )
        for name in ("run", "current", "reject"):
            self.buttons[name].configure(state="disabled" if busy else "normal")
        self.buttons["cancel"].configure(state="normal" if busy else "disabled")
        self.buttons["accept"].configure(
            state="normal" if acceptable and not busy else "disabled"
        )

    def plot(self, result: dict | None) -> None:
        """Render fits, residuals and sampling coverage without hiding failed positions."""
        draw_calibration_figure(self.figure, self.axes, result)
        self.rejections.delete(*self.rejections.get_children())
        if result and result["samples"]:
            origin = result["samples"][0]["position"]
            for point in result["samples"]:
                if not point["valid"]:
                    self.rejections.insert(
                        "",
                        "end",
                        values=(
                            point["pass"],
                            f"{point['position'] - origin:.3f}",
                            point.get("reason", "Registration unavailable"),
                        ),
                    )
        self.canvas.draw_idle()


def draw_calibration_figure(figure: Figure, axes: list, result: dict | None) -> None:
    """Draw exportable calibration diagnostics; unavailable shifts appear only in coverage.

    Parameters
    ----------
    figure : matplotlib.figure.Figure
        Figure owning the three axes.
    axes : list
        Displacement, residual and sampling-coverage axes.
    result : dict or None
        Fit result, including rejected measurements and their reasons.
    """
    distance_ax, residual_ax, coverage_ax = axes
    for ax, title in zip(
        axes, ("A  Displacement", "B  Fit residuals", "C  Sampling coverage")
    ):
        ax.clear()
        ax.set_facecolor("white")
        ax.set_title(title, loc="left", fontsize=11, fontweight="bold", pad=10)
        ax.set_xlabel("Stage displacement (µm)", fontsize=10)
        ax.tick_params(labelsize=9, direction="out", width=0.7)
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(axis="y", color="#e5e7eb", linewidth=0.6)
        ax.set_axisbelow(True)
    distance_ax.set_ylabel("Displacement (unbinned px)", fontsize=10)
    residual_ax.set_ylabel("Residual (unbinned px)", fontsize=10)
    residual_ax.axhline(0, color="#67717a", linewidth=0.8, linestyle="--")
    coverage_ax.set_yticks([])
    figure.set_facecolor("white")
    if result and result["samples"]:
        samples = result["samples"]
        origin = samples[0]["position"]
        passes = list(dict.fromkeys(p["pass"] for p in samples))
        fits = {f["pass"]: f for f in result["fits"]}
        for index, name in enumerate(passes):
            color = ("#0072B2", "#D55E00")[index % 2]
            marker = ("o", "s")[index % 2]
            points = [p for p in samples if p["pass"] == name]
            valid = [p for p in points if p["valid"] and "pixels" in p]
            rejected = [p for p in points if not p["valid"]]
            for subset, symbol, shade in (
                ([p for p in points if p["valid"]], marker, color),
                (rejected, "x", "#555555"),
            ):
                coverage_ax.scatter(
                    [p["position"] - origin for p in subset],
                    [index] * len(subset),
                    marker=symbol,
                    color=shade,
                    s=24,
                    linewidths=1,
                )
            for ax, field in ((distance_ax, "pixels"), (residual_ax, "residual")):
                ax.scatter(
                    [p["position"] - origin for p in valid],
                    [p[field] for p in valid],
                    s=25,
                    marker=marker,
                    color=color,
                    edgecolors="white",
                    linewidths=0.4,
                    zorder=3,
                    label=name,
                )
                outliers = [p for p in rejected if field in p]
                ax.scatter(
                    [p["position"] - origin for p in outliers],
                    [p[field] for p in outliers],
                    marker="x",
                    color="#555555",
                    s=32,
                    zorder=4,
                )
            if name in fits and valid:
                fit = fits[name]
                slope = np.asarray(fit["slope"])
                unit = slope / np.linalg.norm(slope)
                ends = np.array(
                    [
                        min(p["position"] for p in valid),
                        max(p["position"] for p in valid),
                    ]
                )
                predicted = (
                    ends / fit["pixel_size_um"] + np.asarray(fit["intercept"]) @ unit
                )
                distance_ax.plot(
                    ends - origin, predicted, color=color, linewidth=1.2, zorder=2
                )
                residual_ax.text(
                    0.03,
                    0.97 - index * 0.13,
                    f"{name}: {fit['pixel_size_um']:.5g} µm/px; RMS {fit['rms_pixels']:.3g} px",
                    transform=residual_ax.transAxes,
                    va="top",
                    fontsize=8,
                    color=color,
                    bbox=dict(facecolor="white", edgecolor="none", alpha=0.85),
                )
        coverage_ax.set_yticks(range(len(passes)), passes)
        coverage_ax.set_ylim(-0.6, len(passes) - 0.4)
        coverage_ax.text(
            1,
            1.08,
            "× Excluded position",
            transform=coverage_ax.transAxes,
            ha="right",
            fontsize=8,
            color="#555555",
        )
        positions = np.array([p["position"] - origin for p in samples])
        pad = max(float(np.ptp(positions)) * 0.04, 1)
        for ax in axes:
            ax.set_xlim(float(positions.min()) - pad, float(positions.max()) + pad)
        if fits:
            distance_ax.legend(frameon=False, fontsize=9, loc="best")
    lower, upper = residual_ax.get_ylim()
    bound = max(abs(lower), abs(upper), 0.5)
    residual_ax.set_ylim(-bound, bound)
