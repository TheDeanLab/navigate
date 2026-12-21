"""Shared stage settings and validation for the model and GUI."""

import math
from typing import Any

#: Fallback bounds in micrometers when a GUI configuration is unavailable.
DEFAULT_STAGE_EDITOR_BOUNDS = (-1_000_000.0, 1_000_000.0)


def stage_editor_bounds(gui: Any) -> tuple[float, float]:
    """Return linear coordinate entry bounds in micrometers for Stage Limits.

    Older GUI configurations may omit either or both bounds. These settings
    only affect editing and must never replace microscope travel limits.
    """
    defaults = DEFAULT_STAGE_EDITOR_BOUNDS
    settings = gui.get("stage_limits", {})
    if not hasattr(settings, "get"):
        return defaults
    low = settings.get("min", defaults[0])
    high = settings.get("max", defaults[1])
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (low, high)):
        return defaults
    return (low, high) if low < high else defaults


def stage_position_polling_supported(
    stage_configuration: Any, synthetic_hardware: bool = False
) -> bool:
    """Return whether a microscope contains a stage supported by idle polling.

    Parameters
    ----------
    stage_configuration : mapping
        Stage section, containing one hardware mapping or a list of mappings.
        Multiprocessing manager proxies are also accepted.
    synthetic_hardware : bool
        Whether Virtual Devices mode replaces the configured hardware.

    Returns
    -------
    bool
        True for synthetic, built-in ASI, or Zaber stage configurations. Other devices
        in a mixed configuration remain unpolled.
    """
    hardware = stage_configuration.get("hardware", [])
    if hasattr(hardware, "get"):
        hardware = [hardware]
    for device in hardware:
        if synthetic_hardware:
            return True
        name = str(device.get("type", ""))
        # Match the built-in startup aliases without admitting unrelated plugins.
        if name.lower().startswith("synthetic"):
            return True
        name = name.removesuffix("Stage")
        manufacturer, _, kind = name.rpartition(".")
        if (not manufacturer or manufacturer == "asi") and kind in {
            "ASI",
            "MS2000",
            "MFC2000",
        }:
            return True
        if manufacturer == "synthetic" and kind == "Synthetic":
            return True
        if (not manufacturer or manufacturer == "zaber") and kind == "Zaber":
            return True
    return False


def velocity_limits(axis: str, config: dict, device: dict) -> dict:
    """Intersect configured limits with the controller's representable range.

    Parameters
    ----------
    axis : str
        Logical stage axis.
    config : dict
        Stage configuration containing any operator-defined bounds.
    device : dict
        Native bounds and velocity capabilities reported by the driver.

    Returns
    -------
    dict
        Effective minimum, maximum and any warning required before a write.
    """
    low = device["minimum"]
    high = device["maximum"]
    missing = []
    for suffix, label in (("min", "minimum"), ("max", "maximum")):
        key = f"{axis}_velocity_{suffix}"
        if key not in config:
            missing.append(label)
            continue
        bound = config[key]
        if type(bound) not in (float, int) or not math.isfinite(bound) or bound <= 0:
            raise ValueError(
                f"Enter a positive, finite {label} velocity for {axis.upper()}."
            )
        if suffix == "min":
            low = max(low, bound) if low is not None else bound
        else:
            high = min(high, bound) if high is not None else bound
    if device["integer"]:
        low = math.ceil(low) if low is not None else 1
        high = math.floor(high) if high is not None else None
    if low is not None and high is not None and low > high:
        raise ValueError(f"No valid velocity range for {axis.upper()}")
    warning = device["warning"]
    if missing and not device["simulated"]:
        warning += (
            f"No {' or '.join(missing)} velocity configured for this load. "
            "Have you checked the speed against the stage and load specifications?"
        )
    return dict(minimum=low, maximum=high, warning=warning)
