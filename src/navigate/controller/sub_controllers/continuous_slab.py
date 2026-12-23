# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Main-thread slab setup with frozen worker requests and stale-result rejection."""

from __future__ import annotations

import json
import importlib.util
import math
import os
from pathlib import Path
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import replace
from tkinter import filedialog
from typing import Any
from uuid import uuid4

from navigate.tools.slab_geometry import Bounds3D, SlabRequest, height_positions
from navigate.tools.slab_calibration import AxisRoles, SlabCalibration
from navigate.tools.slab_viewer_process import (
    stop_viewer_process,
    wait_for_viewer_ready,
)
from navigate.tools.slab_optical_geometry import (
    OpticalGeometryDocument,
    default_optical_geometry,
)

TRAVERSAL_LABELS = {
    "unidirectional": "One direction",
    "serpentine": "Alternate rows",
}
SWEEP_ORDER_LABELS = {
    "channel_view_row": "Channel, view, row",
    "view_channel_row": "View, channel, row",
    "row_channel_view": "Row, channel, view",
}

PATH_LABELS = {
    "path_a": "Camera A",
    "path_b": "Camera B",
    "interleaved": "Interleaved A + B",
}

DEFAULT_VALUES = {
    "path_mode": "Default",
    "scan_execution": "Independent rows",
    "native_sync_confirmed": "no",
    "settling_time_ms": "100",
    "calibration_path": "",
    "fast_axis": "",
    "slow_axis": "",
    "height_axis": "",
    "focus_axis": "",
    "x_min": "0",
    "x_max": "100",
    "y_min": "0",
    "y_max": "100",
    "z_min": "0",
    "z_max": "100",
    "spacing_um": "1",
    "spacing_mode": "normal",
    "spacing_view": "",
    "frame_rate_hz": "10",
    "timing_mode": "encoder",
    "view_ids": "",
    "channels": "channel_1",
    "slow_overlap_percent": "10",
    "height_overlap_percent": "10",
    "height_mode": "auto",
    "height_positions_um": "",
    "height_start_um": "0",
    "height_end_um": "100",
    "height_step_um": "50",
    "focus_positions_um": "",
    "direction": "+1",
    "traversal": "One direction",
    "sweep_order": "Channel, view, row",
    "view_groups": "",
    "overscan_um": "0",
    "padding_frames": "0",
    "backend": "synthetic",
    "scope_only": "no",
    "output_directory": "",
    "resume": "new",
    "acquisition_id": "",
    "exposure_time_ms": "1.0",
    "compress_pixels": "no",
    "save_neuroglancer": "yes",
    "create_bigstitcher_project": "no",
}


def _plain(value: Any) -> Any:
    """Detach manager-backed mappings and sequences without touching Tk."""
    if isinstance(value, Mapping) or hasattr(value, "items"):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)) or type(value).__name__ == "ListProxy":
        return [_plain(item) for item in value]
    return value


def _snapshot(value: Any) -> Any:
    """Make an independent, finite JSON snapshot for the worker boundary."""
    return json.loads(json.dumps(_plain(value), allow_nan=False))


