# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Frozen slab previews and cancellable model-worker acquisition jobs.

The desktop supports deterministic simulation and the restricted installed
encoder profile. Physical execution requires explicit scope-only confirmation,
read-only preflight, exclusive model ownership and verified cleanup.
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, replace
from math import ceil, isfinite
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from navigate.model.frame_pipeline import FrameStream
from navigate.model.slab_manifest import SlabProgress, load_slab_manifest
from navigate.model.sweep_contract import CoordinatorOptions, SweepBackend
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import SyntheticSweepBackend, SyntheticSweepConfig
from navigate.tools.slab_calibration import AxisRoles, SlabCalibration
from navigate.tools.slab_diagnostics import plan_diagnostics
from navigate.tools.slab_geometry import (
    Bounds3D,
    SlabPlan,
    SlabRequest,
    height_positions,
    plan_slab,
    plan_sweep_groups,
)


def _snapshot(value: Any) -> Any:
    return json.loads(json.dumps(value, allow_nan=False))


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _simulated_settings(config: SyntheticSweepConfig) -> dict[str, Any]:
    """Preserve the exact legacy context when optional path bindings are absent."""
    fields = asdict(config)
    if config.timing is None:
        fields.pop("timing")
    else:
        fields["timing"] = config.timing.to_dict()
    if config.camera_id is None:
        fields.pop("camera_id")
    return fields


def _bind_stage_limits(value: dict[str, Any], current: dict[str, Any]) -> None:
    """Snapshot current instrument bounds into a physical planning calibration.

    Absolute limits are configured in Advanced Stage parameters. Calibration
    files retain geometry and historical bounds for standalone reconstruction
    and synthetic planning; physical previews use the current stage settings.
    The normal manual-motion limits toggle does not disable slab preflight.
    """
    stage = current.get("bindings", {}).get("stage")
    if stage is None:
        return  # Standalone backend factories may supply their own calibration.
    calibration = _read_calibration(value)
    roles = value.get("axis_roles") or asdict(calibration.roles)
    fixed_height = "fixed_height_um" in current["profile"]["stage"]
    required = {
        axis
        for role, axis in roles.items()
        if axis is not None and not (role == "height" and fixed_height)
    }
    axes = []
    for axis in calibration.axes:
        if axis.name in required:
            try:
                bounds = (stage[axis.name + "_min"], stage[axis.name + "_max"])
            except KeyError as error:
                raise ValueError(
                    f"Configure absolute limits for {axis.name} in Advanced Stage parameters"
                ) from error
            axis = replace(axis, limits_um=bounds)
        axes.append(axis)
    value["calibration"] = replace(calibration, axes=tuple(axes)).to_dict()


def _read_calibration(value: Mapping[str, Any]) -> SlabCalibration:
    calibration_data = value.get("calibration")
    path = value.get("calibration_path", "")
    if calibration_data is None:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("Import a calibrated slab geometry before previewing")
        with Path(path).expanduser().open("rb") as source:
            content = source.read(4 * 1024 * 1024 + 1)
        if len(content) > 4 * 1024 * 1024:
            raise ValueError("Calibration file exceeds the 4 MiB limit")
        calibration_data = json.loads(content)
    return SlabCalibration.from_dict(calibration_data)


def _pair_storage(
    plan: SlabPlan, settings: Mapping[str, Any]
) -> tuple[int | None, str | None]:
    """Check the raw pixel budget on the selected filesystem before new runs."""
    if not (
        settings.get("backend") == "physical"
        and plan.view_timings
        and settings.get("output_directory")
    ):
        return None, None
    root = Path(settings["output_directory"])
    while not root.exists() and root.parent != root:
        root = root.parent
    try:
        free = shutil.disk_usage(root).free
    except OSError as error:
        return None, f"Cannot check free space on {root}: {error}"
    # Prior attempts still occupy space, but verified completed groups need
    # no new pixels. Never charge a resumed job for the entire volume again.
    if not settings.get("resume") and free < plan.total_bytes:
        return free, (
            f"Raw paired images need {plan.total_bytes/1e9:.2f} GB plus metadata. "
            f"Only {free/1e9:.2f} GB free on {root}."
        )
    return free, None


