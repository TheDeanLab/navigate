# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Optical pixel size calibration controls and measurement plots."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

import numpy as np
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

from navigate.view.custom_widgets.popup import PopUp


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
            "920x780+100+60",
            top=False,
            transient=False,
        )
        self.popup.resizable(True, True)
        self.popup.minsize(920, 680)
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
        self.figure = Figure(figsize=(8.5, 3.2), dpi=100)
        self.axes = self.figure.subplots(1, 2)
        self.canvas = FigureCanvasTkAgg(self.figure, master=frame)
        self.canvas.get_tk_widget().grid(row=3, column=0, sticky="nsew", padx=12)
        self.status = tk.StringVar(
            master=frame, value="Ready. No calibration has been measured."
        )
        ttk.Label(frame, textvariable=self.status, wraplength=870).grid(
            row=4, column=0, sticky="w", padx=12, pady=8
        )
        buttons = ttk.Frame(frame, padding=12)
        buttons.grid(row=5, column=0, sticky="e")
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
        """Plot projected unbinned displacement and residuals for each fitted pass."""
        distance_ax, residual_ax = self.axes
        for ax in self.axes:
            ax.clear()
            ax.set_xlabel("Stage displacement (µm)")
        distance_ax.set_ylabel("Image displacement (unbinned pixels)")
        residual_ax.set_ylabel("Fit residual (unbinned pixels)")
        residual_ax.axhline(0, color="gray", linewidth=0.7)
        if result and result["samples"]:
            origin = result["samples"][0]["position"]
            for fit, color in zip(result["fits"], ("#2675b8", "#d77922")):
                points = [
                    p
                    for p in result["samples"]
                    if p["pass"] == fit["pass"] and "pixels" in p
                ]
                if not points:
                    continue
                x = [p["position"] - origin for p in points]
                distance_ax.scatter(
                    x,
                    [p["pixels"] for p in points],
                    s=18,
                    color=color,
                    label=fit["pass"],
                )
                residual_ax.scatter(
                    x, [p["residual"] for p in points], s=18, color=color
                )
                rejected = [p for p in points if not p["valid"]]
                distance_ax.scatter(
                    [p["position"] - origin for p in rejected],
                    [p["pixels"] for p in rejected],
                    marker="x",
                    color="red",
                )
                slope = np.asarray(fit["slope"])
                unit = slope / np.linalg.norm(slope)
                ends = np.array([min(x), max(x)])
                predicted = (ends + origin) / fit["pixel_size_um"] + np.asarray(
                    fit["intercept"]
                ) @ unit
                distance_ax.plot(ends, predicted, color=color, linewidth=1)
            if result["fits"]:
                distance_ax.legend()
        lower, upper = residual_ax.get_ylim()
        residual_ax.set_ylim(min(lower, -0.5), max(upper, 0.5))
        self.figure.tight_layout()
        self.canvas.draw_idle()