class ContinuousSlabController:
    """Manage only setup and rendering; the parent schedules model/file work.

    Parameters
    ----------
    view : ContinuousSlabPopup
        Main-thread Tk surface.
    parent_controller : Controller
        Command router and main-thread dispatcher. It forwards ``slab_status``
        events to :meth:`handle_status` and owns acquisition lifecycle state.
    """

    def __init__(self, view: Any, parent_controller: Any) -> None:
        self.view = view
        self.parent_controller = parent_controller
        self._updating = False
        self._closed = False
        self._busy = False
        self._reference_pending = False
        self._recovery_required = False
        self._terminal_received = False
        self._request_id: str | None = None
        self._preview_settings: dict[str, Any] | None = None
        self._execution_allowed = False
        self._calibration: dict[str, Any] | None = None
        self._calibration_path = ""
        self._optical_document: dict[str, Any] | None = None
        self._optical_source = "calibration"
        self._optical_load_error: str | None = None
        self._optical_view_id = ""
        self._optical_microscope = ""
        self._file_token: str | None = None
        self._sampling_after_id: str | None = None
        self._viewer_after_id: str | None = None
        self._traces: list[tuple[Any, str]] = []
        settings = _plain(
            parent_controller.configuration["experiment"].get("ContinuousSlab", {})
        )
        # A saved acknowledgement can predate the second wired output.
        # Require a fresh check on open, retaining it across Preview.
        microscope = (
            parent_controller.configuration.get("configuration", {})
            .get("microscopes", {})
            .get(self._microscope_name(), {})
        )
        pair = microscope.get("continuous_slab_pair") or {}
        if "scope_illumination" in pair.get("daq", {}):
            settings = {**settings, "scope_only": False}
        self._populate(settings)
        for variable in self.view.variables.values():
            self._traces.append((variable, variable.trace_add("write", self._changed)))
        backend = self.view.variables["backend"]
        self._traces.append(
            (backend, backend.trace_add("write", lambda *_: self._show_axis_summary()))
        )
        for name, variable in self.view.optical_variables.items():
            callback = lambda *_args, name=name: self._optical_changed(name)
            self._traces.append((variable, variable.trace_add("write", callback)))
        for name, action in (
            ("preview", self.preview),
            ("acquire", self.acquire),
            ("cancel", self.cancel),
            ("status", self.refresh_status),
            ("recover", self.recover),
            ("close", self.close_popup),
            ("browse_calibration", self.browse_calibration),
            ("load_calibration", self.import_calibration),
            ("use_current_position", self.use_current_stage_position),
            ("browse_output", self.browse_output),
            ("optical_preset", self.optical_preset),
            ("optical_apply", self.apply_optical_view),
            ("optical_load", self.load_optical_geometry),
            ("optical_save", self.save_optical_geometry),
            ("open_neuroglancer", self.open_neuroglancer),
            ("stop_neuroglancer", self.stop_neuroglancer),
        ):
            self.view.buttons[name].configure(command=action)
        self.view.popup.protocol("WM_DELETE_WINDOW", self.close_popup)
        self.view.popup.bind("<Escape>", lambda event: self.close_popup())
        self._update_buttons()
        self._schedule_sampling_update()
        if getattr(self.parent_controller, "_slab_viewer_process", None) is not None:
            self._check_viewer_process()

    def _microscope_name(self) -> str:
        """Return the instrument owning the current optical snapshot."""
        return str(
            self.parent_controller.configuration["experiment"]
            .get("MicroscopeState", {})
            .get("microscope_name", "")
        )

    def _microscope_optics(self) -> dict[str, Any] | None:
        """Read the configured optical default without file or hardware I/O."""
        microscope = (
            self.parent_controller.configuration.get("configuration", {})
            .get("microscopes", {})
            .get(self._microscope_name(), {})
        )
        value = microscope.get("slab_optical_geometry")
        if value is None:
            return None
        return OpticalGeometryDocument.from_dict(_snapshot(value)).to_dict()

    def _validate_optical_binding(self) -> None:
        """Reject incompatible specimen views while retaining the optical snapshot."""
        if self._calibration is None or self._optical_document is None:
            return
        OpticalGeometryDocument.from_dict(self._optical_document).compile(
            SlabCalibration.from_dict(self._calibration)
        )

    def _populate(self, settings: dict[str, Any]) -> None:
        values = dict(DEFAULT_VALUES)
        request = settings.get("request", {})
        bounds = request.get("bounds", {})
        for index, axis in enumerate("xyz"):
            for end, key in (("min", "lower"), ("max", "upper")):
                if key in bounds:
                    values[f"{axis}_{end}"] = str(bounds[key][index])
        for name in (
            "spacing_um",
            "spacing_mode",
            "frame_rate_hz",
            "timing_mode",
            "overscan_um",
            "padding_frames",
        ):
            if name in request:
                values[name] = str(request[name])
        path = settings.get("path_mode")
        values["path_mode"] = PATH_LABELS.get(path, "Default")
        if path == "interleaved" and "frame_rate_hz" in request:
            values["frame_rate_hz"] = f"{2*float(request['frame_rate_hz']):.12g}"
        values["spacing_view"] = request.get("spacing_view") or ""
        values["direction"] = "+1" if request.get("direction", 1) == 1 else "-1"
        values["traversal"] = TRAVERSAL_LABELS.get(
            request.get("traversal", "unidirectional"), "One direction"
        )
        values["sweep_order"] = SWEEP_ORDER_LABELS.get(
            request.get("sweep_order", "channel_view_row"), "Channel, view, row"
        )
        values["view_groups"] = "; ".join(
            ", ".join(group) for group in request.get("view_groups", ())
        )
        for name in (
            "view_ids",
            "channels",
            "height_positions_um",
            "focus_positions_um",
        ):
            if name in request:
                values[name] = ", ".join(str(item) for item in request[name])
        for role in ("slow", "height"):
            values[role + "_overlap_percent"] = str(
                float(request.get(role + "_overlap", 0.1)) * 100
            )
        for name in (
            "calibration_path",
            "output_directory",
            "backend",
            "acquisition_id",
            "height_mode",
            "exposure_time_ms",
            "settling_time_ms",
        ):
            if settings.get(name) is not None:
                values[name] = str(settings[name])
        values["scan_execution"] = (
            "Native raster"
            if settings.get("scan_execution") == "native"
            else "Independent rows"
        )
        values["native_sync_confirmed"] = (
            "yes" if settings.get("native_sync_confirmed") is True else "no"
        )
        if path:
            values["view_ids"] = values["view_groups"] = ""
        values["scope_only"] = "yes" if settings.get("scope_only") is True else "no"
        values["compress_pixels"] = (
            "yes" if settings.get("compress_pixels") is True else "no"
        )
        values["save_neuroglancer"] = (
            "yes" if settings.get("save_neuroglancer", True) is True else "no"
        )
        values["create_bigstitcher_project"] = (
            "yes" if settings.get("create_bigstitcher_project", False) is True else "no"
        )
        values["resume"] = "resume" if settings.get("resume", False) else "new"
        height_range = settings.get("height_range_um")
        if height_range:
            for name, value in zip(
                ("height_start_um", "height_end_um", "height_step_um"), height_range
            ):
                values[name] = str(value)
        calibration = settings.get("calibration")
        roles = settings.get("axis_roles") or (calibration or {}).get("roles", {})
        for role in ("fast", "slow", "height", "focus"):
            values[role + "_axis"] = roles.get(role) or ""
        if not settings:
            channels = (
                self.parent_controller.configuration["experiment"]
                .get("MicroscopeState", {})
                .get("channels", {})
            )
            selected = [
                key for key, item in channels.items() if item.get("is_selected")
            ]
            if selected:
                values["channels"] = ", ".join(selected)
        self._updating = True
        try:
            for name, value in values.items():
                self.view.variables[name].set(value)
            self._calibration = _snapshot(calibration) if calibration else None
            self._optical_load_error = None
            self._optical_document = None
            self._optical_source = "calibration"
            self._optical_microscope = self._microscope_name()
            try:
                saved_optical = settings.get("optical_geometry")
                source = settings.get("optical_geometry_source")
                owner = settings.get("optical_microscope")
                configured_optical = self._microscope_optics()
                if owner is not None and owner != self._optical_microscope:
                    saved_optical = None
                if owner is None and configured_optical is not None:
                    # Legacy experiments do not identify the owning instrument.
                    # Do not let one silently replace this microscope's optics.
                    saved_optical = None
                if saved_optical is None:
                    saved_optical = configured_optical
                    source = "explicit" if configured_optical is not None else None
                elif source is None and calibration and configured_optical is None:
                    # Recognize unedited snapshots saved before source tracking.
                    source = (
                        "calibration"
                        if saved_optical
                        == default_optical_geometry(
                            SlabCalibration.from_dict(calibration)
                        )
                        else "explicit"
                    )
                if source == "calibration" and configured_optical is not None:
                    saved_optical, source = configured_optical, "explicit"
                elif source == "calibration" and calibration:
                    saved_optical = default_optical_geometry(
                        SlabCalibration.from_dict(calibration)
                    )
                optical = (
                    OpticalGeometryDocument.from_dict(_snapshot(saved_optical))
                    if saved_optical is not None
                    else None
                )
                self._optical_document = optical.to_dict() if optical else None
                self._optical_source = source or (
                    "explicit" if optical is not None else "calibration"
                )
                self._validate_optical_binding()
            except (TypeError, ValueError, KeyError, AttributeError) as error:
                self._optical_load_error = (
                    f"Saved optical geometry is invalid: {error}. "
                    "Load optical JSON or explicitly Apply view to replace it."
                )
            self._calibration_path = values["calibration_path"]
            self._show_calibration()
            if self._optical_load_error:
                self.view.status.set(self._optical_load_error)
        finally:
            self._updating = False
        self._schedule_sampling_update()

    def _show_calibration(self) -> None:
        calibration = self._calibration or {}
        axes = calibration.get("axes", ())
        names = tuple(axis["name"] for axis in axes)
        for role in ("fast", "slow", "height", "focus"):
            self.view.inputs[role + "_axis"].configure(
                values=(("",) + names if role == "focus" else names)
            )
        views = tuple(view["view_id"] for view in calibration.get("views", ()))
        self.view.inputs["spacing_view"].configure(values=("",) + views)
        if calibration and (
            self._optical_document is None or self._optical_source == "calibration"
        ):
            self._optical_document = default_optical_geometry(
                SlabCalibration.from_dict(calibration)
            )
            self._optical_source = "calibration"
        self.view.optical_inputs["view_id"].configure(values=views)
        self.view.set_optical_available(bool(views))
        self._show_optical_view(
            self._optical_view_id
            if self._optical_view_id in views
            else (views[0] if views else "")
        )
        self._show_axis_summary()

    def _show_axis_summary(self) -> None:
        """Distinguish historical calibration bounds from live travel limits."""
        calibration = self._calibration
        if not calibration:
            self.view.calibration_summary.set(
                "No calibration loaded. Load measured axes and views first."
            )
            return
        physical = self.view.variables["backend"].get() == "physical"
        stage = {}
        if physical:
            microscope = self.parent_controller.configuration["configuration"][
                "microscopes"
            ].get(self._microscope_name(), {})
            stage = microscope.get("stage", {})
        details = [f"Calibration: {calibration.get('calibration_id', '')}"]
        details.append(
            "Travel limits from Advanced Stage parameters"
            if physical
            else "Simulation limits from the calibration snapshot"
        )
        for axis in calibration.get("axes", ()):
            name = axis["name"]
            bounds = axis["limits_um"]
            if physical:
                bounds = [stage.get(name + suffix) for suffix in ("_min", "_max")]
            limits = "not configured" if None in bounds else f"{bounds} µm"
            details.append(
                f"{name}: {axis.get('controller', '')}/"
                f"{axis.get('hardware_axis', '')}; limits {limits}; "
                f"reference {axis.get('reference_um', 0):g} µm; "
                f"specimen direction {axis['direction']}"
            )
        details.append(
            "Views: " + ", ".join(v["view_id"] for v in calibration["views"])
        )
        self.view.calibration_summary.set("\n".join(details))

    def refresh_stage_limits(self) -> None:
        """Invalidate a physical preview after saving Advanced Stage parameters."""
        if self._closed or self.view.variables["backend"].get() != "physical":
            return
        self._show_axis_summary()
        self._changed()

    def _show_optical_view(self, view_id: str) -> None:
        """Populate one view without changing its geometry or other views."""
        self._optical_view_id = view_id
        prior = self._updating
        self._updating = True
        try:
            item = next(
                (
                    v
                    for v in (self._optical_document or {}).get("views", [])
                    if v["view_id"] == view_id
                ),
                None,
            )
            for name, variable in self.view.optical_variables.items():
                value = (item or {}).get(name, "")
                if isinstance(value, (tuple, list)):
                    value = ", ".join(str(v) for v in value)
                if name in ("row_sign", "column_sign") and value == 1:
                    value = "+1"
                variable.set(value)
            if item is None:
                self.view.optical_summary.set(
                    "Load a calibration to edit camera geometry."
                )
                return
            compiled = OpticalGeometryDocument.from_dict(
                self._optical_document
            ).compile(SlabCalibration.from_dict(self._calibration))
            view = compiled.view(view_id)
            qualification = item["qualification"]
            self.view.optical_summary.set(
                f"Status: {qualification['status']}\n"
                f"Native shape: {view.shape[0]} rows × {view.shape[1]} columns\n"
                f"Increasing row → XYZ {tuple(round(v, 6) for v in view.row_vector_um)} µm\n"
                f"Increasing column → XYZ {tuple(round(v, 6) for v in view.column_vector_um)} µm\n"
                f"Plane normal: {tuple(round(v, 6) for v in view.normal)}\n"
                f"Center: {view.center_um} µm\n"
                f"Method: {qualification.get('method') or 'not provided'}\n"
                f"Date: {qualification.get('date') or 'not provided'}; "
                f"RMS error: {qualification.get('rms_error_um')} µm\n"
                f"Evidence: {qualification.get('evidence') or 'not provided'}\n"
                "Rows/columns refer to native saved image indices. Geometry does not qualify hardware timing."
            )
        except (TypeError, ValueError, KeyError) as error:
            self.view.optical_summary.set(str(error))
        finally:
            self._updating = prior

    def _store_optical_view(self) -> None:
        """Validate the visible editor and atomically update only its view."""
        if (
            self._calibration is None
            or self._optical_document is None
            or not self._optical_view_id
        ):
            return
        document = _snapshot(self._optical_document)
        item = next(
            (v for v in document["views"] if v["view_id"] == self._optical_view_id),
            None,
        )
        if item is None:
            raise ValueError("Load optical JSON containing this specimen's view IDs")
        previous = _snapshot(item)
        fields = self.view.optical_variables
        mode = fields["mode"].get()
        item["mode"] = mode
        for name in ("camera_identity", "illumination_arm", "detection_arm"):
            item[name] = fields[name].get().strip()
        names = ["center_um"] + (
            ["row_vector_um", "column_vector_um"] if mode == "vectors" else []
        )
        for name in names:
            item[name] = [float(part.strip()) for part in fields[name].get().split(",")]
        if mode == "angle_xz":
            for name in (
                "angle_xz_deg",
                "camera_roll_deg",
                "row_pixel_size_um",
                "column_pixel_size_um",
            ):
                item[name] = float(fields[name].get())
            for name in ("row_sign", "column_sign"):
                item[name] = int(fields[name].get())
        if item != previous:
            item["qualification"] = {
                "status": "nominal",
                "method": "GUI geometry editor",
                "date": "",
                "evidence": "",
                "rms_error_um": None,
                "geometry_fingerprint": "",
            }
        checked = OpticalGeometryDocument.from_dict(document)
        checked.compile(SlabCalibration.from_dict(self._calibration))
        self._optical_document = checked.to_dict()
        if item != previous:
            self._optical_source = "explicit"

    def _optical_changed(self, name: str) -> None:
        """Preserve per-view edits and invalidate frozen acquisition previews."""
        if self._updating or self._closed or self._busy or self._reference_pending:
            return
        self._file_token = None
        if name == "view_id":
            selected = self.view.optical_variables[name].get()
            try:
                self._store_optical_view()
            except (ValueError, TypeError, KeyError) as error:
                self._updating = True
                try:
                    self.view.optical_variables[name].set(self._optical_view_id)
                finally:
                    self._updating = False
                self.view.status.set(f"Correct this view before switching: {error}")
                return
            self._show_optical_view(selected)
            self._schedule_sampling_update()
            return
        self._changed()
        self.view.optical_summary.set(
            "Geometry edited. Apply view or Preview to validate. Prior qualification will be cleared."
        )

    def apply_optical_view(self) -> bool:
        """Apply explicit optical edits without starting acquisition or motion."""
        if self._busy or self._closed:
            return False
        try:
            self._store_optical_view()
            self._optical_load_error = None
            self._changed()
            self._show_optical_view(self._optical_view_id)
            return True
        except (ValueError, TypeError, KeyError) as error:
            self.view.status.set(f"Optical geometry: {error}")
            return False

    def optical_preset(self) -> None:
        """Restore this view from the microscope's explicit optical configuration."""
        if self._busy or self._closed or not self._optical_view_id:
            return
        try:
            preset = self._microscope_optics()
            if preset is None:
                raise ValueError(
                    "No microscope optical preset is configured. Load optical JSON "
                    "or configure this microscope's slab_optical_geometry."
                )
            selected = next(
                (v for v in preset["views"] if v["view_id"] == self._optical_view_id),
                None,
            )
            if selected is None:
                raise ValueError("The microscope preset has no matching view")
            document = _snapshot(self._optical_document)
            document["geometry_id"] = preset["geometry_id"]
            document["views"] = [
                selected if v["view_id"] == self._optical_view_id else v
                for v in document["views"]
            ]
            checked = OpticalGeometryDocument.from_dict(document)
            checked.compile(SlabCalibration.from_dict(self._calibration))
            self._optical_document = checked.to_dict()
            self._optical_source = "explicit"
            self._optical_load_error = None
            self._show_optical_view(self._optical_view_id)
            self._changed()
            self.view.status.set("Microscope optical preset loaded. Preview again.")
        except (ValueError, TypeError, KeyError) as error:
            self.view.status.set(str(error))

    def _file_work(self, worker: Any) -> None:
        """Schedule file and viewer work off Tk using the controller's pool."""
        self.parent_controller.threads_pool.createThread("slab_files", worker)

    def load_optical_geometry(self) -> None:
        """Load a portable optical document without changing specimen coordinates."""
        if self._busy or self._closed or self._calibration is None:
            self.view.status.set("Load a stage/specimen calibration first.")
            return
        path = filedialog.askopenfilename(
            parent=self.view.popup,
            title="Optical geometry",
            filetypes=[("Optical JSON", "*.json")],
        )
        if not path:
            return
        token = self._file_token = uuid4().hex
        calibration = _snapshot(self._calibration)

        def finish(document: dict[str, Any] | None, error: str | None) -> None:
            if (
                self._closed
                or self._busy
                or token != self._file_token
                or calibration != self._calibration
            ):
                return
            if error:
                self.view.status.set("Optical geometry: " + error)
                return
            self._optical_document = document
            self._optical_source = "explicit"
            self._optical_load_error = None
            self._show_optical_view(self._optical_view_id)
            self._changed()
            self.view.status.set(
                "Optical geometry loaded. Preview the changed coverage."
            )

        def worker() -> None:
            try:
                document = OpticalGeometryDocument.from_dict(
                    json.loads(Path(path).read_text(encoding="utf-8"))
                )
                document.compile(SlabCalibration.from_dict(calibration))
                result, error = document.to_dict(), None
            except Exception as exc:
                result, error = None, str(exc)
            self.parent_controller._run_on_main_thread(finish, result, error)

        self._file_work(worker)

    def save_optical_geometry(self) -> None:
        """Write a validated optical snapshot off the Tk thread."""
        if self._busy or self._closed:
            return
        try:
            self._store_optical_view()
            if self._optical_document is None:
                raise ValueError("Load a calibration first")
            document = _snapshot(self._optical_document)
        except (ValueError, TypeError) as error:
            self.view.status.set(str(error))
            return
        path = filedialog.asksaveasfilename(
            parent=self.view.popup,
            title="Save optical geometry",
            defaultextension=".json",
            filetypes=[("Optical JSON", "*.json")],
        )
        if not path:
            return

        def finish(message: str) -> None:
            if not self._closed:
                self.view.status.set(message)

        def worker() -> None:
            try:
                from navigate.model.slab_manifest import _atomic_json

                _atomic_json(Path(path), document)
                message = "Optical geometry saved: " + path
            except Exception as error:
                message = "Optical geometry save failed: " + str(error)
            self.parent_controller._run_on_main_thread(finish, message)

        self._file_work(worker)

    def open_neuroglancer(self) -> None:
        """Start a separate read-only viewer process without opening devices."""
        if self._busy or self._closed:
            return
        output = self.view.variables["output_directory"].get().strip()
        if not output:
            self.view.status.set("Choose an acquired run folder first.")
            return
        if getattr(self.parent_controller, "_slab_viewer_launching", False):
            self.view.status.set("Neuroglancer is already starting.")
            return
        self.parent_controller._slab_viewer_launching = True

        def finish(message: str) -> None:
            if not self._closed:
                self.view.status.set(message)
                self._update_buttons()
                if self._viewer_after_id is None:
                    self._check_viewer_process()

        def worker() -> None:
            process = None
            try:
                previous = getattr(self.parent_controller, "_slab_viewer_process", None)
                if previous is not None and previous.poll() is None:
                    raise ValueError(
                        "A Neuroglancer viewer is already running. Stop viewer before opening another run."
                    )
                package = Path(output) / "visualization" / "neuroglancer"
                if not (package / "sources.json").is_file():
                    raise ValueError("No saved Neuroglancer visualization in this run")
                if importlib.util.find_spec("neuroglancer") is None:
                    raise RuntimeError(
                        "Neuroglancer is not installed. Install navigate-micro[neuroglancer] "
                        "(or .[neuroglancer] for a source checkout)."
                    )
                log_path = package / "viewer-launch.log"
                with log_path.open("ab") as log:
                    offset = log.tell()
                    process = subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "navigate.model.slab_neuroglancer",
                            output,
                            "--exit-on-stdin-eof",
                        ],
                        stdin=subprocess.PIPE,
                        stdout=log,
                        stderr=log,
                    )
                self.parent_controller._slab_viewer_process = process
                url = wait_for_viewer_ready(process, log_path, offset)
                message = "Neuroglancer ready: " + url
            except Exception as error:
                message = str(error)
                if process is not None and process.poll() is None:
                    try:
                        stop_viewer_process(process)
                    except Exception as cleanup_error:
                        message += "; shutdown not confirmed: " + str(cleanup_error)
            finally:
                self.parent_controller._slab_viewer_launching = False
            self.parent_controller._run_on_main_thread(finish, message)

        self._file_work(worker)

    def _check_viewer_process(self) -> None:
        """Refresh stopped-viewer controls through Tk's own timer."""
        self._viewer_after_id = None
        if self._closed:
            return
        process = getattr(self.parent_controller, "_slab_viewer_process", None)
        if process is None:
            return
        if (
            process is not None
            and process.poll() is not None
            and not getattr(self.parent_controller, "_slab_viewer_launching", False)
            and getattr(self.parent_controller, "_slab_viewer_process", None) is process
        ):
            self.parent_controller._slab_viewer_process = None
            self._update_buttons()
            if process.returncode != 0 and not self._busy:
                self.view.status.set(
                    "Neuroglancer exited unexpectedly; see viewer-launch.log. "
                    "Dataset release is not confirmed."
                )
        if self.parent_controller._slab_viewer_process is not None:
            self._viewer_after_id = self.view.popup.after(
                1000, self._check_viewer_process
            )

    def stop_neuroglancer(self) -> None:
        """Release only the viewer process started by this Navigate instance."""
        process = getattr(self.parent_controller, "_slab_viewer_process", None)
        if process is None:
            return

        def finish(message: str) -> None:
            if not self._closed:
                self.view.status.set(message)
                self._update_buttons()

        def worker() -> None:
            try:
                stop_viewer_process(process)
                if (
                    getattr(self.parent_controller, "_slab_viewer_process", None)
                    is process
                ):
                    self.parent_controller._slab_viewer_process = None
                message = "Neuroglancer viewer stopped; dataset released."
            except Exception as error:
                message = "Viewer stop not confirmed: " + str(error)
            self.parent_controller._run_on_main_thread(finish, message)

        self._file_work(worker)

    def _collect_settings(self) -> dict[str, Any]:
        if self._microscope_name() != self._optical_microscope:
            raise ValueError("Microscope changed. Close and reopen Continuous Slab.")
        if self._optical_load_error:
            raise ValueError(self._optical_load_error)
        if self._optical_document is not None:
            self._store_optical_view()
        values = {
            name: variable.get().strip()
            for name, variable in self.view.variables.items()
        }

        def number(name: str) -> float:
            value = float(values[name])
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            return value

        def names(name: str) -> list[str]:
            return [item.strip() for item in values[name].split(",") if item.strip()]

        def numbers(name: str) -> list[float]:
            result = [float(item) for item in names(name)]
            if not all(math.isfinite(item) for item in result):
                raise ValueError(f"{name} must contain finite values")
            return result

        lower = [number(axis + "_min") for axis in "xyz"]
        upper = [number(axis + "_max") for axis in "xyz"]
        height_mode = values["height_mode"]
        if height_mode not in ("auto", "list", "range"):
            raise ValueError("Choose automatic, list, or range heights")
        traversal = {label: key for key, label in TRAVERSAL_LABELS.items()}.get(
            values["traversal"]
        )
        sweep_order = {label: key for key, label in SWEEP_ORDER_LABELS.items()}.get(
            values["sweep_order"]
        )
        if traversal is None or sweep_order is None:
            raise ValueError("Choose a traversal and acquisition order")
        path = {label: key for key, label in PATH_LABELS.items()}.get(
            values["path_mode"]
        )
        if not path and values["path_mode"] != "Default":
            raise ValueError("Select a camera path")
        groups = []
        if not path and values["view_groups"]:
            for group in values["view_groups"].split(";"):
                members = [member.strip() for member in group.split(",")]
                if any(not member for member in members):
                    raise ValueError(
                        "Simultaneous view groups cannot contain empty names"
                    )
                groups.append(members)
        request: dict[str, Any] = {
            "bounds": {"lower": lower, "upper": upper},
            "spacing_um": number("spacing_um"),
            "frame_rate_hz": number("frame_rate_hz")
            / (2 if path == "interleaved" else 1),
            "spacing_mode": values["spacing_mode"],
            "spacing_view": values["spacing_view"] or None,
            "timing_mode": values["timing_mode"],
            "view_ids": [] if path else names("view_ids"),
            "channels": names("channels"),
            "slow_overlap": number("slow_overlap_percent") / 100,
            "height_overlap": number("height_overlap_percent") / 100,
            "height_positions_um": (
                numbers("height_positions_um") if height_mode == "list" else []
            ),
            "focus_positions_um": numbers("focus_positions_um"),
            "direction": int(values["direction"]),
            "traversal": traversal,
            "sweep_order": sweep_order,
            "view_groups": groups,
            "overscan_um": number("overscan_um"),
            "padding_frames": int(values["padding_frames"]),
            "max_sweeps": 100000,
        }
        # Constant-size intent validation only. Planning/range expansion/file I/O
        # remain on the model worker, including all calibrated coverage checks.
        checked: dict[str, Any] = dict(request)
        checked["bounds"] = Bounds3D(
            (lower[0], lower[1], lower[2]), (upper[0], upper[1], upper[2])
        )
        SlabRequest(**checked)
        roles = {
            role: values[role + "_axis"] or None
            for role in ("fast", "slow", "height", "focus")
        }
        if any(roles.values()) and not all(
            roles[role] for role in ("fast", "slow", "height")
        ):
            raise ValueError("Select fast, slow, and height axes from the calibration")
        exposure = number("exposure_time_ms")
        if exposure <= 0:
            raise ValueError("Common exposure must be positive")
        settling = number("settling_time_ms")
        if settling < 0:
            raise ValueError("Additional settling time must be nonnegative")
        return {
            "schema_version": 1,
            **({"path_mode": path} if path else {}),
            "calibration_path": values["calibration_path"],
            "calibration": _snapshot(self._calibration) if self._calibration else None,
            "axis_roles": roles if any(roles.values()) else None,
            "request": request,
            "height_mode": height_mode,
            "height_range_um": (
                [
                    number(name)
                    for name in ("height_start_um", "height_end_um", "height_step_um")
                ]
                if height_mode == "range"
                else None
            ),
            "output_directory": values["output_directory"],
            "resume": values["resume"] == "resume",
            "backend": values["backend"],
            "scan_execution": (
                "native"
                if values.get("scan_execution") == "Native raster"
                else "independent"
            ),
            "native_sync_confirmed": values.get("native_sync_confirmed") == "yes",
            "scope_only": values["scope_only"] == "yes",
            "acquisition_id": values["acquisition_id"],
            "exposure_time_ms": exposure,
            "settling_time_ms": settling,
            "optical_geometry": _snapshot(self._optical_document),
            "optical_geometry_source": self._optical_source,
            "optical_microscope": self._optical_microscope,
            "compress_pixels": values["compress_pixels"] == "yes",
            "save_neuroglancer": values["save_neuroglancer"] == "yes",
            "create_bigstitcher_project": values["create_bigstitcher_project"] == "yes",
        }

    def _persist(self, settings: dict[str, Any]) -> None:
        self.parent_controller.configuration["experiment"]["ContinuousSlab"] = (
            _snapshot(settings)
        )

    def _persist_data_preferences(self) -> None:
        """Retain independent choices even while acquisition entries are invalid."""
        experiment = self.parent_controller.configuration["experiment"]
        settings = _snapshot(experiment.get("ContinuousSlab", {}))
        for name in (
            "create_bigstitcher_project",
            "save_neuroglancer",
            "compress_pixels",
        ):
            value = self.view.variables[name].get()
            if value in ("yes", "no"):
                settings[name] = value == "yes"
        experiment["ContinuousSlab"] = settings

    def _schedule_sampling_update(self) -> None:
        """Debounce small geometry calculations on the Tk owner, without I/O."""
        if self._sampling_after_id is not None:
            self.view.popup.after_cancel(self._sampling_after_id)
            self._sampling_after_id = None
        if not self._closed and not self._busy:
            self._sampling_after_id = self.view.popup.after(
                150, self._update_sampling_feedback
            )

    def _update_sampling_feedback(self) -> None:
        """Describe sampling independently of bounds, exposure, paths, or hardware."""
        from navigate.tools.slab_diagnostics import geometry_diagnostics

        self._sampling_after_id = None
        if self._closed or self._busy:
            return
        if self._calibration is None:
            self.view.sampling_summary.set(
                "Load a calibration to see physical sampling."
            )
            self.view.sampling_details.set("")
            self.view.overlap_summary.set(
                "Load a calibration to see usable coverage and overlap."
            )
            return
        try:
            if self._optical_load_error:
                raise ValueError(self._optical_load_error)
            self._store_optical_view()
            calibration = SlabCalibration.from_dict(self._calibration)
            values = {
                key: variable.get().strip()
                for key, variable in self.view.variables.items()
            }
            roles = AxisRoles(
                **{
                    role: values[role + "_axis"] or None
                    for role in ("fast", "slow", "height", "focus")
                }
            )
            if (
                roles.fast != calibration.roles.fast
                and values["timing_mode"] == "encoder"
            ):
                raise ValueError(
                    "Changing the encoder fast axis requires a matching calibration"
                )
            calibration = replace(calibration, roles=roles)
            if self._optical_document is not None:
                calibration = OpticalGeometryDocument.from_dict(
                    self._optical_document
                ).compile(calibration)
            request = SlabRequest(
                # These feedback calculations do not plan or move through a volume.
                bounds=Bounds3D((0, 0, 0), (1, 1, 1)),
                spacing_um=float(values["spacing_um"]),
                frame_rate_hz=float(values["frame_rate_hz"])
                / (2 if values["path_mode"] == PATH_LABELS["interleaved"] else 1),
                spacing_mode=values["spacing_mode"],
                spacing_view=values["spacing_view"] or None,
                timing_mode=values["timing_mode"],
                view_ids=tuple(
                    item.strip()
                    for item in values["view_ids"].split(",")
                    if item.strip()
                ),
            )
            report = geometry_diagnostics(calibration, request)
        except (ValueError, TypeError, KeyError) as error:
            self.view.sampling_summary.set(f"Sampling unavailable: {error}")
            self.view.sampling_details.set("")
            self.view.overlap_summary.set(
                "Correct the geometry or sampling entries to see overlap."
            )
            return
        overlap_error = None
        try:
            heights: tuple[float, ...] = ()
            mode = values["height_mode"]
            if mode == "list":
                parts = values["height_positions_um"].split(",")
                if len(parts) > 256:
                    raise ValueError(
                        "Preview to evaluate more than 256 height positions"
                    )
                heights = tuple(float(item.strip()) for item in parts)
            elif mode == "range":
                heights = height_positions(
                    *(
                        float(values[key])
                        for key in (
                            "height_start_um",
                            "height_end_um",
                            "height_step_um",
                        )
                    ),
                    max_positions=256,
                )
            elif mode != "auto":
                raise ValueError("Choose automatic, list, or range heights")
            request = replace(
                request,
                slow_overlap=float(values["slow_overlap_percent"]) / 100,
                height_overlap=float(values["height_overlap_percent"]) / 100,
                height_positions_um=heights,
            )
            report = geometry_diagnostics(calibration, request)
        except (ValueError, TypeError, KeyError) as error:
            overlap_error = str(error)
        self._render_geometry_feedback(report)
        if overlap_error:
            self.view.overlap_summary.set(f"Overlap unavailable: {overlap_error}")

    def _render_geometry_feedback(self, report: dict[str, Any]) -> None:
        """Render authoritative shared geometry diagnostics, never derive spacing."""
        sampling = report["sampling"]
        lines = [
            f"Mechanical pitch: {sampling['mechanical_spacing_um']:.6g} µm · "
            f"speed: {sampling['speed_um_s']:.6g} µm/s at {sampling['frame_rate_hz']:.6g} Hz"
        ]
        details = []
        details.append(
            f"Requested pitch: {sampling['requested_spacing_um']:.6g} µm "
            f"({sampling['spacing_mode']}); displayed spacing includes encoder quantization."
        )
        divider = sampling.get("encoder_divider")
        if divider is not None:
            lines[0] += f" · encoder ÷{divider}"
        for view in report["views"]:
            lines.append(
                f"{view['view_id']}: camera row/column pixels "
                f"{view['row_pixel_size_um']:.6g} / {view['column_pixel_size_um']:.6g} µm; "
                f"plane spacing {view['normal_spacing_um']:.6g} µm"
            )
            vectors = [
                f"{label} {tuple(round(value, 6) for value in view[key])}"
                for label, key in (
                    ("row", "row_vector_um"),
                    ("column", "column_vector_um"),
                    ("positive scan step", "positive_fast_step_vector_um"),
                )
            ]
            details.append(
                f"{view['view_id']} specimen XYZ steps (µm): " + "; ".join(vectors)
            )
        qualifications = sorted(
            {
                item["qualification"]["status"]
                for item in (self._optical_document or {}).get("views", [])
            }
        )
        qualification = ", ".join(qualifications) if qualifications else "unqualified"
        lines.append(
            f"Optics: {qualification}. Native oblique sampling; reconstruction voxel size is a separate choice. Geometry does not qualify hardware timing."
        )
        self.view.sampling_summary.set("\n".join(lines))
        self.view.sampling_details.set("\n".join(details))
        overlap_lines = []
        for role, label in (("slow", "Row"), ("height", "Height")):
            item = report["overlap"][role]
            overlap_lines.append(
                f"{label}: {item['requested_percent']:.6g}% requested; usable extent "
                f"{item['usable_extent_um']:.6g} µm; maximum step {item['max_step_um']:.6g} µm."
            )
            if item["minimum_percent"] is not None:
                overlap_lines.append(
                    f"Minimum achieved: {item['minimum_percent']:.6g}% "
                    f"({item['minimum_um']:.6g} µm)"
                    + (" — below requested overlap." if not item["sufficient"] else ".")
                )
            elif item.get("position_count") == 1:
                overlap_lines.append("One position; no adjacent overlap to evaluate.")
            else:
                overlap_lines.append("Preview to evaluate the planned positions.")
        self.view.overlap_summary.set("\n".join(overlap_lines))

    def _changed(self, *_: Any) -> None:
        if self._updating or self._closed or self._busy or self._reference_pending:
            return
        self._persist_data_preferences()
        self._schedule_sampling_update()
        self._file_token = None
        self._preview_settings = None
        self._execution_allowed = False
        self._request_id = None
        path = self.view.variables["calibration_path"].get().strip()
        if path != self._calibration_path:
            self._calibration = None
            self._calibration_path = path
            self._updating = True
            try:
                for role in ("fast", "slow", "height", "focus"):
                    self.view.variables[role + "_axis"].set("")
                self.view.variables["view_ids"].set("")
                self.view.variables["spacing_view"].set("")
                self._show_calibration()
            finally:
                self._updating = False
        try:
            self._persist(self._collect_settings())
        except (ValueError, TypeError):
            pass  # Keep the previous valid settings while an entry is incomplete.
        self.view.status.set("Settings changed. Preview again before acquisition.")
        self.view.preview_summary.set(
            "Preview is stale. Preview the current settings again."
        )
        self._update_buttons()

    def _update_buttons(self) -> None:
        locked = self._busy or self._reference_pending
        self.view.set_busy(locked)
        self.view.buttons["preview"].configure(state="disabled" if locked else "normal")
        self.view.buttons["use_current_position"].configure(
            state="normal" if self._calibration and not locked else "disabled"
        )
        can_acquire = (
            not locked
            and self._preview_settings is not None
            and self._execution_allowed
            and bool(self._preview_settings.get("output_directory"))
        )
        self.view.buttons["acquire"].configure(
            state="normal" if can_acquire else "disabled"
        )
        self.view.buttons["cancel"].configure(
            state="normal" if self._busy else "disabled"
        )
        self.view.buttons["status"].configure(
            state="normal" if self._busy else "disabled"
        )
        self.view.buttons["recover"].configure(
            state="normal" if self._recovery_required else "disabled"
        )
        viewer = getattr(self.parent_controller, "_slab_viewer_process", None)
        self.view.buttons["stop_neuroglancer"].configure(
            state=(
                "normal" if viewer is not None and viewer.poll() is None else "disabled"
            )
        )

    def preview(self) -> bool:
        """Freeze setup and ask the worker to load calibration and plan coverage."""
        if self._busy or self._closed or self._reference_pending:
            return False
        try:
            settings = self._collect_settings()
            if not settings["calibration_path"] and not settings["calibration"]:
                raise ValueError("Choose a calibration JSON file first")
            token = uuid4().hex
            settings.update(request_id=token, preview_id=token)
            self._request_id = token
            self._terminal_received = False
            self._preview_settings = None
            self._execution_allowed = False
            self._persist(settings)
            self.view.status.set("Preparing calibrated preview…")
            self._update_buttons()
            self.parent_controller.execute("slab_preview", _snapshot(settings))
            return True
        except (ValueError, TypeError, RuntimeError) as error:
            self.view.status.set(str(error))
            self._update_buttons()
            return False

    def acquire(self) -> bool:
        """Submit the exact normalized preview snapshot, never mutable Tk state."""
        if (
            self._closed
            or self._busy
            or self._reference_pending
            or self._preview_settings is None
            or not self._execution_allowed
            or not self._preview_settings.get("output_directory")
        ):
            return False
        self._busy = True
        self._update_buttons()
        self.view.status.set("Starting the frozen slab plan…")
        try:
            self.parent_controller.execute(
                "slab_acquire", _snapshot(self._preview_settings)
            )
            return True
        except (ValueError, TypeError, RuntimeError) as error:
            self._busy = False
            self.view.status.set(str(error))
            self._update_buttons()
            return False

    def cancel(self) -> None:
        """Request cancellation; keep the active state until cleanup is reported."""
        if self._busy:
            self.parent_controller.execute("slab_cancel")
            self.view.status.set("Cancellation requested. Waiting for cleanup…")

    def handle_status(self, payload: dict[str, Any]) -> None:
        """Marshal detached status data before reading or updating any Tk state."""
        self.parent_controller._run_on_main_thread(
            self._apply_status, _snapshot(payload)
        )

    def refresh_status(self) -> None:
        """Query the model after a delayed response or uncertain cleanup."""
        if self._busy:
            self.parent_controller.execute("slab_status")

    def recover(self) -> None:
        """Ask the model to verify hardware cleanup before releasing ownership."""
        if self._recovery_required:
            self._recovery_required = False
            self._update_buttons()
            self.parent_controller.execute("slab_recover")
            self.view.status.set("Verifying hardware stop and cleanup…")

    def import_calibration(self) -> bool:
        """Read measured geometry on the worker independently of volume validity."""
        if self._busy or self._closed or self._reference_pending:
            return False
        path = self.view.variables["calibration_path"].get().strip()
        if not path:
            self.view.status.set("Choose a calibration JSON file first.")
            return False
        self._request_id = uuid4().hex
        self._preview_settings = None
        self._execution_allowed = False
        self._terminal_received = False
        self.view.status.set("Loading measured calibration…")
        self._update_buttons()
        try:
            self.parent_controller.execute(
                "slab_calibration",
                {"calibration_path": path, "request_id": self._request_id},
            )
        except (ValueError, TypeError, RuntimeError) as error:
            self.view.status.set(str(error))
            return False
        return True

    def use_current_stage_position(self) -> bool:
        """Request a fresh specimen reference through the model worker."""
        if self._busy or self._closed or self._reference_pending:
            return False
        if self._calibration is None:
            self.view.status.set("Load a specimen calibration first.")
            return False
        if self._microscope_name() != self._optical_microscope:
            self.view.status.set(
                "Microscope changed. Close and reopen Continuous Slab."
            )
            return False
        settings = {
            "request_id": uuid4().hex,
            "microscope": self._microscope_name(),
            "calibration": _snapshot(self._calibration),
            "axis_roles": {
                role: self.view.variables[role + "_axis"].get().strip() or None
                for role in ("fast", "slow", "height", "focus")
            },
        }
        self._request_id = settings["request_id"]
        self._terminal_received = False
        self._preview_settings = None
        self._execution_allowed = False
        self._file_token = None
        self._reference_pending = True
        self.view.preview_summary.set(
            "Preview is stale. Capture reference, then preview again."
        )
        self.view.status.set("Reading current stage coordinates…")
        self._update_buttons()
        try:
            self.parent_controller.execute("slab_reference", settings)
        except (ValueError, TypeError, RuntimeError) as error:
            self._reference_pending = False
            self.view.status.set(str(error))
            self._update_buttons()
            return False
        return True

    def _apply_reference(self, payload: dict[str, Any]) -> None:
        """Retain the captured reference even while volume fields are incomplete."""
        self._reference_pending = False
        if payload.get("microscope") != self._microscope_name():
            self.view.status.set(
                "Microscope changed. Close and reopen Continuous Slab."
            )
            return
        self._calibration = _snapshot(payload["calibration"])
        self._updating = True
        try:
            self.view.variables["height_mode"].set("auto")
            self.view.variables["height_positions_um"].set("")
            self.view.variables["focus_positions_um"].set("")
            self._show_calibration()
        finally:
            self._updating = False
        try:
            settings = self._collect_settings()
        except (ValueError, TypeError):
            settings = _plain(
                self.parent_controller.configuration["experiment"].get(
                    "ContinuousSlab", {}
                )
            )
            settings.update(
                calibration=_snapshot(self._calibration),
                calibration_path=self._calibration_path,
                axis_roles={
                    role: self.view.variables[role + "_axis"].get().strip() or None
                    for role in ("fast", "slow", "height", "focus")
                },
                height_mode="auto",
                height_range_um=None,
            )
            settings.setdefault("request", {}).update(
                height_positions_um=[], focus_positions_um=[]
            )
        self._persist(settings)
        self._schedule_sampling_update()
        self.view.status.set(
            "Specimen reference updated to current stage coordinates. "
            "Automatic heights and captured focus selected. Preview again before acquisition."
        )

    def _apply_status(self, payload: dict[str, Any]) -> None:
        if self._closed or payload.get("request_id") != self._request_id:
            return
        if self._terminal_received:
            return
        status = payload.get("status")
        if status == "progress" and isinstance(payload.get("telemetry"), dict):
            self.view.show_telemetry(payload["telemetry"])
        elif status in ("preview", "complete", "failed", "cancelled", "recovered") or (
            status == "progress" and payload.get("sweep_status") == "preparing"
        ):
            self.view.show_telemetry(None)
        diagnostics = payload.get("geometry_diagnostics")
        if isinstance(diagnostics, dict):
            if self._sampling_after_id is not None:
                self.view.popup.after_cancel(self._sampling_after_id)
                self._sampling_after_id = None
            self._render_geometry_feedback(diagnostics)
        if status == "calibration" and payload.get("operation") == "reference":
            if not self._reference_pending or not isinstance(
                payload.get("calibration"), dict
            ):
                return
            self._apply_reference(payload)
        elif status == "calibration":
            if self._busy or not isinstance(payload.get("calibration"), dict):
                return
            calibration: dict[str, Any] = _snapshot(payload["calibration"])
            self._calibration = calibration
            if self._optical_source == "calibration":
                self._optical_document = default_optical_geometry(
                    SlabCalibration.from_dict(calibration)
                )
            try:
                self._validate_optical_binding()
                self._optical_load_error = None
            except (ValueError, TypeError, KeyError) as error:
                self._optical_load_error = (
                    f"Optical geometry does not match this specimen calibration: {error}. "
                    "Load compatible optical JSON before previewing."
                )
            self._calibration_path = (
                self.view.variables["calibration_path"].get().strip()
            )
            self._updating = True
            try:
                for role, axis in calibration["roles"].items():
                    self.view.variables[role + "_axis"].set(axis or "")
                views = calibration.get("views", [])
                self.view.variables["spacing_view"].set(
                    views[0]["view_id"] if views else ""
                )
                self._show_calibration()
            finally:
                self._updating = False
            try:
                self._persist(self._collect_settings())
            except (ValueError, TypeError):
                pass
            self.view.status.set(
                self._optical_load_error
                or (
                    "Specimen calibration loaded; optical geometry refreshed from its views. "
                    if self._optical_source == "calibration"
                    else "Specimen calibration loaded; optical geometry retained. "
                )
                + "Review roles and preview the slab."
            )
            self._schedule_sampling_update()
        elif status == "preview":
            if self._busy:
                return
            preview = payload.get("preview", {})
            settings = preview.get(
                "normalized_settings", payload.get("normalized_settings")
            )
            if not isinstance(settings, dict):
                self.view.status.set(
                    "Preview did not return frozen settings. Preview again."
                )
                return
            frozen: dict[str, Any] = _snapshot(settings)
            self._preview_settings = frozen
            self._execution_allowed = preview.get("execution_allowed") is True
            # Freeze the generated identity for Acquire, but keep the user's
            # blank automatic-ID choice in the editable/persisted settings.
            editable = {
                **frozen,
                "acquisition_id": self.view.variables["acquisition_id"].get(),
            }
            # Hardware bindings belong to the frozen run and its provenance.
            # Never persist a second stage configuration as editable settings.
            editable.pop("instrument_bindings", None)
            self._populate(editable)
            self._persist(editable)
            self._render_preview(preview)
            self.view.status.set(
                (
                    "Physical — scope only. Instrument axes, timing and wiring are listed in Readiness. "
                    if settings.get("backend") == "physical"
                    else "Simulation. "
                )
                + "Preview ready. Acquisition uses this frozen plan."
                if self._execution_allowed and settings.get("output_directory")
                else (
                    "Choose a run folder and preview again before acquisition."
                    if self._execution_allowed
                    else "; ".join(preview.get("blockers", [])[:2]) + " See Readiness."
                    or "Physical acquisition remains unqualified."
                )
            )
        elif status in ("cancelling", "recovering"):
            self._busy = True
            self.view.status.set(
                "Verifying hardware cleanup…"
                if status == "recovering"
                else "Stopping. Waiting for verified cleanup…"
            )
        elif status in ("running", "progress"):
            self._busy = True
            parts = [str(payload.get("message") or "Acquiring slab")]
            for key, label in (
                ("height_index", "height"),
                ("row_index", "row"),
                ("sweep_index", "sweep"),
            ):
                if payload.get(key) is not None:
                    parts.append(f"{label} {payload[key] + 1}")
            if payload.get("saved_frames") is not None:
                parts.append(
                    f"received {payload.get('received_frames', '?')}, "
                    f"saved {payload['saved_frames']}/"
                    f"{payload.get('expected_frames', '?')} frames"
                )
            self.view.status.set(" · ".join(parts))
        elif status in ("complete", "failed", "cancelled", "recovered"):
            self._reference_pending = False
            unsafe = (
                payload.get("cleanup_safe") is False
                or payload.get("recovery_required") is True
            )
            self._recovery_required = unsafe
            self._busy = unsafe
            self._terminal_received = not unsafe
            self._preview_settings = None
            self.view.status.set(
                str(
                    payload.get("error")
                    or payload.get("message")
                    or {
                        "complete": "Slab complete.",
                        "recovered": "Hardware cleanup verified. Preview again.",
                        "failed": "Slab failed.",
                        "cancelled": "Slab cancelled; partial results retained.",
                    }[status]
                )
            )
            if payload.get("visualization_error"):
                self.view.status.set(
                    self.view.status.get()
                    + " Visualization: "
                    + str(payload["visualization_error"])
                )
            elif payload.get("neuroglancer_directory"):
                self.view.status.set(
                    self.view.status.get()
                    + " Neuroglancer visualization saved; use Open Neuroglancer."
                )
            if payload.get("bigstitcher_error"):
                self.view.status.set(
                    self.view.status.get()
                    + " BigStitcher project: "
                    + str(payload["bigstitcher_error"])
                )
            elif payload.get("bigstitcher_directory"):
                self.view.status.set(
                    self.view.status.get()
                    + " BigStitcher project saved: "
                    + str(payload["bigstitcher_directory"])
                )
        self._update_buttons()

    @staticmethod
    def _instrument_summary(report: dict[str, Any]) -> list[str]:
        """Describe resolved bindings without exposing per-frame implementation details."""
        instrument = report["instrument"]
        cameras = (
            [instrument["camera"]]
            if "camera" in instrument
            else [
                path["camera"]
                for name, path in instrument["paths"].items()
                if report.get("path_mode", "interleaved") in ("interleaved", name)
            ]
        )
        lines = [
            "",
            "Instrument: " + instrument["profile_id"],
            *[
                f"Camera: {camera['serial_number']} via {camera['transport']}"
                for camera in cameras
            ],
            "Physical axes: "
            + str(report.get("axis_bindings", instrument["stage"]["axes"])),
            f"Interval: requested {report['nominal_period_ns']/1e6:g} ms; achievable {report['actual_period_ns']/1e6:.3f} ms",
            f"Maximum height span: {instrument['motion']['max_height_span_um']:g} µm",
            f"Additional velocity settling: {report.get('settling_time_ms', 0):g} ms",
            "",
            "Wiring:",
        ]
        lines.extend(
            f"• {row['signal']}: {row['terminal']}" for row in report.get("wiring", [])
        )
        lines.append("Device detection does not verify physical cable connections.")
        return lines

    def _render_preview(self, preview: dict[str, Any]) -> None:
        summary = preview.get("summary", preview)
        diagnostics = preview.get("geometry_diagnostics")
        if isinstance(diagnostics, dict):
            if self._sampling_after_id is not None:
                self.view.popup.after_cancel(self._sampling_after_id)
                self._sampling_after_id = None
            self._render_geometry_feedback(diagnostics)
        count = summary.get("sweep_count", summary.get("total_sweeps", "?"))
        duration = summary.get("imaging_seconds")
        duration_text = (
            f"{duration:.2f}"
            if isinstance(duration, (int, float))
            and not isinstance(duration, bool)
            and math.isfinite(duration)
            else "?"
        )
        passes = summary.get("pass_count", count)
        self.view.preview_summary.set(
            f"{passes} {'pass' if passes==1 else 'passes'} · {count} camera sweeps · "
            f"{summary.get('total_frames', '?')} frames · "
            f"{duration_text} s imaging time · "
            f"{summary.get('total_bytes', '?')} uncompressed bytes\n"
            "Imaging time excludes returns, moves, draining, and storage. "
            "Travel includes overscan; imaging includes padding.\n"
            "Calibrated fast/slow/height bounds: "
            f"{summary.get('role_bounds', 'See sweep table')}\n"
            f"{len(preview.get('blockers', []))} execution blockers; "
            "checked camera settings and qualification details are in Readiness."
        )
        if "free_bytes" in preview:
            self.view.preview_summary.set(
                self.view.preview_summary.get()
                + f"\nRaw images {summary['total_bytes']/1e9:.2f} GB · {preview['free_bytes']/1e9:.2f} GB free at destination"
            )
        if isinstance(diagnostics, dict):
            self.view.preview_summary.set(
                self.view.preview_summary.get() + "\n" + self.view.overlap_summary.get()
            )
        readiness = [
            (
                "Synthetic preview: no physical hardware qualification."
                if preview.get("simulation")
                else (
                    "Physical scope-only profile: installed encoder timing; no optical qualification."
                    if preview.get("execution_allowed")
                    else "Physical acquisition blocked; resolve the listed readiness conditions."
                )
            ),
            "",
            "Execution blockers:",
            *["• " + item for item in preview.get("blockers", [])],
        ]
        if isinstance(diagnostics, dict):
            readiness.extend(
                (
                    "",
                    self.view.sampling_summary.get(),
                    self.view.sampling_details.get(),
                    self.view.overlap_summary.get(),
                    str(diagnostics.get("support_convention", "")),
                )
            )
        schedule = preview.get("camera_schedule")
        if schedule:
            rate = f"{schedule['aggregate_hz']:.6g} Hz combined · {schedule['per_camera_hz']:.6g} Hz per camera"
            self.view.preview_summary.set(rate + "\n" + self.view.preview_summary.get())
            readiness.extend(["", rate])
            for path in schedule["paths"]:
                delay = path["timing"].get("trigger_delay_ns", 0) / 1e6
                motion = path["first_group_relative_motion_um"]
                offsets = ", ".join(
                    f"{'forward' if direction=='1' else 'reverse'} {offset:+.6g} µm"
                    for direction, offset in motion.items()
                )
                readiness.append(
                    f"{path['view_id']} ({path['camera_id']}) · {delay:.5g} ms after encoder · relative fast-axis offset {offsets}"
                )
                if "planned_clearance_ns" in path:
                    readiness.append(
                        f"  Planned clearance to next exposure {path['planned_clearance_ns']/1e6:.4g} ms at minimum period {schedule['minimum_period_ns']/1e6:.5g} ms."
                    )
            if not preview.get("simulation") and len(schedule["paths"]) == 2:
                first, second = schedule["paths"]
                phase_ms = (
                    second["timing"]["trigger_delay_ns"]
                    - first["timing"]["trigger_delay_ns"]
                ) / 1e6
                readiness.extend(
                    [
                        f"Global reset edge · 1 ms nominal exposure · {phase_ms:g} ms between camera triggers.",
                        "Height stays fixed within each pass. Both camera Timing Out 2 ports must already be low.",
                        "Paired volumes, native batches and resume require hardware qualification. Stage limits must stay enabled.",
                        "The relative displacement uses planned speed. Actual exposure gaps are checked against a 1 ms minimum.",
                    ]
                )
        if "native_raster_eligible_count" in summary and (
            not schedule or preview.get("native_raster_execution_enabled")
        ):
            readiness.extend(
                (
                    "",
                    (
                        "Native raster geometry candidates: "
                        f"{summary['native_raster_eligible_count']}."
                    ),
                    (
                        "Native raster selected: hardware row-SYNC counts must "
                        "reconcile before any row is accepted. Scope-only commissioning."
                        if preview.get("native_raster_execution_enabled")
                        else "Native raster needs the installed scope-only profile and "
                        "checked row-SYNC wiring; geometry eligibility alone does not enable it."
                    ),
                )
            )
        report = preview.get("camera_readiness", preview.get("quest_readiness"))
        if isinstance(report, dict):
            if "instrument" in report:
                readiness.extend(self._instrument_summary(report))
            readiness.extend(
                (
                    "",
                    (
                        "Camera checked settings "
                        "(timing units are recorded by the adapter):"
                    ),
                    json.dumps(report, indent=2, ensure_ascii=False),
                )
            )
        else:
            readiness.append("No physical camera readback was requested or available.")
        self.view.show_readiness("\n".join(readiness))
        rows = []
        for sweep in preview.get("sweeps", summary.get("sweeps", []))[:200]:
            rows.append(
                (
                    sweep.get("height_index", ""),
                    (
                        f"{sweep['row_index']} · {sweep['segment_index']+1}/{sweep['segment_count']}"
                        if "segment_count" in sweep
                        else sweep.get("row_index", "")
                    ),
                    sweep.get("view_id", sweep.get("view", "")),
                    sweep.get("channel", ""),
                    sweep.get("frame_count", ""),
                    (
                        f"{sweep.get('fast_start_um', '?')} → "
                        f"{sweep.get('fast_end_um', '?')}"
                    ),
                    (
                        f"{sweep.get('approach_um', '?')} → "
                        f"{sweep.get('departure_um', '?')}"
                    ),
                )
            )
        self.view.show_sweeps(rows)

    def browse_calibration(self) -> None:
        """Choose a path; calibration file reading remains on the worker."""
        path = filedialog.askopenfilename(
            parent=self.view.popup,
            title="Slab calibration",
            filetypes=[("Calibration JSON", "*.json")],
        )
        if path:
            self._calibration_path = ""  # Reload even when the same file was revised.
            self.view.variables["calibration_path"].set(path)
            self.import_calibration()

    def browse_output(self) -> None:
        """Choose a run folder; the model checks new-versus-resume semantics."""
        resume = self.view.variables["resume"].get() == "resume"
        path = filedialog.askdirectory(
            parent=self.view.popup,
            title="Existing run folder" if resume else "Parent folder for a new run",
        )
        if path:
            if not resume:
                path = os.path.join(path, "slab_" + uuid4().hex[:8])
            self.view.variables["output_directory"].set(path)

    def showup(self) -> None:
        """Restore this setup window without replacing an active frozen plan."""
        self.view.popup.deiconify()
        self.view.popup.lift()

    def close_popup(self) -> None:
        """Hide active acquisitions; otherwise release traces and the popup."""
        if self._busy:
            self.view.popup.withdraw()
            return
        self._persist_data_preferences()
        if self._viewer_after_id is not None:
            self.view.popup.after_cancel(self._viewer_after_id)
            self._viewer_after_id = None
        if self._sampling_after_id is not None:
            self.view.popup.after_cancel(self._sampling_after_id)
            self._sampling_after_id = None
        self._closed = True
        for variable, trace in self._traces:
            variable.trace_remove("write", trace)
        self.view.popup.dismiss()
        if getattr(self.parent_controller, "continuous_slab_controller", None) is self:
            del self.parent_controller.continuous_slab_controller
