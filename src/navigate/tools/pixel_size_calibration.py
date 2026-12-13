# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Atomic, narrowly scoped persistence of an accepted optical calibration."""

from __future__ import annotations

from copy import copy, deepcopy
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
    # Reuse startup's templates rather than persisting an incomplete zoom device.
    from navigate.config.preload_rules.configuration import (
        _missing_device_section,
        _synthetic_device_templates,
    )

    default_zoom = None

    def zoom_or_default(value: object) -> dict:
        """Match startup's replacement of absent/empty required devices."""
        nonlocal default_zoom
        if _missing_device_section(value):
            if default_zoom is None:
                default_zoom = _synthetic_device_templates()["zoom"]
            return deepcopy(default_zoom)
        if not isinstance(value, dict):
            raise ValueError("Microscope zoom settings must be a mapping.")
        return deepcopy(value)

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
                return path, zoom_or_default(microscopes[raw_name]["zoom"])
            current = parent
        return path, zoom_or_default(None)

    target_path, target_zoom = resolve(name)
    target_key = target_path[0]
    descendants = {}
    for child in entries:
        if child == name:
            continue
        # Only descendants of the target can be affected. An unrelated device
        # may not have a zoom section at all.
        try:
            path, zoom = resolve(child)
        except ValueError:
            continue
        if target_key in path[1:]:
            descendants[path[0]] = zoom
    return target_key, target_zoom, descendants


class _SourceLoader(yaml.FullLoader):
    """Retain alias locations as well as normal PyYAML source marks."""

    def compose_node(self, parent: yaml.Node | None, index: object) -> yaml.Node:
        """Compose a node without losing the source span of an alias."""
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent):
            original = super().compose_node(parent, index)
            node = copy(original)
            node.start_mark, node.end_mark = event.start_mark, event.end_mark
            node.source_alias = event.anchor
            node.source_original = original
            node.source_anchor = None
            return node
        node = super().compose_node(parent, index)
        node.source_anchor = getattr(event, "anchor", None)
        return node


