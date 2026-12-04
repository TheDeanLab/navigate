# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Offline instrument profile editor for the existing configuration assistant."""

from __future__ import annotations
import copy
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable
import yaml
from navigate.config.slab_instrument import SlabInstrument


def profile_fields(value: Any, path: tuple = ()) -> list[tuple[tuple, Any]]:
    """Expose containers as well as leaves so optional structures can be edited."""
    if isinstance(value, dict):
        return ([(path, value)] if path else []) + [
            field
            for key, child in value.items()
            for field in profile_fields(child, (*path, key))
        ]
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return [(path, value)] + [
            field
            for index, child in enumerate(value)
            for field in profile_fields(child, (*path, index))
        ]
    return [(path, value)]


def edit_profile_field(
    profile: dict[str, Any], path: tuple, text: str
) -> dict[str, Any]:
    """Apply a typed draft edit, retaining string identities such as leading zeros."""
    result = copy.deepcopy(profile)
    parent = result
    for key in path[:-1]:
        parent = parent[key]
    old = parent[path[-1]]
    value = text if isinstance(old, str) else yaml.safe_load(text)
    optional_native = path == ("native",) and (value is None or isinstance(value, dict))
    if (
        not optional_native
        and type(value) is not type(old)
        and not (type(old) is float and type(value) is int)
    ):
        raise ValueError(f"Expected {type(old).__name__} for {path[-1]}")
    parent[path[-1]] = value
    return result


class SlabInstrumentEditor:
    """Edit persisted setup only; never open or modify physical devices."""

    def __init__(
        self,
        parent: tk.Misc,
        profile: dict[str, Any] | None,
        save: Callable[[dict[str, Any]], None],
    ) -> None:
        self.draft = copy.deepcopy(profile)
        self.save = save
        self.window = tk.Toplevel(parent)
        self.window.title("Continuous Slab instrument configuration")
        self.window.geometry("950x700")
        self.window.transient(parent)
        self.window.grab_set()
        ttk.Label(
            self.window,
            text="Configure devices, axes, signal routes and operating limits. Edit a mapping or list as YAML to add or remove entries; native accepts null to disable row timing.\nChanges take effect when you save and reopen the microscope configuration.",
            wraplength=900,
        ).pack(anchor="w", padx=12, pady=8)
        bar = ttk.Frame(self.window)
        bar.pack(fill="x", padx=12)
        ttk.Button(bar, text="Load profile…", command=self.load).pack(side="left")
        ttk.Button(bar, text="Load commissioning example…", command=self.example).pack(
            side="left", padx=6
        )
        ttk.Button(bar, text="Validate and show wiring", command=self.validate).pack(
            side="left"
        )
        area = ttk.Frame(self.window)
        area.pack(fill="both", expand=True, padx=12, pady=8)
        self.tree = ttk.Treeview(area, columns=("value",), show="tree headings")
        self.tree.heading("#0", text="Setting")
        self.tree.heading("value", text="Configured value")
        self.tree.column("#0", width=340)
        self.tree.column("value", width=530)
        scroll = ttk.Scrollbar(area, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.select)
        row = ttk.Frame(self.window)
        row.pack(fill="x", padx=12)
        self.value = tk.StringVar(master=self.window)
        ttk.Entry(row, textvariable=self.value).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Apply field", command=self.apply_field).pack(
            side="left", padx=6
        )
        self.report = tk.Text(self.window, height=7, wrap="word")
        self.report.pack(fill="x", padx=12, pady=8)
        ttk.Button(self.window, text="Use profile", command=self.commit).pack(
            side="right", padx=12, pady=8
        )
        ttk.Button(self.window, text="Cancel", command=self.window.destroy).pack(
            side="right"
        )
        self.fields = {}
        self.selected = None
        self.render()

    def render(self) -> None:
        """Populate fields from the draft; all widget access stays on Tk."""
        self.tree.delete(*self.tree.get_children())
        self.fields.clear()
        self.selected = None
        if self.draft is None:
            self.show(
                "Load an instrument profile to begin. The commissioning example contains one installation's identities and wiring; edit these for your instrument."
            )
            return
        parents = {}
        for path, value in profile_fields(self.draft):
            group = str(path[0])
            if group not in parents:
                parents[group] = self.tree.insert(
                    "", "end", text=group.replace("_", " ").title(), open=True
                )
            label = " / ".join(
                str(p).replace("_", " ") for p in path[1:]
            ) or group.replace("_", " ")
            text = (
                value
                if isinstance(value, str)
                else yaml.safe_dump(value, default_flow_style=True, width=1_000_000)
                .removesuffix("...\n")
                .strip()
            )
            item = self.tree.insert(parents[group], "end", text=label, values=(text,))
            self.fields[item] = (path, text)

    def select(self, _event: Any = None) -> None:
        selected = self.tree.selection()
        self.selected = selected[0] if selected and selected[0] in self.fields else None
        if self.selected:
            self.value.set(self.fields[self.selected][1])

    def apply_field(self) -> None:
        if self.selected is None:
            return
        try:
            self.draft = edit_profile_field(
                self.draft, self.fields[self.selected][0], self.value.get()
            )
            self.render()
            self.show("Draft updated. Validate the complete profile before using it.")
        except (TypeError, ValueError, yaml.YAMLError) as error:
            self.show(str(error))

    def show(self, text: str) -> None:
        self.report.delete("1.0", "end")
        self.report.insert("1.0", text)

    def validate(self) -> SlabInstrument | None:
        try:
            profile = SlabInstrument.from_dict(self.draft)
            self.show(
                "Configuration valid. Connected identities and readiness will be checked in Continuous Slab Preview. Physical wiring must be verified.\n\n"
                + "\n".join(f"{r['signal']}: {r['terminal']}" for r in profile.wiring())
            )
            return profile
        except (KeyError, TypeError, ValueError) as error:
            self.show(f"Configuration needs attention: {error}")
            return None

    def load_path(self, path: Path) -> None:
        try:
            if path.stat().st_size > 1024 * 1024:
                raise ValueError("Profile exceeds the 1 MiB limit")
            profile = SlabInstrument.from_dict(yaml.safe_load(path.read_text()))
            self.draft = profile.to_dict()
            self.render()
            self.validate()
        except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError) as error:
            self.show(f"Could not load profile: {error}")

    def load(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.window,
            title="Load Continuous Slab instrument profile",
            filetypes=[("YAML profiles", "*.yaml *.yml")],
        )
        if path:
            self.load_path(Path(path))

    def example(self) -> None:
        if messagebox.askyesno(
            "Commissioning example",
            "Load the Quest/Tiger/NI example? Its device serials and wiring must be checked for your installation.",
            parent=self.window,
        ):
            self.load_path(
                Path(__file__).parents[2] / "config" / "slab_instrument_example.yml"
            )

    def commit(self) -> None:
        profile = self.validate()
        if profile is not None:
            self.save(profile.to_dict())
            self.window.destroy()