def _normalize(settings: Mapping[str, Any]) -> tuple[dict[str, Any], SlabPlan]:
    """Read calibration on the worker and validate the entire request."""
    value = _snapshot(dict(settings))
    if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError("Unsupported Continuous Slab settings schema")
    if value.get("backend") not in ("synthetic", "physical"):
        raise ValueError("Select a synthetic or physical backend")
    execution = value.get("scan_execution", "independent")
    if execution not in ("independent", "native"):
        raise ValueError("Unknown row execution mode")
    if execution == "native" and value.get("backend") != "physical":
        raise ValueError(
            "Native raster currently requires the installed physical backend"
        )
    if type(value.get("native_sync_confirmed", False)) is not bool:
        raise TypeError("Native row wiring confirmation must be boolean")
    if type(value.get("resume", False)) is not bool:
        raise ValueError("Resume must be boolean")
    if type(value.get("compress_pixels", False)) is not bool:
        raise TypeError("Pixel compression must be boolean")
    if type(value.get("save_neuroglancer", True)) is not bool:
        raise ValueError("Save Neuroglancer visualization must be boolean")
    if type(value.get("create_bigstitcher_project", False)) is not bool:
        raise ValueError("Create BigStitcher project must be boolean")
    if not isinstance(value.get("request_id"), str) or not value["request_id"]:
        raise ValueError("Preview requires a request identifier")
    if not isinstance(value.get("output_directory", ""), str):
        raise TypeError("Output directory must be a path")
    exposure = value.get("exposure_time_ms", 1.0)
    settling = value.get("settling_time_ms", 0.0)
    if (
        isinstance(settling, bool)
        or not isinstance(settling, (int, float))
        or not isfinite(settling)
        or settling < 0
    ):
        raise ValueError("Additional settling time must be finite and nonnegative")
    if (
        isinstance(exposure, bool)
        or not isinstance(exposure, (int, float))
        or not isfinite(exposure)
        or exposure <= 0
        or round(exposure * 1_000_000) < 1
    ):
        raise ValueError("Common exposure must be positive and at least one nanosecond")
    calibration = _read_calibration(value)
    path = value.get("calibration_path", "")
    request_data = dict(value["request"])
    roles = value.get("axis_roles")
    if roles is not None:
        selected = AxisRoles(**roles)
        if selected.fast != calibration.roles.fast:
            if request_data.get("timing_mode", "encoder") == "encoder":
                raise ValueError(
                    "Changing the encoder fast axis requires a matching calibration"
                )
            calibration = replace(calibration, encoder_step_um=None)
        calibration = replace(calibration, roles=selected)
    optical_geometry = value.get("optical_geometry")
    if optical_geometry is not None:
        from navigate.tools.slab_optical_geometry import OpticalGeometryDocument

        optical = OpticalGeometryDocument.from_dict(optical_geometry)
        calibration = optical.compile(calibration)
        optical_geometry = optical.to_dict()
    mode = value.get("height_mode", "auto")
    if mode == "auto":
        request_data["height_positions_um"] = ()
    elif mode == "range":
        span = value.get("height_range_um")
        if not isinstance(span, list) or len(span) != 3:
            raise ValueError("Height range requires start, end, and step")
        request_data["height_positions_um"] = height_positions(*span)
    elif mode != "list":
        raise ValueError("Select automatic, list, or range height placement")
    elif not request_data.get("height_positions_um"):
        raise ValueError("Explicit height list must not be empty")
    request_data["bounds"] = Bounds3D(**request_data["bounds"])
    request = SlabRequest(**request_data)
    path_settings = {}
    if "path_mode" in value:
        from navigate.config.slab_instrument import SlabInstrument
        from navigate.model.slab_interleaving import compile_path_plan

        if value["backend"] == "physical":
            if settling != 2000:
                raise ValueError("Set velocity settling to 2000 ms for the Quest pair")
        instrument = SlabInstrument.from_dict(value.get("instrument", {}))
        plan, point = compile_path_plan(
            calibration,
            request,
            instrument,
            value["path_mode"],
            exposure,
            optical_geometry,
            physical=value["backend"] == "physical",
            native=value.get("scan_execution") == "native",
        )
        request = plan.request
        path_settings = {
            "path_mode": value["path_mode"],
            "instrument": instrument.to_dict(),
            "instrument_fingerprint": instrument.fingerprint,
            "operating_point": point,
        }
    else:
        plan = plan_slab(calibration, request)
    output = value.get("output_directory", "").strip()
    normalized: dict[str, Any] = {
        **path_settings,
        "schema_version": 1,
        "calibration_path": path,
        "calibration": calibration.to_dict(),
        "axis_roles": asdict(calibration.roles),
        "request": asdict(request),
        "height_mode": mode,
        "height_range_um": value.get("height_range_um") if mode == "range" else None,
        "output_directory": str(Path(output).expanduser().resolve()) if output else "",
        "resume": value.get("resume", False),
        "backend": value["backend"],
        "scan_execution": execution,
        "native_sync_confirmed": value.get("native_sync_confirmed", False),
        "exposure_time_ms": float(exposure),
        "settling_time_ms": float(settling),
        "preview_id": value["request_id"],
        "request_id": value["request_id"],
        "acquisition_id": value.get("acquisition_id") or str(uuid4()),
        "optical_geometry": optical_geometry,
        "compress_pixels": value.get("compress_pixels", False),
        "save_neuroglancer": value.get("save_neuroglancer", True),
        "create_bigstitcher_project": value.get("create_bigstitcher_project", False),
    }
    if "optical_microscope" in value:
        if not isinstance(value["optical_microscope"], str):
            raise ValueError("Optical microscope owner must be a name")
        normalized["optical_microscope"] = value["optical_microscope"]
    if "optical_geometry_source" in value:
        if value["optical_geometry_source"] not in ("calibration", "explicit"):
            raise ValueError("Optical geometry source must be calibration or explicit")
        normalized["optical_geometry_source"] = value["optical_geometry_source"]
    if normalized["resume"]:
        if not output:
            raise ValueError("Choose the existing slab directory to resume")
        manifest = load_slab_manifest(normalized["output_directory"])
        if normalized["compress_pixels"] != manifest.options.compress_pixels:
            raise ValueError("Resume requires the original Zarr compression setting")
        if manifest.plan != plan:
            raise ValueError("Resume geometry differs from the saved slab plan")
        acquisition_id = value.get("acquisition_id")
        if acquisition_id and acquisition_id != manifest.acquisition_id:
            raise ValueError("Resume acquisition identity differs from the saved slab")
        normalized["acquisition_id"] = manifest.acquisition_id
    FrameStream(normalized["acquisition_id"], "preview", 0, "preview")
    return _snapshot(normalized), plan


