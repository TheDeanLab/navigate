# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Camera-tab surface dedicated to received Continuous Slab images."""

import tkinter as tk
from tkinter import ttk


class SlabPreviewView(ttk.Frame):
    """Cover legacy stack controls while displaying explicit slab identities."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, padding=8)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        self.status = tk.StringVar(value="Waiting for a camera frame")
        self.identity = tk.StringVar(value="")
        self.paused = tk.BooleanVar(value=False)
        self.autoscale = tk.BooleanVar(value=True)
        self.minimum = tk.StringVar(value="0")
        self.maximum = tk.StringVar(value="65535")
        self.colormap = tk.StringVar(value="Gray")
        ttk.Label(self, textvariable=self.status).grid(row=0, sticky="w")
        ttk.Label(self, textvariable=self.identity, wraplength=700).grid(
            row=1, sticky="w", pady=4
        )
        toolbar = ttk.Frame(self)
        toolbar.grid(row=2, sticky="ew")
        ttk.Checkbutton(toolbar, text="Pause display", variable=self.paused).pack(
            side="left"
        )
        ttk.Checkbutton(toolbar, text="Autoscale", variable=self.autoscale).pack(
            side="left"
        )
        for label, variable in (("Min", self.minimum), ("Max", self.maximum)):
            ttk.Label(toolbar, text=label).pack(side="left", padx=(6, 2))
            ttk.Entry(toolbar, textvariable=variable, width=7).pack(side="left")
        ttk.Combobox(
            toolbar,
            textvariable=self.colormap,
            values=("Gray", "Inferno", "Viridis"),
            state="readonly",
            width=8,
        ).pack(side="left", padx=6)
        self.close_button = ttk.Button(toolbar, text="Close preview")
        self.close_button.pack(side="right")
        self.canvas = tk.Canvas(self, background="black", highlightthickness=0)
        self.canvas.grid(row=3, sticky="nsew", pady=6)
        self.histogram = tk.Canvas(self, height=55, highlightthickness=0)
        self.histogram.grid(row=4, sticky="ew")
        ttk.Label(
            self,
            text="Received raw preview • up to 5 fps • reduced resolution\n"
            "Histogram: thumbnail intensity distribution. Positions are planned.\n"
            "Saving and count validation are reported separately. "
            "No slab reconstruction or MIP.",
            wraplength=700,
        ).grid(row=5, sticky="w")
