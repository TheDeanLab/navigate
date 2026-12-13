# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Atomic, narrowly scoped persistence of an accepted optical calibration."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import stat
import tempfile

import yaml


def _target_zoom(microscopes: dict, name: str) -> tuple[str, dict, dict]:
    """Resolve independent zoom settings for the target and affected descendants.

    Parameters
    ----------
    microscopes : dict
        Microscope entries read directly from the configuration file.
    name : str
        Runtime microscope name, without the optional inheritance suffix.

    Returns
    -------
    tuple[str, dict, dict]
        Original YAML key, detached target zoom mapping, and original effective
        zoom mappings keyed by affected descendant YAML keys. Inheritance follows
        the loader's whole-device rule; a child zoom entry replaces its parent's.
    """
    entries = {}
    for raw_name in microscopes:
        child, separator, suffix = raw_name.partition("(")
        if separator and ")" in suffix:
            child, parent = child.strip(), suffix.split(")", 1)[0].strip()
        else:
            child, parent = raw_name, None
        entries.setdefault(child, []).append((raw_name, parent))

    def resolve(current: str) -> tuple[list[str], dict]:
        """Return the raw inheritance path ending at the effective zoom device."""
        path, visited = [], set()
        while current is not None:
            if current in visited:
                raise ValueError("Microscope zoom settings have cyclic inheritance.")
            visited.add(current)
            matches = entries.get(current, [])
            if len(matches) != 1:
                raise ValueError(
                    f"Microscope {current!r} is missing or ambiguous in the configuration file."
                )
            raw_name, parent = matches[0]
            path.append(raw_name)
            if "zoom" in microscopes[raw_name]:
                return path, deepcopy(microscopes[raw_name]["zoom"])
            current = parent
        raise ValueError("A microscope has no zoom settings in the configuration file.")

    target_path, target_zoom = resolve(name)
    target_key = target_path[0]
    descendants = {}
    for child in entries:
        if child == name:
            continue
        path, zoom = resolve(child)
        if target_key in path[1:]:
            descendants[path[0]] = zoom
    return target_key, target_zoom, descendants


def save_pixel_size_calibration(path: str | os.PathLike, measurement: dict) -> dict:
    """Merge an accepted measurement into the configuration loaded at startup.

    Parameters
    ----------
    path : str or os.PathLike
        Active configuration file, including custom startup paths.
    measurement : dict
        Complete model result with frozen settings and unbinned pixel size.

    Returns
    -------
    dict
        Saved provenance. Exceptions leave the previous file intact.

    Notes
    -----
    Read the file again to preserve unrelated saved settings. A temporary file
    in the same directory is flushed before atomic replacement. The caller
    updates live configuration only after this operation succeeds.
    """
    result = measurement["result"]
    value = float(result["pixel_size_um"])
    if not result["acceptable"] or not math.isfinite(value) or value <= 0:
        raise ValueError("Only a successful calibration can be accepted.")
    settings = measurement["settings"]
    destination = Path(path).resolve(strict=True)
    original = destination.read_bytes()
    config = yaml.safe_load(original)
    microscopes = config["microscopes"]
    target_key, zoom, descendants = _target_zoom(microscopes, settings["microscope"])
    if settings["zoom"] not in zoom["pixel_size"]:
        raise ValueError(
            "The calibration target is missing from the configuration file."
        )
    provenance = {
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "method": "stage_translation_common_reference_v1",
        "units": "um_per_unbinned_pixel",
        "settings": settings,
        "binning": measurement["binning"],
        "result": result,
    }
    zoom["pixel_size"][settings["zoom"]] = value
    zoom.setdefault("pixel_size_calibration", {})[settings["zoom"]] = provenance
    # A child can inherit its entire zoom device, and YAML aliases can share
    # either the zoom or microscope mapping. Detach the target at both levels.
    target = deepcopy(microscopes[target_key])
    target["zoom"] = zoom
    config["microscopes"] = {**microscopes, target_key: target}
    # Retain every other microscope's effective scale across application restarts,
    # including children that previously inherited this target's zoom device.
    for child_key, original_zoom in descendants.items():
        child = deepcopy(microscopes[child_key])
        child["zoom"] = original_zoom
        config["microscopes"][child_key] = child
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            yaml.safe_dump(config, stream, sort_keys=False, allow_unicode=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, stat.S_IMODE(destination.stat().st_mode))
        if destination.read_bytes() != original:
            raise RuntimeError(
                "Configuration changed while saving; accept again after reviewing it."
            )
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return provenance
