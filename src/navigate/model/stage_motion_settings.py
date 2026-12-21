"""Idle settings on existing stage connections, with no hardware discovery."""

from __future__ import annotations

from dataclasses import replace
import math
from typing import Any

from navigate.config.stage_settings import velocity_limits
from navigate.model.devices.stage.motion import MotionSetting, StageMotionSettings
from navigate.model.stage_servo_settings import require_idle_stages


def _read_fields(
    fields: dict[str, MotionSetting], axis: str, config: dict
) -> dict[str, Any]:
    """Isolate unsupported commands and failed readbacks to individual entries."""
    result = {}
    for name, field in fields.items():
        try:
            value = float(field.read())
            if not math.isfinite(value) or value < 0:
                raise ValueError("Invalid controller readback")
            result[name] = dict(
                value=value,
                unit=field.unit,
                note=field.note,
                warning=field.warning,
                minimum=field.minimum,
                maximum=field.maximum,
            )
        except Exception as error:
            result[name] = {"error": str(error) or "Read failed"}
    if "value" in result.get("velocity", {}):
        # Keep the device range separate so saved limits can be widened or
        # cleared in the GUI without sending another hardware request.
        field = fields["velocity"]
        speed = result["velocity"]
        speed["device"] = dict(
            minimum=field.minimum,
            maximum=field.maximum,
            integer=field.integer,
            simulated=field.simulated,
            warning=field.warning,
        )
        try:
            speed.update(velocity_limits(axis, config, speed["device"]))
        except ValueError as error:
            speed["error"] = str(error)
    return result


def _validate_changes(
    fields: dict[str, MotionSetting], before: dict[str, Any], request: dict[str, Any]
) -> dict[str, float]:
    """Validate the entire edit and compare against fresh controller readings."""
    changes = dict(request["changes"])
    if not changes or not changes.keys() <= fields.keys():
        raise ValueError("Select a supported stage setting")
    for name, value in changes.items():
        current = before[name]
        if "error" in current or current != request["expected"].get(name):
            raise RuntimeError("Settings changed or unavailable. Refresh and review.")
        field = replace(
            fields[name], minimum=current["minimum"], maximum=current["maximum"]
        )
        field.validate(value)
        changes[name] = field.normalize(value)
        field.validate(changes[name])
        if current["warning"] and request.get("confirmed") is not True:
            raise ValueError(current["warning"])
    return changes


def _verify(
    fields: dict[str, MotionSetting],
    changes: dict[str, float],
    before: dict[str, Any],
    after: dict[str, Any],
) -> None:
    """Check edited values and detect unexpected changes to other settings."""
    for name, prior in before.items():
        if "value" not in prior:
            continue
        value = changes.get(name, prior["value"])
        actual = after[name].get("value")
        if actual is None:
            raise RuntimeError(f"Could not verify {name}.")
        if name in changes:
            field = fields[name]
            if field.readback_matches and field.readback_matches(value, actual):
                # Device display precision must never relax configured bounds.
                replace(
                    field, minimum=prior["minimum"], maximum=prior["maximum"]
                ).validate(actual)
                continue
        if not math.isclose(value, actual, rel_tol=1e-12):
            if name not in changes:
                raise RuntimeError(
                    f"Controller also changed {name} from {value} to {actual}."
                )
            raise RuntimeError(
                f"Controller reported {actual} for {name}, requested {value}."
            )


def stage_motion_settings(model: Any, request: dict[str, Any]) -> dict[str, Any]:
    """Read the selected microscope or apply one explicitly edited row.

    Parameters
    ----------
    model : Model
        Hardware owner, called on the serialized model worker.
    request : dict
        Microscope, selection token, operation and optional reviewed axis edit.

    Returns
    -------
    dict
        Detached per-axis settings, units and any read or write failures.
    """
    result = dict(
        microscope=request.get("microscope"),
        request_id=request.get("request_id"),
        axis=request.get("axis"),
        axes={},
        error=None,
    )
    try:
        require_idle_stages(model)
        stages = model.microscopes[request["microscope"]].stages
        operation = request["operation"]
        if operation not in ("read", "apply"):
            raise ValueError("Unknown stage motion operation")
        applying = operation == "apply"
        selected = [request["axis"]] if applying else stages
        for axis in selected:
            stage = stages[axis]
            if not isinstance(stage, StageMotionSettings):
                if applying:
                    raise ValueError("Stage does not support motion settings")
                result["axes"][axis] = {}
                continue
            try:
                with stage.motion_settings(axis) as fields:
                    config = getattr(stage, "stage_configuration", {})
                    before = _read_fields(fields, axis, config)
                    result["axes"][axis] = before
                    if not applying:
                        continue
                    changes = _validate_changes(fields, before, request)
                    try:
                        for name, value in changes.items():
                            if value != before[name]["value"]:
                                fields[name].write(value)
                    finally:
                        # Even a failed second write can leave the first one applied.
                        result["axes"][axis] = _read_fields(fields, axis, config)
                    _verify(fields, changes, before, result["axes"][axis])
            except Exception as error:
                if applying:
                    raise
                result["axes"][axis] = {"error": str(error)}
    except Exception as error:
        result["error"] = str(error) or "Stage settings unavailable"
    return result