def _summary(plan: SlabPlan) -> dict[str, Any]:
    """Return bounded preview data; imaging duration excludes moves and disk IO."""
    from navigate.model.devices.APIs.asi.native_raster import native_raster_candidates

    groups = plan_sweep_groups(plan)
    native = native_raster_candidates(plan)
    return _snapshot(
        {
            "sweep_count": len(plan.sweeps),
            "pass_count": len(groups),
            "simultaneous_group_count": (
                0 if plan.view_timings else sum(len(group) > 1 for group in groups)
            ),
            "max_simultaneous_cameras": (
                1 if plan.view_timings else max(map(len, groups))
            ),
            "traversal": plan.request.traversal,
            "sweep_order": plan.request.sweep_order,
            "view_groups": plan.request.view_groups,
            "pass_members": groups[:200],
            "passes_truncated": len(groups) > 200,
            "native_raster_candidate_count": len(native),
            "native_raster_eligible_count": sum(item.eligible for item in native),
            "native_raster_candidates": [item.to_dict() for item in native[:200]],
            "native_raster_candidates_truncated": len(native) > 200,
            "native_raster_execution_enabled": False,
            "total_frames": plan.total_frames,
            "total_bytes": plan.total_bytes,
            "imaging_seconds": plan.imaging_seconds,
            "role_bounds": asdict(plan.role_bounds),
            "sampling": asdict(plan.sampling),
            "geometry_diagnostics": plan_diagnostics(plan),
            "height_positions_um": plan.height_positions_um,
            "slow_positions_um": plan.slow_positions_um,
            "sweeps_truncated": len(plan.sweeps) > 200,
            "sweeps": [
                {
                    "sweep_id": sweep.sweep_id,
                    "height_index": sweep.height_index,
                    "row_index": sweep.row_index,
                    **(
                        {
                            "segment_index": sweep.segment_index,
                            "segment_count": sweep.segment_count,
                        }
                        if hasattr(sweep, "segment_count")
                        else {}
                    ),
                    "view_id": sweep.view.view_id,
                    "channel": sweep.channel,
                    "fast_start_um": sweep.fast_start_um,
                    "fast_end_um": sweep.fast_end_um,
                    "approach_um": sweep.approach_um,
                    "departure_um": sweep.departure_um,
                    "slow_um": sweep.slow_um,
                    "height_um": sweep.height_um,
                    "focus_um": sweep.focus_um,
                    "frame_count": sweep.frame_count,
                }
                for sweep in plan.sweeps[:200]
            ],
        }
    )


