"""Idle model-side routing for optional stage servo settings."""

from typing import Any

from navigate.model.devices.stage.servo import StageServoSettings
from navigate.tools.common_dict_tools import update_stage_dict


def require_idle_stages(model: Any) -> None:
    """Exclude active acquisition and retained slab ownership from stage settings."""
    model._require_slab_idle()
    scopes = (
        *model.microscopes.values(),
        *getattr(model, "virtual_microscopes", {}).values(),
    )
    if model.is_acquiring or any(
        getattr(getattr(scope, "camera", None), "is_acquiring", False)
        for scope in scopes
    ):
        raise RuntimeError(
            "Stop acquisition before inspecting or changing stage settings"
        )


def stage_servo_settings(model: Any, request: dict[str, Any]) -> dict[str, Any]:
    """Resolve only existing devices and return detached readbacks or errors.

    Parameters
    ----------
    model : Model
        Hardware-owning model process, called on the serialized model worker.
    request : dict
        Microscope, axis, request ID and explicit servo operation.

    Returns
    -------
    dict
        Selection-tagged capabilities, settings and error details.
    """
    result = {
        "microscope": request.get("microscope"),
        "request_id": request.get("request_id"),
        "axis": request.get("axis"),
        "available_axes": [],
        "error": None,
    }
    try:
        stages = model.microscopes[request["microscope"]].stages
        result["available_axes"] = [
            axis
            for axis, stage in stages.items()
            if isinstance(stage, StageServoSettings)
        ]
        # Capability discovery is local metadata, so an active acquisition must
        # not hide the popup's controls and prevent a later explicit refresh.
        if request.get("operation", "read") == "discover":
            return result
        if request.get("operation") in {"home_status", "home_stop", "home_recover"}:
            axis = request.get("axis")
            if axis not in result["available_axes"]:
                raise ValueError("Selected stage does not provide homing controls")
            result.update(stages[axis].servo_settings(request))
            homing = result.get("homing", {})
            if homing and not homing["active"] and not model.is_acquiring:
                # Homing changes the reference coordinates even when optional
                # idle polling is disabled. Refresh the active stage display
                # through the normal model-to-Tk event path, without moving it.
                try:
                    positions = model.get_stage_position(require_fresh=True)
                    update_stage_dict(model, positions)
                    model.event_queue.put(("update_stage", positions))
                except Exception as error:
                    homing["position_error"] = str(error)
                    model.event_queue.put(
                        (
                            "warning",
                            f"Hardware homing cleanup finished, but position refresh failed: {error}",
                        )
                    )
            return result
        require_idle_stages(model)
        axis = request.get("axis")
        if axis not in result["available_axes"]:
            raise ValueError("Selected stage does not provide servo preset controls")
        result.update(stages[axis].servo_settings(request))
    except Exception as error:
        result["error"] = str(error)
    return result
