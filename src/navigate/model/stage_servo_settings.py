"""Idle model-side routing for optional stage servo settings."""

from typing import Any

from navigate.model.devices.stage.servo import StageServoSettings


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
                "Stop acquisition before inspecting or changing stage servo settings"
            )
        axis = request.get("axis")
        if axis not in result["available_axes"]:
            raise ValueError("Selected stage does not provide servo preset controls")
        result.update(stages[axis].servo_settings(request))
    except Exception as error:
        result["error"] = str(error)
    return result