class SlabAcquisitionService:
    """Own one preview and one asynchronous job inside the model subprocess.

    Parameters
    ----------
    emit : callable, optional
        Nonblocking event-queue publisher. Observer failures never abort saving.
    active_changed : callable, optional
        Updates model acquisition ownership, including unresolved cleanup.
    camera_readiness : callable, optional
        Idle camera report taking frame period and exposure in ns.
    quest_readiness : callable, optional
        Backward-compatible alias for the camera readiness provider.
    backend_factory : callable, optional
        Constructs a fresh deterministic backend; injectable for fault tests.
    physical_backend_factory : callable, optional
        Constructs an inert installed-device backend from the frozen settings.
        Physical execution remains unavailable when no factory is supplied.
    """

    def __init__(
        self,
        *,
        preview_queue: Any = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
        active_changed: Callable[[bool], None] | None = None,
        quest_readiness: Callable[[int, int], dict[str, Any]] | None = None,
        camera_readiness: Callable[[int, int], dict[str, Any]] | None = None,
        backend_factory: Callable[
            [SyntheticSweepConfig], SyntheticSweepBackend
        ] = SyntheticSweepBackend,
        instrument_configuration: Callable[[], dict[str, Any]] | None = None,
        physical_backend_factory: (
            Callable[[dict[str, Any]], SweepBackend] | None
        ) = None,
    ) -> None:
        self._preview_queue = preview_queue
        self._preview_publisher = None
        self._emit = emit
        self._active_changed = active_changed
        if quest_readiness is not None and camera_readiness is not None:
            raise ValueError("Provide only one camera readiness provider")
        self._camera_readiness = camera_readiness or quest_readiness
        self._backend_factory = backend_factory
        self._physical_backend_factory = physical_backend_factory
        self._instrument_configuration = instrument_configuration
        self._execution_allowed = False
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None
        self._settings: dict[str, Any] | None = None
        self._plan: SlabPlan | None = None
        self._backend: SweepBackend | None = None
        self._preflight_recovery: Callable[[], bool] | None = None
        self._coordinator: SweepCoordinator | None = None
        self._active = False
        self._recovery_required = False
        self._non_device_recovery_errors: tuple[str, ...] = ()
        self._sequence = 0
        self._status: dict[str, Any] = {"status": "idle", "sequence": 0}

    @property
    def busy(self) -> bool:
        """Whether acquisition or unresolved cleanup owns the model."""
        with self._lock:
            return self._active or self._recovery_required

    def _payload(self, operation: str, status: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            self._sequence += 1
            payload = {
                "request_id": (self._settings or {}).get("request_id"),
                "operation": operation,
                "status": status,
                "sequence": self._sequence,
                "preview_generation": (
                    self._preview_publisher.generation
                    if self._preview_publisher
                    else None
                ),
                "preview_error": (
                    self._preview_publisher.error if self._preview_publisher else None
                ),
                **fields,
            }
            self._status = _snapshot(payload)
            return _snapshot(payload)

    def _publish(self, payload: dict[str, Any]) -> None:
        if self._emit is not None:
            try:
                self._emit(_snapshot(payload))
            except Exception:
                logging.getLogger(__name__).debug(
                    "Slab UI notification failed; the journal remains authoritative",
                    exc_info=True,
                )

    def failure(
        self, command: str, error: Exception, settings: Any = None
    ) -> dict[str, Any]:
        """Report a rejected command separately from an unknown RPC outcome."""
        with self._lock:
            previous = self._status
            payload = self._payload(
                command.removeprefix("slab_"),
                "failed",
                error=str(error),
                request_id=(
                    settings.get("request_id")
                    if isinstance(settings, Mapping)
                    else (self._settings or {}).get("request_id")
                ),
                cleanup_safe=not self.busy,
                recovery_required=self.busy,
            )
            if self.busy:
                self._status = previous
            return payload

    def import_calibration(self, settings: Mapping[str, Any]) -> dict[str, Any]:
        """Load roles and views independently of not-yet-valid specimen bounds."""
        with self._lock:
            if self.busy:
                raise RuntimeError("Stop the slab before importing a calibration")
            self._plan = None
            self._settings = None
            value = _snapshot(dict(settings))
            if not isinstance(value.get("request_id"), str) or not value["request_id"]:
                raise ValueError("Calibration import requires a request identifier")
            calibration = _read_calibration(value)
            self._settings = {"request_id": value["request_id"]}
            return self._payload(
                "calibration",
                "calibration",
                calibration=calibration.to_dict(),
                calibration_path=value.get("calibration_path", ""),
            )

    def capture_reference(
        self,
        settings: Mapping[str, Any],
        read_positions: Callable[[], Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Capture fresh motor references without moving or changing optical geometry.

        Parameters
        ----------
        settings : Mapping[str, Any]
            Frozen calibration, selected axis roles, microscope and request ID.
        read_positions : Callable
            Fresh device reader returning absolute ``<axis>_pos`` coordinates.

        Returns
        -------
        dict[str, Any]
            Detached calibration response with a new specimen identity.
        """
        with self._lock:
            if self.busy:
                raise RuntimeError(
                    "Stop the slab before capturing a specimen reference"
                )
            self._plan = None
            self._settings = None
            value = _snapshot(dict(settings))
            if not isinstance(value.get("request_id"), str) or not value["request_id"]:
                raise ValueError("Reference capture requires a request identifier")
            calibration = _read_calibration(value)
            roles = AxisRoles(**value["axis_roles"])
            required = {axis for axis in asdict(roles).values() if axis is not None}
            if not required.issubset(axis.name for axis in calibration.axes):
                raise ValueError("Selected axes must belong to the loaded calibration")
            positions = read_positions()
            references = {}
            for name in required:
                position = positions.get(name + "_pos")
                if (
                    isinstance(position, bool)
                    or not isinstance(position, (int, float))
                    or not isfinite(position)
                ):
                    raise ValueError(f"No finite fresh position for stage axis {name}")
                references[name] = float(position)
            calibration = replace(
                calibration,
                calibration_id="specimen-" + uuid4().hex,
                axes=tuple(
                    (
                        replace(axis, reference_um=references[axis.name])
                        if axis.name in references
                        else axis
                    )
                    for axis in calibration.axes
                ),
            )
            self._settings = {"request_id": value["request_id"]}
            return self._payload(
                "reference",
                "calibration",
                calibration=calibration.to_dict(),
                microscope=value.get("microscope"),
            )

    def _retain_preflight_failure(
        self,
        error: Exception,
        *,
        operation: str,
        request_id: str | None,
    ) -> None:
        """Retain uncertain readback cleanup without treating no sessions as proof."""
        if getattr(error, "recovery_required", False) is not True:
            return
        self._recovery_required = True
        if self._settings is None:
            self._settings = {"request_id": request_id}
        self._execution_allowed = False
        recovery = getattr(error, "recover", None)
        self._preflight_recovery = recovery if callable(recovery) else None
        self._non_device_recovery_errors = (
            () if self._preflight_recovery else ("preflight: " + str(error),)
        )
        if self._active_changed is not None:
            self._active_changed(True)
        self._payload(
            operation,
            "failed",
            request_id=request_id,
            error=str(error),
            cleanup_safe=False,
            recovery_required=True,
            message="Readback cleanup requires recovery before further acquisition",
        )

    def _installed(self, settings: Mapping[str, Any]) -> dict[str, Any]:
        """Select the installed profile, independently of caller-supplied routes."""
        if self._instrument_configuration is None:
            raise ValueError("Select a version-2 camera path profile")
        current = self._instrument_configuration()
        if "path_mode" in settings and current.get("pair_profile") is not None:
            return {**current, "profile": current["pair_profile"]}
        return current

    def preview(self, settings: Mapping[str, Any]) -> dict[str, Any]:
        """Freeze geometry and settings without moving, arming, or creating output."""
        with self._lock:
            if self.busy:
                raise RuntimeError("Stop the active slab before creating a new preview")
            # A failed replacement preview must invalidate the previous token too.
            self._backend = None
            self._preflight_recovery = None
            self._non_device_recovery_errors = ()
            self._settings = None
            self._plan = None
            self._execution_allowed = False
            requested = _snapshot(dict(settings))
            if "path_mode" in requested:
                if requested.get("backend") == "physical":
                    if "instrument" in requested or not self._instrument_configuration:
                        raise ValueError(
                            "Caller-supplied profiles are synthetic only. Install the Quest pair on the microscope."
                        )
                    if (
                        requested.get("scope_only") is not True
                        or requested.get("native_sync_confirmed") is not True
                    ):
                        raise ValueError(
                            "Confirm scope-only illumination and Tiger row-SYNC wiring before physical pairing"
                        )
                elif "instrument" not in requested:
                    requested["instrument"] = self._installed(requested)["profile"]
            elif (
                isinstance(requested.get("instrument"), dict)
                and requested["instrument"].get("schema_version") == 2
            ):
                raise ValueError("A dual-path profile requires an explicit path_mode")
            configured_profile = (
                requested.get("backend") == "physical"
                and self._physical_backend_factory is not None
                and requested.get("scope_only") is True
            )
            instrument = point = owner = None
            if configured_profile:
                from navigate.config.slab_instrument import SlabInstrument

                if self._instrument_configuration is None:
                    raise ValueError(
                        "Configure the microscope's continuous_slab instrument profile first"
                    )
                current = self._installed(requested)
                owner = current["microscope"]
                instrument = SlabInstrument.from_dict(current["profile"])
                if "path_mode" in requested:
                    instrument.require_quest_pair()
                    requested["instrument"] = instrument.to_dict()
                else:
                    instrument.require_physical()
                _bind_stage_limits(requested, current)
                # Resolve normal-distance requests and encoder-grid rounding
                # before selecting a qualified mechanical operating point.
                _, requested_plan = _normalize(requested)
                point = instrument.operating_point(
                    requested["request"]["frame_rate_hz"],
                    requested["exposure_time_ms"],
                    spacing_um=requested_plan.sampling.mechanical_spacing_um,
                )
                requested["request"]["frame_rate_hz"] = (
                    point["speed_um_s"] / point["spacing_um"]
                )
            normalized, plan = _normalize(requested)
            normalized["scope_only"] = requested.get("scope_only") is True
            if instrument is not None:
                if (
                    "path_mode" not in normalized
                    and normalized.get("optical_geometry") is not None
                ):
                    selected_views = {s.view.view_id for s in plan.sweeps}
                    serial = instrument.to_dict()["camera"]["serial_number"]
                    for view in normalized["optical_geometry"]["views"]:
                        if (
                            view["view_id"] in selected_views
                            and view["camera_identity"]
                            and view["camera_identity"] != serial
                        ):
                            raise ValueError(
                                f"Optical camera identity for {view['view_id']} "
                                "does not match the configured slab camera"
                            )
                normalized.update(
                    instrument=instrument.to_dict(),
                    instrument_microscope=owner,
                    instrument_fingerprint=instrument.fingerprint,
                    operating_point=point,
                    instrument_bindings=current.get("bindings", {}),
                )
            blockers = []
            readiness = None
            if normalized["backend"] == "synthetic":
                backend, coordinator = self._execution(plan, normalized)
                coordinator.preflight(plan)
                del backend
            else:
                if not configured_profile:
                    blockers.append(
                        "Physical slab acquisition remains unqualified: no installed backend"
                        if self._physical_backend_factory is None
                        else "Confirm scope-only wiring before installed physical preflight"
                    )
                    if self._camera_readiness is not None:
                        try:
                            readiness = self._camera_readiness(
                                round(1e9 / plan.sampling.frame_rate_hz),
                                round(normalized["exposure_time_ms"] * 1e6),
                            )
                        except Exception as error:
                            self._retain_preflight_failure(
                                error,
                                operation="preview",
                                request_id=normalized["request_id"],
                            )
                            raise
                        blockers.extend(readiness.get("blockers", []))
                else:
                    backend, coordinator = self._execution(plan, normalized)
                    self._backend = backend
                    try:
                        coordinator.preflight(plan)
                        readiness = backend.confirmed_context()
                        normalized["resolved_instrument_fingerprint"] = readiness[
                            "instrument_fingerprint"
                        ]
                    except Exception as error:
                        self._retain_preflight_failure(
                            error,
                            operation="preview",
                            request_id=normalized["request_id"],
                        )
                        raise
            free, storage_error = _pair_storage(plan, normalized)
            if storage_error:
                blockers.append(storage_error)
            self._execution_allowed = not blockers
            self._settings = normalized
            self._plan = plan
            preview = _summary(plan)
            if free is not None:
                preview["free_bytes"] = free
            if plan.view_timings:
                from navigate.config.slab_instrument import SlabInstrument
                from navigate.model.slab_interleaving import timing_report

                preview["camera_schedule"] = timing_report(
                    plan,
                    normalized["path_mode"],
                    SlabInstrument.from_dict(normalized["instrument"]),
                )
                preview["interleaved_pass_count"] = (
                    preview["pass_count"]
                    if normalized["path_mode"] == "interleaved"
                    else 0
                )
            if normalized.get("scan_execution") == "native":
                preview["native_raster_execution_enabled"] = not blockers
                if not blockers:
                    preview["pass_count"] = len(backend.execution_groups(plan))
                    if normalized.get("path_mode") == "interleaved":
                        preview["interleaved_pass_count"] = preview["pass_count"]
            preview.update(
                normalized_settings=_snapshot(normalized),
                execution_allowed=not blockers,
                blockers=blockers,
                camera_readiness=readiness,
                # Preserve the phase-7 preview field for older consumers.
                quest_readiness=readiness,
                simulation=normalized["backend"] == "synthetic",
            )
            return self._payload("preview", "preview", preview=preview)

    def _execution(
        self, plan: SlabPlan, settings: dict[str, Any]
    ) -> tuple[SweepBackend, SweepCoordinator]:
        if settings["backend"] == "physical":
            if (
                self._physical_backend_factory is None
                or settings.get("scope_only") is not True
            ):
                raise ValueError("Physical slab acquisition remains unqualified")
            if settings["resume"] and settings.get("path_mode") != "interleaved":
                raise ValueError(
                    "Physical resume remains unqualified; choose a new run folder"
                )
            from navigate.model.sweep_coordinator import threaded_sweep_writer

            current = (
                self._installed(settings) if self._instrument_configuration else None
            )
            if (
                current is None
                or current["microscope"] != settings.get("instrument_microscope")
                or _canonical(current["profile"])
                != _canonical(settings.get("instrument"))
                or _canonical(current.get("bindings", {}))
                != _canonical(settings.get("instrument_bindings", {}))
            ):
                raise ValueError("Instrument configuration changed; preview again")
            backend = self._physical_backend_factory(settings)
            if settings["resume"]:
                from navigate.model.slab_manifest import validate_pair_resume

                saved = load_slab_manifest(settings["output_directory"])
                validate_pair_resume(saved)
                backend.restore_resume_windows(saved.confirmed_context)
            frozen_identity = settings.get("resolved_instrument_fingerprint")
            if (
                frozen_identity is not None
                and backend.instrument.fingerprint != frozen_identity
            ):
                raise ValueError("Connected instrument identity changed; preview again")
            settling_seconds = settings.get("settling_time_ms", 0.0) / 1000
            duration = 2 * settling_seconds + max(
                abs(s.departure_um - s.approach_um) / s.speed_um_s for s in plan.sweeps
            )
            if getattr(backend, "native_raster", False):
                groups = backend.execution_groups(plan)
                duration = max(
                    2
                    * sum(
                        abs(plan.sweeps[i].departure_um - plan.sweeps[i].approach_um)
                        / plan.sweeps[i].speed_um_s
                        + 2 * settling_seconds
                        for i in g
                    )
                    + abs(plan.sweeps[g[-1]].slow_um - plan.sweeps[g[0]].slow_um) / 100
                    for g in groups
                )
            elif plan.view_timings:
                # The Tiger returns to the start even for a single line.
                # Both camera tasks remain armed until that return is idle.
                # Budget a return at imaging speed, as for a native row.
                # The fixed cleanup allowance alone cannot cover long lines.
                duration *= 2
            paired = len(plan.view_timings) == 2
            compress_pixels = settings.get("compress_pixels", False)
            # Give each compressed stream headroom for transient storage stalls.
            # Poll both cameras frequently while draining a backlog. The pool
            # owns the queued frames, so the writer needs no second pixel copy.
            ring, pool = (16, 10) if paired else (32, 16)
            buffered_pair = paired and compress_pixels
            if buffered_pair:
                ring, pool = 32, 64
            options = CoordinatorOptions(
                compress_pixels=compress_pixels,
                ring_capacity=ring,
                pool_capacity=pool,
                writer_capacity=pool,
                max_batch_frames=4 if buffered_pair else 64,
                max_buffer_bytes=(4 if buffered_pair else 1) * 1024**3,
                sweep_timeout_ns=max(60_000_000_000, ceil((duration + 30) * 1e9)),
                drain_timeout_ns=30_000_000_000,
                writer_close_timeout_s=30.0,
            )
            return backend, SweepCoordinator(
                backend,
                options,
                writer_factory=threaded_sweep_writer,
                allow_physical=True,
            )
        config = SyntheticSweepConfig(
            exposure_ns=round(settings["exposure_time_ms"] * 1e6)
        )
        if plan.view_timings:
            from navigate.config.slab_instrument import SlabInstrument
            from navigate.model.synthetic_multiview import SyntheticMultiViewBackend

            if self._backend_factory is not SyntheticSweepBackend:
                raise ValueError("Timed camera paths require the multiview simulator")
            instrument = SlabInstrument.from_dict(settings["instrument"])
            timings = dict(plan.view_timings)
            backend = SyntheticMultiViewBackend(
                config,
                view_configs={
                    path["view_id"]: replace(
                        config,
                        timing=timings[path["view_id"]],
                        camera_id=path["camera"]["serial_number"],
                    )
                    for path in instrument.paths_for(settings["path_mode"])
                },
                retain_stage_position=True,
                retain_diagnostics=False,
            )
        elif (
            plan.request.view_groups and self._backend_factory is SyntheticSweepBackend
        ):
            from navigate.model.synthetic_multiview import SyntheticMultiViewBackend

            backend = SyntheticMultiViewBackend(config, retain_stage_position=True)
        elif self._backend_factory is SyntheticSweepBackend and (
            plan.request.traversal != "unidirectional"
            or plan.request.sweep_order != "channel_view_row"
        ):
            backend = SyntheticSweepBackend(config, retain_stage_position=True)
        else:
            backend = self._backend_factory(config)
        # Deadline includes the longest complete approach/imaging/departure trip.
        duration = max(
            abs(sweep.departure_um - sweep.approach_um) / sweep.speed_um_s
            for sweep in plan.sweeps
        )
        options = CoordinatorOptions(
            compress_pixels=settings.get("compress_pixels", False),
            sweep_timeout_ns=max(60_000_000_000, ceil((duration + 10) * 1e9)),
        )
        if plan.view_timings:
            # Two 4096 x 2304 uint16 cameras fit the shared budget with
            # four ring and four staging slots each. Virtual writes are synchronous.
            options = replace(
                options, ring_capacity=4, pool_capacity=4, writer_capacity=4
            )
        return backend, SweepCoordinator(backend, options)

    def start(self, settings: Mapping[str, Any]) -> dict[str, Any]:
        """Start exactly the last previewed snapshot and return promptly for cancel."""
        with self._lock:
            if self.busy:
                raise RuntimeError("A slab already owns acquisition or needs recovery")
            if (
                self._settings is None
                or self._plan is None
                or _canonical(dict(settings)) != _canonical(self._settings)
            ):
                raise ValueError(
                    "Slab settings changed; preview again before acquiring"
                )
            frozen = self._settings
            plan = self._plan
            if not self._execution_allowed:
                raise ValueError(
                    "Physical slab acquisition remains unqualified; preview blockers must be resolved"
                )
            if not frozen["output_directory"]:
                raise ValueError("Choose a new output directory before acquiring")
            if not frozen["resume"] and Path(frozen["output_directory"]).exists():
                raise FileExistsError(
                    "Slab output exists; choose resume or a new directory"
                )
            _, storage_error = _pair_storage(plan, frozen)
            if storage_error:
                raise ValueError(storage_error)
            from uuid import uuid4
            from navigate.model.slab_preview import SlabPreviewPublisher

            self._preview_publisher = SlabPreviewPublisher(
                self._preview_queue, frozen["request_id"], uuid4().hex
            )
            backend, coordinator = self._execution(plan, frozen)
            coordinator.preview_publisher = self._preview_publisher
            self._backend, self._coordinator = backend, coordinator
            try:
                coordinator.preflight(plan)
            except Exception as error:
                self._execution_allowed = False
                self._plan = None
                self._retain_preflight_failure(
                    error, operation="acquire", request_id=frozen["request_id"]
                )
                raise
            self._cancel.clear()
            self._active = True
            try:
                if self._active_changed is not None:
                    self._active_changed(True)
                initial = self._payload(
                    "acquire",
                    "running",
                    total_sweeps=len(plan.sweeps),
                    simulation=frozen["backend"] == "synthetic",
                    output_directory=frozen["output_directory"],
                )
                self._worker = threading.Thread(
                    target=self._run,
                    args=(plan, frozen, backend, coordinator),
                    name="continuous-slab",
                    daemon=True,
                )
                self._worker.start()
            except Exception:
                self._active = False
                self._worker = None
                if self._active_changed is not None:
                    self._active_changed(False)
                raise
            return initial

    def _run(
        self,
        plan: SlabPlan,
        settings: dict[str, Any],
        backend: SweepBackend,
        coordinator: SweepCoordinator,
    ) -> None:
        previous: tuple[str, int, str] | None = None
        last_event = 0.0
        # Filesystem queries may block on an external volume. Neither the
        # camera drain loop nor the Tk event loop waits on this sampler.
        stop_space = threading.Event()
        free_bytes: int | None = None
        total_frames = plan.total_frames

        def watch_storage() -> None:
            nonlocal free_bytes
            root = Path(settings["output_directory"])
            while not stop_space.is_set():
                try:
                    free_bytes = shutil.disk_usage(
                        root if root.exists() else root.parent
                    ).free
                except OSError:
                    free_bytes = None
                stop_space.wait(2)

        def progress(value: SlabProgress) -> None:
            nonlocal previous, last_event
            key = (value.sweep_id, value.attempt_id, value.status)
            now = time.monotonic()
            if key != previous or now - last_event >= 0.1:
                fields = value.to_dict()
                if value.telemetry is not None:
                    live = fields["telemetry"]
                    live["free_bytes"] = free_bytes
                    remaining = (
                        total_frames - live["completed_frames"] - sum(live["cameras"])
                    )
                    live["imaging_seconds_left"] = max(0, remaining) / (
                        len(live["cameras"]) * plan.sampling.frame_rate_hz
                    )
                fields["sweep_status"] = fields.pop("status")
                self._publish(self._payload("acquire", "progress", **fields))
                previous, last_event = key, now

        status = "failed"
        error = None
        complete_sweeps = 0
        recovery_required = False
        neuroglancer_directory = None
        bigstitcher_directory = None
        bigstitcher_error = None
        bigstitcher_status = (
            "skipped"
            if settings.get("create_bigstitcher_project", False)
            else "disabled"
        )
        visualization_error = None
        visualization_status = (
            "skipped" if settings.get("save_neuroglancer", True) else "disabled"
        )
        # Ephemeral GUI tokens and output location are not acquisition settings.
        requested = {
            "backend": settings["backend"],
            "exposure_time_ms": settings["exposure_time_ms"],
            "uniform_exposure_across_channels": True,
        }
        # The plan already freezes the geometry needed to reproduce feedback.
        # Derived reports and optional viewer/project choices must not enter
        # acquisition identity: legacy cancelled scans must remain resumable,
        # including when a user changes only post-acquisition output choices.
        if settings.get("optical_geometry") is not None:
            requested["optical_geometry"] = _snapshot(settings["optical_geometry"])
        if settings.get("scan_execution") == "native":
            requested["scan_execution"] = "native"
        if plan.view_timings:
            for key in (
                "path_mode",
                "instrument",
                "instrument_fingerprint",
                "operating_point",
            ):
                requested[key] = settings[key]
        if settings["backend"] == "physical":
            # Absent/zero retains the identity of earlier zero-settling runs.
            if settings.get("settling_time_ms", 0):
                requested["settling_time_ms"] = settings["settling_time_ms"]
            requested.update(
                {
                    key: settings[key]
                    for key in (
                        "instrument",
                        "instrument_microscope",
                        "instrument_bindings",
                        "instrument_fingerprint",
                        "operating_point",
                    )
                }
            )
        simulation = settings["backend"] == "synthetic"
        confirmed = {"simulation": simulation}
        try:
            confirmed.update(
                {
                    "synthetic_config": _simulated_settings(backend.config),
                    "physical_camera_settings_confirmed": False,
                }
                if simulation
                else backend.confirmed_context()
            )
            if getattr(backend, "retain_stage_position", False):
                confirmed["retain_stage_position"] = True
            if simulation and (
                plan.request.view_groups
                or callable(getattr(backend, "configuration_for", None))
            ):
                configuration_for = getattr(
                    backend, "configuration_for", lambda _view: backend.config
                )
                confirmed["synthetic_view_configs"] = {
                    sweep.view.view_id: _simulated_settings(
                        configuration_for(sweep.view.view_id)
                    )
                    for sweep in plan.sweeps
                }
            if getattr(backend, "physical_interleaved", False):
                threading.Thread(
                    target=watch_storage, name="slab-storage", daemon=True
                ).start()
            result = coordinator.run_slab(
                plan,
                settings["output_directory"],
                settings["acquisition_id"],
                cancelled=self._cancel.is_set,
                progress=progress,
                requested_context=requested,
                confirmed_context=confirmed,
                resume=settings["resume"],
            )
            status = (
                "complete"
                if result.complete
                else ("cancelled" if result.cancelled else "failed")
            )
            complete_sweeps = len(
                {
                    attempt.stream.sweep_id
                    for attempt in result.attempts
                    if attempt.complete
                }
            )
            failures = [attempt for attempt in result.attempts if not attempt.complete]
            if failures and status == "failed":
                error = failures[-1].error or "A sweep did not complete"
            recovery_required = any(
                attempt.cleanup_errors for attempt in result.attempts
            )
            if status == "cancelled" and recovery_required:
                error = "Slab cancelled"
            device_cleanup = {
                "inhibit_outputs",
                "stop_stage",
                "stop_camera",
                "restore_camera",
                "restore_daq",
                "restore_stage",
                "restore_polling",
                "finalize_position",
            }
            self._non_device_recovery_errors = tuple(
                item
                for attempt in result.attempts
                for item in attempt.cleanup_errors
                # Group cleanup labels include a camera/shared owner, whereas
                # single-row labels contain only the operation. Classify the
                # operation in both cases; writer ownership remains distinct.
                if item.partition(":")[0].partition(" (")[0] not in device_cleanup
            )
        except Exception as exc:  # noqa: BLE001 - retain any failed worker outcome
            error = str(exc)
        finally:
            stop_space.set()
            if (
                not simulation
                and backend.sessions
                and Path(settings["output_directory"]).is_dir()
            ):
                try:
                    from navigate.model.slab_manifest import _atomic_json

                    _atomic_json(
                        Path(settings["output_directory"]) / "hardware-evidence.json",
                        backend.confirmed_context(),
                    )
                except Exception as evidence_error:
                    status = "failed"
                    error = (
                        error or f"Cannot persist hardware evidence: {evidence_error}"
                    )
            recovery_required = recovery_required or any(
                not session.restored for session in backend.sessions
            )
            if (
                status == "complete"
                and not recovery_required
                and settings.get("save_neuroglancer", True)
            ):
                try:
                    from navigate.model.slab_neuroglancer import export_neuroglancer

                    neuroglancer_directory = str(
                        export_neuroglancer(
                            settings["output_directory"],
                            optical_geometry=settings.get("optical_geometry"),
                        )
                    )
                    visualization_status = "complete"
                except Exception as visualization_exception:
                    # Image acquisition and its committed manifest remain valid
                    # if an optional, reproducible visualization export fails.
                    visualization_error = str(visualization_exception)
                    visualization_status = "failed"
                    logging.getLogger(__name__).exception(
                        "Slab completed but Neuroglancer export failed"
                    )
            if (
                status == "complete"
                and not recovery_required
                and settings.get("create_bigstitcher_project", False)
            ):
                try:
                    from navigate.model.slab_bdv_project import (
                        export_bigstitcher_project,
                    )

                    bigstitcher_directory = str(
                        export_bigstitcher_project(settings["output_directory"])
                    )
                    bigstitcher_status = "complete"
                except Exception as project_exception:
                    # Project publication is optional metadata, never a hardware
                    # cleanup failure or grounds to discard a successful scan.
                    bigstitcher_error = str(project_exception)
                    bigstitcher_status = "failed"
                    logging.getLogger(__name__).exception(
                        "Slab completed but BigStitcher project publication failed"
                    )
            with self._lock:
                self._active = False
                self._recovery_required = recovery_required
                if self._active_changed is not None:
                    self._active_changed(recovery_required)
                self._plan = None  # Every subsequent run requires a fresh preview.
                payload = self._payload(
                    "acquire",
                    status,
                    error=error,
                    complete_sweeps=complete_sweeps,
                    total_sweeps=len(plan.sweeps),
                    output_directory=settings["output_directory"],
                    simulation=simulation,
                    cleanup_safe=not recovery_required,
                    recovery_required=recovery_required,
                    neuroglancer_directory=neuroglancer_directory,
                    visualization_error=visualization_error,
                    visualization_status=visualization_status,
                    bigstitcher_directory=bigstitcher_directory,
                    bigstitcher_status=bigstitcher_status,
                    bigstitcher_error=bigstitcher_error,
                    message=(
                        "Recovery required before further acquisition"
                        if recovery_required
                        else None
                    ),
                )
            self._publish(payload)

    def cancel(self) -> dict[str, Any]:
        """Request bounded coordinator cancellation without waiting on a worker."""
        with self._lock:
            if not self._active:
                return self.query_status()
            self._cancel.set()
            return self._payload("cancel", "cancelling")

    def recover(self) -> dict[str, Any]:
        """Retry verified device cleanup on a worker; never clear ownership blindly."""
        with self._lock:
            if self._active:
                raise RuntimeError("Wait for acquisition or recovery to finish")
            if not self._recovery_required:
                return self.query_status()
            if self._preflight_recovery is None and (
                self._backend is None
                or not callable(getattr(self._backend, "recover", None))
            ):
                raise RuntimeError(
                    "No recoverable backend is available; device recovery remains required"
                )
            self._active = True
            initial = self._payload(
                "recover", "recovering", recovery_required=True, cleanup_safe=False
            )
            self._worker = threading.Thread(
                target=self._run_recovery, name="slab-recovery", daemon=True
            )
            try:
                self._worker.start()
            except Exception:
                self._active = False
                self._worker = None
                raise
            return initial

    def _run_recovery(self) -> None:
        error = None
        safe = False
        try:
            if self._preflight_recovery is not None:
                safe = self._preflight_recovery() is True
            else:
                safe = self._backend.recover() is True and all(
                    session.restored for session in self._backend.sessions
                )
            if self._non_device_recovery_errors:
                safe = False
                raise RuntimeError(
                    "Hardware cleanup cannot resolve retained writer/coordinator ownership: "
                    + "; ".join(self._non_device_recovery_errors)
                )
            if not safe:
                raise RuntimeError("Device cleanup remains unconfirmed")
        except Exception as exc:
            error = str(exc)
        settings = self._settings or {}
        if (
            settings.get("backend") == "physical"
            and self._backend is not None
            and self._backend.sessions
        ):
            try:
                from navigate.model.slab_manifest import _atomic_json

                output = Path(settings["output_directory"])
                if not output.is_dir():
                    raise RuntimeError("The acquisition output folder is unavailable")
                _atomic_json(
                    output / "hardware-recovery.json",
                    {
                        "request_id": settings.get("request_id"),
                        "completed_at_unix_ns": time.time_ns(),
                        "cleanup_safe": safe,
                        "error": error,
                        "hardware": self._backend.confirmed_context(),
                    },
                )
            except Exception as persistence_error:
                error = (error + "; " if error else "") + (
                    "Recovery record could not be saved; retry Recover hardware: "
                    + str(persistence_error)
                )
                safe = False
        with self._lock:
            self._active = False
            self._recovery_required = not safe
            if safe:
                self._preflight_recovery = None
            self._plan = None
            self._execution_allowed = False
            if self._active_changed is not None:
                self._active_changed(not safe)
            payload = self._payload(
                "recover",
                "recovered" if safe else "failed",
                error=error,
                cleanup_safe=safe,
                recovery_required=not safe,
                message=(
                    "Hardware cleanup verified. Preview again before acquisition."
                    if safe
                    else "Recovery required before further acquisition"
                ),
            )
        self._publish(payload)

    def query_status(self) -> dict[str, Any]:
        """Confirm idle ownership after an acquire RPC with an unknown outcome."""
        with self._lock:
            if not self.busy and self._status["status"] in (
                "idle",
                "calibration",
                "preview",
            ):
                return self._payload(
                    "status",
                    "idle",
                    cleanup_safe=True,
                    recovery_required=False,
                    message="No slab acquisition is active",
                )
            return self.status()

    def status(self) -> dict[str, Any]:
        """Return a detached latest snapshot without camera or disk IO."""
        with self._lock:
            return _snapshot(self._status)

    def join(self, timeout: float = 5.0) -> bool:
        """Wait at shutdown; false means resources must remain owned."""
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout)
        return (worker is None or not worker.is_alive()) and not self.busy