def _replace_yaml_values(source: str, original: dict, updated: dict) -> str:
    """Patch changed YAML values while retaining all unrelated source text.

    Source spans keep comments, quoting, tags, line endings and spacing intact.
    An alias whose anchor changes is expanded with its previous value so that
    changing one microscope cannot silently change another. Only inserted or
    replaced values are serialized; the document is never dumped wholesale.
    """
    root = yaml.compose(source, Loader=_SourceLoader)
    tokens = list(yaml.scan(source))
    edits: list[tuple[int, int, str]] = []
    changed_anchors: set[str] = set()
    newline = "\r\n" if "\r\n" in source else "\n"

    def dump(value: object, flow: bool = False) -> str:
        """Use the same tag vocabulary accepted by the startup FullLoader."""
        text = yaml.dump(
            value,
            Dumper=yaml.Dumper,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=flow,
            width=1_000_000,
        )
        return text.removesuffix("...\n").rstrip("\n").replace("\n", newline)

    def content_end(node: yaml.Node) -> int:
        """Find the last value token, excluding following comments and siblings."""
        if (
            getattr(node, "source_alias", None)
            or not isinstance(node, (yaml.MappingNode, yaml.SequenceNode))
            or node.flow_style
        ):
            return node.end_mark.index
        children = (
            [v for _, v in node.value]
            if isinstance(node, yaml.MappingNode)
            else node.value
        )
        return max(content_end(child) for child in children)

    def patch(node: yaml.Node, before: object, after: object) -> None:
        """Collect nonoverlapping replacements and mapping-key insertions."""
        if before == after:
            return
        anchor = getattr(node, "source_anchor", None)
        if anchor:
            changed_anchors.add(anchor)
        if (
            not getattr(node, "source_alias", None)
            and isinstance(node, yaml.MappingNode)
            and isinstance(before, dict)
            and isinstance(after, dict)
            and before.keys() <= after.keys()
        ):
            entries = {
                (
                    "<<"
                    if key.tag == "tag:yaml.org,2002:merge"
                    else yaml.load(yaml.serialize(key), Loader=yaml.FullLoader)
                ): value
                for key, value in node.value
            }
            additions = {}
            for key, value in after.items():
                if key in before and before[key] == value:
                    continue
                if key in entries:
                    patch(entries[key], before.get(key), value)
                else:
                    additions[key] = value
            if additions:
                if node.flow_style:
                    insertion = dump(additions, flow=True)[1:-1]
                    if node.value:
                        trailing_comma = any(
                            isinstance(token, yaml.FlowEntryToken)
                            and node.value[-1][1].end_mark.index
                            <= token.start_mark.index
                            < node.end_mark.index - 1
                            for token in tokens
                        )
                        insertion = (" " if trailing_comma else ", ") + insertion
                    location = node.end_mark.index - 1
                else:
                    indentation = node.value[0][0].start_mark.column
                    location = content_end(node)
                    if location and source[location - 1] != "\n":
                        line_end = source.find("\n", location)
                        location = len(source) if line_end == -1 else line_end + 1
                    insertion = "".join(
                        " " * indentation + line + newline
                        for line in dump(additions).splitlines()
                    )
                    if location and source[location - 1] != "\n":
                        insertion = newline + insertion
                edits.append((location, location, insertion))
            return
        # Flow form also replaces aliases safely without changing the containing
        # line, its indentation, or an inline comment after the value.
        edits.append(
            (node.start_mark.index, node.end_mark.index, dump(after, flow=True))
        )

    patch(root, original, updated)

    def preserve_aliases(node: yaml.Node) -> None:
        """Detach unchanged references to any anchor modified by the patch."""
        alias = getattr(node, "source_alias", None)
        if alias:
            start, end = node.start_mark.index, node.end_mark.index
            if alias in changed_anchors and not any(
                a <= start and end <= b for a, b, _ in edits
            ):
                value = yaml.load(
                    yaml.serialize(node.source_original), Loader=yaml.FullLoader
                )
                edits.append((start, end, dump(value, flow=True)))
            return
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                preserve_aliases(key)
                preserve_aliases(value)
        elif isinstance(node, yaml.SequenceNode):
            for value in node.value:
                preserve_aliases(value)

    preserve_aliases(root)
    for start, end, replacement in sorted(edits, reverse=True):
        source = source[:start] + replacement + source[end:]
    # Refuse a write if unusual YAML syntax made a source edit ambiguous.
    if yaml.load(source, Loader=yaml.FullLoader) != updated:
        raise ValueError("Could not safely update this configuration's YAML layout.")
    return source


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
    source = original.decode("utf-8")
    config = yaml.load(source, Loader=yaml.FullLoader)
    updated = deepcopy(config)
    microscopes = config["microscopes"]
    target_key, zoom, descendants = _target_zoom(microscopes, settings["microscope"])
    pixel_sizes = zoom.get("pixel_size")
    if not isinstance(pixel_sizes, dict):
        pixel_sizes = {}
    positions = zoom.get("position")
    if not isinstance(positions, dict) or not positions:
        positions = {"N/A": 0}
    if settings["zoom"] not in pixel_sizes and settings["zoom"] not in positions:
        raise ValueError(
            "The calibration target is missing from the configuration file."
        )
    zoom["pixel_size"] = pixel_sizes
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
    updated["microscopes"] = {**microscopes, target_key: target}
    # Retain every other microscope's effective scale across application restarts,
    # including children that previously inherited this target's zoom device.
    for child_key, original_zoom in descendants.items():
        child = deepcopy(microscopes[child_key])
        child["zoom"] = original_zoom
        updated["microscopes"][child_key] = child
    saved_source = _replace_yaml_values(source, config, updated)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(saved_source)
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
