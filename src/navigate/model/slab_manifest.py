# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Versioned slab geometry and durable, conservative execution journals.

Hashes protect metadata, frame identities and validity masks. Compressed frames
carry an additional decoded-pixel CRC checked on resume and read. These records do
not qualify physical hardware or turn a raw-data checkpoint into safe execution.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
import zarr

from navigate.model.frame_pipeline import FrameIssue, FrameReconciliation, FrameStream
from navigate.model.slab_compression import FrameIntegrity, pixel_codec
from navigate.model.sweep_contract import (
    CoordinatorOptions,
    SweepAttemptResult,
    SweepCapabilities,
    SweepSpec,
)
from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_geometry import Bounds3D, SlabPlan, SlabRequest, plan_slab
from navigate.tools.slab_reconstruction import SweepTiming

_SCHEMA = "navigate.slab_acquisition"
_MAX_JSON_BYTES = 128 * 1024 * 1024


def _canonical(value: Any) -> str:
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _object(value: Any, keys: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise ValueError(f"Invalid {name} fields")
    return dict(value)


def _version(value: Any) -> None:
    if type(value) is not int or value != 1:
        raise ValueError("Unsupported slab manifest schema version")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def _read_json(path: Path) -> Any:
    with path.open("rb") as source:
        raw = source.read(_MAX_JSON_BYTES + 1)
    if len(raw) > _MAX_JSON_BYTES:
        raise ValueError("Slab metadata exceeds its bounded file size")
    value = json.loads(raw, object_pairs_hook=_unique_object)
    _canonical(value)  # Reject nonfinite JSON constants throughout the document.
    return value


def _atomic_json(path: Path, value: Any) -> None:
    """Sync and atomically replace a journal, then sync its directory if supported.

    Windows Python cannot open directories with the CRT file API. It retains
    file fsync and atomic replacement, but lacks this portable guarantee of
    directory-entry durability across a power loss.
    """
    payload = (_canonical(value) + "\n").encode("utf-8")
    if len(payload) > _MAX_JSON_BYTES:
        raise ValueError("Slab metadata exceeds its bounded file size")
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=".manifest-",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _attempt_path(root: Path, relative: str) -> Path:
    """Keep every attempt component inside its root without symbolic ancestors."""
    candidate = root
    for component in Path(relative).parts:
        candidate /= component
        if candidate.is_symlink():
            raise ValueError("Attempt paths cannot contain symbolic directories")
    return candidate


def plan_to_dict(plan: SlabPlan) -> dict[str, Any]:
    """Serialize all calibrated geometry, placements, timing and valid regions."""
    if not isinstance(plan, SlabPlan):
        raise TypeError("Expected SlabPlan")
    geometry = asdict(plan)
    del geometry["calibration"]
    del geometry["request"]
    # Keep pre-interleaving plan hashes stable, including cancelled runs.
    if plan.view_timings:
        geometry["view_timings"] = {
            name: timing.to_dict() for name, timing in plan.view_timings
        }
    else:
        del geometry["view_timings"]
    request = asdict(plan.request)
    # Preserve phase-7/8 manifest identities for the original default schedule.
    # Optional phase-9 fields have exactly one canonical representation.
    for name, default in (
        ("traversal", "unidirectional"),
        ("sweep_order", "channel_view_row"),
        ("view_groups", ()),
        ("segment_frames", None),
    ):
        if request.get(name, default) == default:
            request.pop(name, None)
    return {
        "schema_version": 1,
        "calibration": plan.calibration.to_dict(),
        "request": request,
        "geometry": geometry,
    }


def plan_from_dict(value: Mapping[str, Any]) -> SlabPlan:
    """Reconstruct a plan and verify every stored coordinate against its inputs."""
    fields = _object(
        value, {"schema_version", "calibration", "request", "geometry"}, "slab plan"
    )
    _version(fields["schema_version"])
    calibration = SlabCalibration.from_dict(fields["calibration"])
    request_fields = dict(fields["request"])
    request_fields["bounds"] = Bounds3D(**request_fields["bounds"])
    geometry = fields["geometry"]
    if not isinstance(geometry, Mapping) or not isinstance(
        geometry.get("view_timings", {}), Mapping
    ):
        raise ValueError("Invalid slab geometry or camera timings")
    timings = {
        view: SweepTiming.from_dict(raw)
        for view, raw in geometry.get("view_timings", {}).items()
    }
    plan = plan_slab(
        calibration, SlabRequest(**request_fields), view_timings=timings or None
    )
    if _canonical(plan_to_dict(plan)) != _canonical(fields):
        raise ValueError("Stored slab geometry differs from its calibration/request")
    return plan


def plan_fingerprint(plan: SlabPlan) -> str:
    """Return a deterministic digest of the entire versioned immutable plan."""
    return _digest(plan_to_dict(plan))


def _result_from_dict(value: Mapping[str, Any]) -> SweepAttemptResult:
    fields = dict(value)
    fields["stream"] = FrameStream(**fields["stream"])
    if fields["reconciliation"] is not None:
        report = dict(fields["reconciliation"])
        report["stream"] = FrameStream(**report["stream"])
        report["issues"] = tuple(FrameIssue(**issue) for issue in report["issues"])
        fields["reconciliation"] = FrameReconciliation(**report)
    return SweepAttemptResult(**fields)


@dataclass(frozen=True)
class SlabProgress:
    """Worker observation; received and saved counts refer to the current attempt."""

    acquisition_id: str
    sweep_id: str
    attempt_id: int
    height_index: int
    row_index: int
    sweep_index: int
    total_sweeps: int
    received_frames: int
    saved_frames: int
    expected_frames: int
    status: str
    telemetry: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        FrameStream(self.acquisition_id, self.sweep_id, self.attempt_id, "progress")
        for name in (
            "height_index",
            "row_index",
            "sweep_index",
            "received_frames",
            "saved_frames",
            "expected_frames",
            "total_sweeps",
        ):
            value = getattr(self, name)
            minimum = 1 if name in ("expected_frames", "total_sweeps") else 0
            if type(value) is not int or value < minimum:
                raise ValueError(f"Invalid progress {name}")
        if (
            self.saved_frames > self.received_frames
            or self.sweep_index >= self.total_sweeps
        ):
            raise ValueError("Inconsistent progress counts or sweep index")
        if not isinstance(self.status, str) or not self.status.strip():
            raise ValueError("Progress status must be nonempty")

    def to_dict(self) -> dict[str, Any]:
        """Return a detached event payload suitable for the model event queue."""
        event = asdict(self)
        if self.telemetry is None:
            event.pop("telemetry")
        return event


@dataclass(frozen=True)
class ManifestAttempt:
    """One reserved stream, with execution and raw-data outcomes kept separate."""

    sweep_index: int
    stream: FrameStream
    relative_path: str
    result: SweepAttemptResult | None = None
    metadata_hashes: tuple[tuple[str, str], ...] = ()
    raw_checkpointed: bool = False
    raw_complete: bool = False

    def __post_init__(self) -> None:
        if type(self.sweep_index) is not int or self.sweep_index < 0:
            raise ValueError("Attempt sweep index must be nonnegative")
        if not isinstance(self.stream, FrameStream):
            raise TypeError("Attempt requires a FrameStream")
        if (
            self.relative_path
            != f"sweep-{self.sweep_index:06d}/attempt-{self.stream.attempt_id:03d}"
        ):
            raise ValueError("Attempt path does not match its identity")
        if self.result is not None and (
            not isinstance(self.result, SweepAttemptResult)
            or self.result.stream != self.stream
        ):
            raise ValueError("Execution result belongs to another attempt")
        hashes = tuple(tuple(pair) for pair in self.metadata_hashes)
        seen = set()
        for pair in hashes:
            if len(pair) != 2:
                raise ValueError("Metadata hash entries need a filename and digest")
            name, digest = pair
            if (
                not isinstance(name, str)
                or Path(name).is_absolute()
                or ".." in Path(name).parts
                or not name
                or name in seen
                or not isinstance(digest, str)
                or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
            ):
                raise ValueError("Invalid metadata hash entry")
            seen.add(name)
        object.__setattr__(self, "metadata_hashes", hashes)
        if not isinstance(self.raw_checkpointed, bool) or not isinstance(
            self.raw_complete, bool
        ):
            raise TypeError("Raw checkpoint flags must be boolean")
        if self.raw_complete and not self.raw_checkpointed:
            raise ValueError("Raw completion requires a checkpoint")
        if self.result is None and (
            hashes or self.raw_checkpointed or self.raw_complete
        ):
            raise ValueError("Pending attempt cannot claim saved execution evidence")

    @property
    def execution_complete(self) -> bool:
        """Require both completed execution and a complete raw-data checkpoint."""
        return (
            self.result is not None
            and self.result.complete
            and self.raw_checkpointed
            and self.raw_complete
        )


@dataclass(frozen=True)
class SlabManifest:
    """Frozen acquisition identity and ordered attempt history.

    Context is retained as canonical JSON internally; exposed mappings are
    detached copies, so callers cannot change a saved or resumed identity.
    """

    plan: SlabPlan
    options: CoordinatorOptions
    acquisition_id: str
    capabilities: tuple[SweepCapabilities, ...]
    requested_context_json: str = "{}"
    confirmed_context_json: str = "{}"
    attempts: tuple[ManifestAttempt, ...] = ()
    cancelled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.plan, SlabPlan) or not isinstance(
            self.options, CoordinatorOptions
        ):
            raise TypeError("Manifest requires a frozen plan and coordinator options")
        FrameStream(self.acquisition_id, "manifest", 0, "manifest")
        for name, record_type in (
            ("capabilities", SweepCapabilities),
            ("attempts", ManifestAttempt),
        ):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, record_type) for value in values):
                raise TypeError(f"Invalid manifest {name}")
            object.__setattr__(self, name, values)
        if len(self.capabilities) != len(self.plan.sweeps):
            raise ValueError("Capabilities must cover every planned sweep")
        for name in ("requested_context_json", "confirmed_context_json"):
            value = json.loads(getattr(self, name), object_pairs_hook=_unique_object)
            if not isinstance(value, dict):
                raise TypeError("Acquisition context must be a JSON object")
            object.__setattr__(self, name, _canonical(value))
        if not isinstance(self.cancelled, bool):
            raise TypeError("Manifest cancellation must be boolean")

    @property
    def requested_context(self) -> dict[str, Any]:
        """Return a detached requested-settings snapshot."""
        return json.loads(self.requested_context_json)

    @property
    def confirmed_context(self) -> dict[str, Any]:
        """Return detached readbacks; absence is never treated as confirmation."""
        return json.loads(self.confirmed_context_json)

    @property
    def pixel_integrity(self) -> str:
        """Describe the integrity policy encoded in the writer options."""
        return "decoded_crc32" if self.options.compress_pixels else "not_hashed"

    def _identity(self) -> dict[str, Any]:
        return {
            "acquisition_id": self.acquisition_id,
            "plan": plan_to_dict(self.plan),
            # Preserve the original identity of all uncompressed manifests.
            "options": {
                key: value
                for key, value in asdict(self.options).items()
                if key != "compress_pixels" or value
            },
            "capabilities": [
                {
                    key: value
                    for key, value in asdict(item).items()
                    if key != "exposure_feedback_required" or value is not False
                }
                for item in self.capabilities
            ],
            "requested_context": self.requested_context,
            "confirmed_context": self.confirmed_context,
        }

    @property
    def identity_hash(self) -> str:
        """Bind plan, options, identities, capabilities and both setting snapshots."""
        return _digest(self._identity())

    def to_dict(self) -> dict[str, Any]:
        """Return versioned data with whole-document and immutable identity hashes."""
        payload = {
            "schema": _SCHEMA,
            "schema_version": 1,
            **self._identity(),
            "identity_hash": self.identity_hash,
            "attempts": [asdict(attempt) for attempt in self.attempts],
            "cancelled": self.cancelled,
            "pixel_integrity": self.pixel_integrity,
            "journal_file": "slab_journal.json",
        }
        return {"payload": payload, "sha256": _digest(payload)}


def _new_manifest(
    plan: SlabPlan,
    options: CoordinatorOptions,
    acquisition_id: str,
    capabilities: tuple[SweepCapabilities, ...],
    requested_context: Mapping[str, Any] | None,
    confirmed_context: Mapping[str, Any] | None,
) -> SlabManifest:
    FrameStream(acquisition_id, "manifest", 0, "manifest")
    if len(capabilities) != len(plan.sweeps):
        raise ValueError("Capabilities must cover every planned sweep")
    contexts = []
    for context in (requested_context, confirmed_context):
        if context is not None and not isinstance(context, Mapping):
            raise TypeError("Acquisition context must be a JSON object")
        contexts.append(_canonical(dict(context) if context is not None else {}))
    return SlabManifest(plan, options, acquisition_id, capabilities, *contexts)


def load_slab_manifest(path: str | Path) -> SlabManifest:
    """Read and validate geometry and journal integrity without executing hardware."""
    location = Path(path)
    if location.is_dir():
        location = location / "slab_manifest.json"
    envelope = _object(_read_json(location), {"payload", "sha256"}, "manifest envelope")
    payload = envelope["payload"]
    if _digest(payload) != envelope["sha256"]:
        raise ValueError("Slab manifest integrity hash does not match")
    fields = _object(
        payload,
        {
            "schema",
            "schema_version",
            "acquisition_id",
            "plan",
            "options",
            "capabilities",
            "requested_context",
            "confirmed_context",
            "identity_hash",
            "attempts",
            "cancelled",
            "pixel_integrity",
            "journal_file",
        },
        "manifest",
    )
    _version(fields["schema_version"])
    if fields["schema"] != _SCHEMA or fields["journal_file"] != "slab_journal.json":
        raise ValueError("Unsupported slab manifest schema or pixel integrity claim")
    if not isinstance(fields["cancelled"], bool):
        raise TypeError("Manifest cancellation must be boolean")
    manifest = _new_manifest(
        plan_from_dict(fields["plan"]),
        CoordinatorOptions(**fields["options"]),
        fields["acquisition_id"],
        tuple(SweepCapabilities(**item) for item in fields["capabilities"]),
        fields["requested_context"],
        fields["confirmed_context"],
    )
    if fields["pixel_integrity"] != manifest.pixel_integrity:
        raise ValueError("Unsupported slab manifest schema or pixel integrity claim")
    if manifest.identity_hash != fields["identity_hash"]:
        raise ValueError("Slab identity hash does not match")
    # Geometry is written once; only the smaller attempt journal is replaced
    # at lifecycle checkpoints, avoiding a full plan rewrite for every row.
    journal = _object(
        _read_json(location.parent / "slab_journal.json"),
        {"payload", "sha256"},
        "journal envelope",
    )
    if _digest(journal["payload"]) != journal["sha256"]:
        raise ValueError("Slab journal integrity hash does not match")
    state = _object(
        journal["payload"],
        {"schema_version", "identity_hash", "attempts", "cancelled"},
        "slab journal",
    )
    _version(state["schema_version"])
    if state["identity_hash"] != manifest.identity_hash:
        raise ValueError("Slab journal belongs to another acquisition")
    if not isinstance(state["cancelled"], bool):
        raise TypeError("Journal cancellation must be boolean")
    attempts = []
    seen: set[FrameStream] = set()
    for item in state["attempts"]:
        record = dict(item)
        record["stream"] = FrameStream(**record["stream"])
        if record["result"] is not None:
            record["result"] = _result_from_dict(record["result"])
        record["metadata_hashes"] = tuple(
            tuple(pair) for pair in record["metadata_hashes"]
        )
        attempt = ManifestAttempt(**record)
        index, stream = attempt.sweep_index, attempt.stream
        if type(index) is not int or not 0 <= index < len(manifest.plan.sweeps):
            raise ValueError("Attempt references an unknown sweep")
        expected = FrameStream(
            manifest.acquisition_id,
            str(manifest.plan.sweeps[index].sweep_id),
            stream.attempt_id,
            manifest.capabilities[index].camera_id,
        )
        if stream != expected or stream in seen:
            raise ValueError("Attempt identity is inconsistent or reused")
        if (
            attempt.relative_path
            != f"sweep-{index:06d}/attempt-{stream.attempt_id:03d}"
        ):
            raise ValueError("Attempt path does not match its identity")
        if attempt.result is not None and attempt.result.stream != stream:
            raise ValueError("Execution result belongs to another attempt")
        if not isinstance(attempt.raw_checkpointed, bool) or not isinstance(
            attempt.raw_complete, bool
        ):
            raise TypeError("Raw checkpoint flags must be boolean")
        seen.add(stream)
        attempts.append(attempt)
    result = replace(manifest, attempts=tuple(attempts), cancelled=state["cancelled"])
    _validate_group_history(result)
    return result


def _planned_groups(
    plan: SlabPlan, context: Mapping[str, Any] | None = None
) -> tuple[tuple[int, ...], ...]:
    """Resolve shared-camera groups without altering legacy single-view journals."""
    if context and "native_raster_groups" in context:
        from navigate.model.devices.APIs.asi.native_raster import (
            native_execution_groups,
        )

        limits = context.get("instrument", {}).get("motion", {})
        groups = native_execution_groups(
            plan,
            max_rows=limits.get("max_native_rows", 8),
            max_frames=limits.get("max_frames", 2**32 - 1),
            paired=len(plan.view_timings) == 2,
        )
        if context["native_raster_groups"] != [list(g) for g in groups]:
            raise ValueError("Native batch history differs from the frozen plan")
        return groups
    if not getattr(plan.request, "view_groups", ()):
        return tuple((index,) for index in range(len(plan.sweeps)))
    from navigate.tools.slab_geometry import plan_sweep_groups

    return plan_sweep_groups(plan)


def _validate_group_history(manifest: SlabManifest) -> None:
    """A shared trajectory commits all member identities and outcomes together."""
    groups = _planned_groups(manifest.plan, manifest.confirmed_context)
    by_sweep = {index: group for group in groups if len(group) > 1 for index in group}
    attempts: dict[tuple[tuple[int, ...], int], list[ManifestAttempt]] = {}
    for attempt in manifest.attempts:
        group = by_sweep.get(attempt.sweep_index)
        if group is not None:
            attempts.setdefault((group, attempt.stream.attempt_id), []).append(attempt)
    for (group, _), members in attempts.items():
        if len(members) != len(group) or {item.sweep_index for item in members} != set(
            group
        ):
            raise ValueError(
                "Shared-camera group has missing or duplicate attempt members"
            )
        _validate_group_members(members)


def _validate_group_members(members: list[ManifestAttempt]) -> None:
    """Validate one atomic update without traversing an entire large slab."""
    pending = [item.result is None for item in members]
    if any(pending) and not all(pending):
        raise ValueError("Shared-camera group has partially committed results")
    if not any(pending):
        statuses = {item.result.status for item in members if item.result is not None}
        if len(statuses) != 1 or (
            any(item.execution_complete for item in members)
            and not all(item.execution_complete for item in members)
        ):
            raise ValueError("Shared-camera group has inconsistent completion")


def _metadata_hashes(path: Path) -> tuple[tuple[str, str], ...]:
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Attempt artifact directory is missing or symbolic")
    hashes = []
    for file in sorted(path.rglob("*")):
        if file.is_symlink():
            raise ValueError("Attempt artifacts cannot be symbolic links")
        if not file.is_file():
            continue
        relative = file.relative_to(path)
        if relative.parts[0] == "pixels" and not file.name.startswith("."):
            continue
        digest = hashlib.sha256()
        with file.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        hashes.append((relative.as_posix(), digest.hexdigest()))
    return tuple(hashes)


def _checkpoint(path: Path, stream: FrameStream) -> tuple[bool, bool]:
    target = path / "checkpoint.json"
    if not target.exists():
        return False, False
    value = _read_json(target)
    if value.get("stream") != asdict(stream):
        raise ValueError("Raw checkpoint belongs to another attempt")
    if (
        type(value.get("checkpointed")) is not bool
        or type(value.get("complete")) is not bool
    ):
        raise ValueError("Raw checkpoint flags must be confirmed booleans")
    return value["checkpointed"], value["complete"]


def _verify_complete(
    path: Path,
    manifest: SlabManifest,
    attempt: ManifestAttempt,
    *,
    verify_pixels: bool = True,
) -> tuple[FrameIntegrity, ...]:
    """Verify storage and return CRCs for lazy reads. Resume checks all frames."""
    if _metadata_hashes(path) != attempt.metadata_hashes:
        raise ValueError("Attempt metadata integrity hash does not match")
    if _checkpoint(path, attempt.stream) != (True, True):
        raise ValueError("Completed execution lacks a complete raw checkpoint")
    saved_result = dict(_read_json(path / "attempt_result.json"))
    _version(saved_result.pop("schema_version"))
    if (
        saved_result.pop("complete") is not True
        or _result_from_dict(saved_result) != attempt.result
    ):
        raise ValueError("Saved execution result differs from its manifest")
    index = attempt.sweep_index
    sweep = manifest.plan.sweeps[index]
    positions = tuple(dict.fromkeys(item.position_key for item in manifest.plan.sweeps))
    channels = manifest.plan.request.channels
    position = positions.index(sweep.position_key)
    channel = channels.index(sweep.channel)
    bounds = (len(positions), len(channels), 1, sweep.frame_count)
    expected_spec = SweepSpec(
        sweep,
        attempt.stream,
        manifest.plan.request.timing_mode,
        round(1_000_000_000 / manifest.plan.sampling.frame_rate_hz),
        position,
        channel,
        bounds,
    )
    expected = {
        "schema_version": 1,
        "spec": asdict(expected_spec),
        "capabilities": asdict(manifest.capabilities[index]),
        "options": asdict(manifest.options),
    }
    saved_sweep = _read_json(path / "sweep.json")
    # Older synthetic attempts predate optional exposure feedback. Preserve their
    # identity while requiring the explicit true flag for physical profiles.
    if isinstance(saved_sweep.get("capabilities"), dict):
        saved_sweep["capabilities"].setdefault("exposure_feedback_required", False)
    if isinstance(saved_sweep.get("options"), dict):
        saved_sweep["options"].setdefault("compress_pixels", False)
    if _canonical(saved_sweep) != _canonical(expected):
        raise ValueError(
            "Saved sweep geometry, settings or frame stream does not match"
        )
    checkpoint = _read_json(path / "checkpoint.json")
    if isinstance(checkpoint.get("reconciliation"), dict):
        checkpoint["reconciliation"].setdefault("exposure_events", None)
        checkpoint["reconciliation"].setdefault("expected_exposure_events", None)
    if (
        attempt.result is None
        or attempt.result.reconciliation is None
        or attempt.result.reconciliation.expected_frames != sweep.frame_count
        or checkpoint.get("written_frames") != sweep.frame_count
        or _canonical(checkpoint.get("reconciliation"))
        != _canonical(asdict(attempt.result.reconciliation))
    ):
        raise ValueError("Raw checkpoint counts differ from validated execution")
    group = zarr.open_group(str(path), mode="r")
    pixels, valid, records = (group[name] for name in ("pixels", "valid", "records"))
    if not all(isinstance(array, zarr.Array) for array in (pixels, valid, records)):
        raise ValueError("Saved pixel, validity and identity arrays are required")
    assert isinstance(pixels, zarr.Array)
    assert isinstance(valid, zarr.Array)
    assert isinstance(records, zarr.Array)
    shape = (bounds[0], bounds[2], bounds[1], bounds[3])
    if (
        tuple(pixels.shape) != shape + sweep.view.shape
        or tuple(valid.shape) != shape
        or tuple(records.shape) != shape
        or np.dtype(pixels.dtype) != np.dtype(manifest.capabilities[index].dtype)
        or np.dtype(valid.dtype) != np.dtype(bool)
        or group.attrs["stream"] != asdict(attempt.stream)
    ):
        raise ValueError("Raw store layout differs from the acquisition plan")
    compressed = manifest.options.compress_pixels
    if (
        tuple(pixels.chunks) != (1, 1, 1, 1, *sweep.view.shape)
        or pixels.filters is not None
        or pixels.order != "C"
        or (pixels.compressor.get_config() if pixels.compressor is not None else None)
        != (pixel_codec().get_config() if compressed else None)
    ):
        raise ValueError("Unsupported raw chunk layout or compression")
    checks = []
    if not np.all(valid[position, 0, channel, :]):
        raise ValueError("Complete sweep contains invalid image destinations")
    frame_bytes = int(np.prod(sweep.view.shape)) * sweep.view.bytes_per_pixel
    for ordinal in range(sweep.frame_count):
        serialized = records[position, 0, channel, ordinal]
        if not isinstance(serialized, str):
            raise TypeError("Stored frame record must contain JSON text")
        record = json.loads(serialized)
        if (
            record["receipt"]["stream"] != asdict(attempt.stream)
            or record["receipt"]["camera_sequence"] != ordinal
            or record["frame_ordinal"] != ordinal
            or record["height_index"] != sweep.height_index
            or record["row_index"] != sweep.row_index
            or record["segment_index"] != sweep.segment_index
            or record["view_id"] != sweep.view.view_id
            or record["channel_id"] != sweep.channel
            or record["destination"]
            != {"position": position, "channel": channel, "timepoint": 0, "z": ordinal}
            or tuple(record["planned_position_um"]) != sweep.image_center(ordinal)
        ):
            raise ValueError("Stored frame identity or planned coordinate differs")
        chunk = path / "pixels" / f"{position}.0.{channel}.{ordinal}.0.0"
        if compressed:
            if not isinstance(record.get("pixel_integrity"), dict):
                raise ValueError("Missing compressed frame integrity record")
            check = FrameIntegrity(**record["pixel_integrity"])
            if verify_pixels:
                check.decode(chunk, sweep.view.shape, np.dtype(pixels.dtype))
            else:
                check.check(chunk, frame_bytes)
            checks.append(check)
        elif not chunk.is_file() or chunk.stat().st_size != frame_bytes:
            raise ValueError("Complete sweep is missing a full pixel chunk")
    return tuple(checks)


def validate_pair_resume(manifest: SlabManifest) -> None:
    """Only continue a cleanly closed, explicitly paired, partial acquisition."""
    confirmed = manifest.confirmed_context
    if (
        not manifest.plan.view_timings
        or manifest.requested_context.get("path_mode") != "interleaved"
        or confirmed.get("paired_resume_version") != 1
        or confirmed.get("simulation") is not False
        or confirmed.get("scope_only") is not True
        or any(c.simulation for c in manifest.capabilities)
    ):
        raise ValueError("Resume requires a matching physical paired run")
    if any(a.result is None or a.result.cleanup_errors for a in manifest.attempts):
        raise ValueError("Resume refused: interrupted or unresolved cleanup")
    if len({a.sweep_index for a in manifest.attempts if a.execution_complete}) == len(
        manifest.plan.sweeps
    ):
        raise ValueError("The paired run is already complete")


class SlabManifestStore:
    """Single-worker atomic journal; resume refuses any unresolved cleanup."""

    def __init__(self, root: Path, manifest: SlabManifest) -> None:
        self.root = root
        self.manifest = manifest
        self._identity_hash = manifest.identity_hash
        self._owner_token = uuid4().hex
        self._closed = False
        self._groups = frozenset(
            _planned_groups(manifest.plan, manifest.confirmed_context)
        )
        with (root / ".slab-owner").open("x", encoding="utf-8") as lock:
            lock.write(self._owner_token)
            lock.flush()
            os.fsync(lock.fileno())

    def close(self) -> None:
        """Release this worker's journal lease; never recover a foreign/stale lease."""
        if self._closed:
            return
        path = self.root / ".slab-owner"
        if path.read_text(encoding="utf-8") != self._owner_token:
            raise RuntimeError("Slab journal ownership changed unexpectedly")
        path.unlink()
        self._closed = True

    @classmethod
    def create_or_resume(
        cls,
        root: Path,
        plan: SlabPlan,
        options: CoordinatorOptions,
        acquisition_id: str,
        capabilities: tuple[SweepCapabilities, ...],
        *,
        requested_context: Mapping[str, Any] | None = None,
        confirmed_context: Mapping[str, Any] | None = None,
        resume: bool = False,
        allow_paired_resume: bool = False,
    ) -> SlabManifestStore:
        """Bind settings and validate existing completed attempts before motion."""
        expected = _new_manifest(
            plan,
            options,
            acquisition_id,
            capabilities,
            requested_context,
            confirmed_context,
        )
        if not isinstance(resume, bool):
            raise TypeError("resume must be boolean")
        if not resume:
            root.mkdir(parents=True, exist_ok=False)
        store = cls(root, expected)
        try:
            if not resume:
                _atomic_json(root / "slab_manifest.json", expected.to_dict())
                store._save(expected)
                return store
            manifest = load_slab_manifest(root)
            if manifest.identity_hash != expected.identity_hash:
                raise ValueError(
                    "Resume plan, settings or acquisition identity changed"
                )
            if any(not caps.simulation for caps in manifest.capabilities):
                if not allow_paired_resume:
                    raise ValueError("Automatic physical slab resume is not qualified")
                validate_pair_resume(manifest)
            for attempt in manifest.attempts:
                if attempt.result is None or attempt.result.cleanup_errors:
                    raise ValueError(
                        "Resume refused: interrupted or unresolved cleanup"
                    )
                path = _attempt_path(root, attempt.relative_path)
                if attempt.execution_complete:
                    _verify_complete(path, manifest, attempt)
                elif _metadata_hashes(path) != attempt.metadata_hashes:
                    raise ValueError("Attempt metadata integrity hash does not match")
            store.manifest = manifest
            return store
        except BaseException:
            store.close()
            raise

    def _save(self, manifest: SlabManifest) -> None:
        if self._closed:
            raise RuntimeError("Slab journal is closed")
        payload = {
            "schema_version": 1,
            "identity_hash": self._identity_hash,
            "attempts": [asdict(item) for item in manifest.attempts],
            "cancelled": manifest.cancelled,
        }
        _atomic_json(
            self.root / "slab_journal.json",
            {"payload": payload, "sha256": _digest(payload)},
        )
        self.manifest = manifest

    def begin(self, sweep_index: int, spec: SweepSpec) -> Path:
        """Persist an unresolved attempt before session preparation or motion."""
        return self.begin_group(((sweep_index, spec),))[0]

    def begin_group(
        self, entries: tuple[tuple[int, SweepSpec], ...]
    ) -> tuple[Path, ...]:
        """Atomically reserve every member of one planned shared trajectory.

        No device or attempt directory is touched before the pending group has
        a durable journal entry. A partial pending group can never be resumed.
        """
        entries = tuple(entries)
        indices = tuple(index for index, _ in entries)
        if (
            any(type(index) is not int for index in indices)
            or not entries
            or indices not in self._groups
        ):
            raise ValueError("Attempt members must exactly match a planned group")
        if any(item.result is None for item in self.manifest.attempts):
            raise ValueError("An unresolved acquisition attempt is already pending")
        if len({spec.stream.attempt_id for _, spec in entries}) != 1:
            raise ValueError("Shared-camera attempts require one common attempt ID")
        attempts, paths = [], []
        for index, spec in entries:
            expected = FrameStream(
                self.manifest.acquisition_id,
                str(self.manifest.plan.sweeps[index].sweep_id),
                spec.stream.attempt_id,
                self.manifest.capabilities[index].camera_id,
            )
            if (
                spec.sweep != self.manifest.plan.sweeps[index]
                or spec.stream != expected
            ):
                raise ValueError("Attempt specification differs from the frozen plan")
            attempt = ManifestAttempt(
                index,
                spec.stream,
                f"sweep-{index:06d}/attempt-{spec.stream.attempt_id:03d}",
            )
            if any(item.stream == spec.stream for item in self.manifest.attempts):
                raise ValueError("Cannot reuse an acquisition attempt stream")
            path = _attempt_path(self.root, attempt.relative_path)
            if path.exists():
                raise FileExistsError("Attempt output already exists")
            attempts.append(attempt)
            paths.append(path)
        updated = replace(self.manifest, attempts=(*self.manifest.attempts, *attempts))
        self._save(updated)
        return tuple(paths)

    def finish_attempt(self, result: SweepAttemptResult) -> None:
        """Atomically seal execution, raw checkpoint flags and metadata hashes."""
        self.finish_group((result,))

    def finish_group(self, results: tuple[SweepAttemptResult, ...]) -> None:
        """Publish every camera's outcome with one atomic journal replacement."""
        results = tuple(results)
        pending = self.manifest.attempts[-len(results) :] if results else ()
        if (
            not pending
            or len(pending) != len(results)
            or any(
                previous.stream != result.stream or previous.result is not None
                for previous, result in zip(pending, results)
            )
        ):
            raise ValueError("Attempt result does not match the pending journal entry")
        if tuple(item.sweep_index for item in pending) not in self._groups:
            raise ValueError("Attempt results must cover the entire planned group")
        attempts = []
        for previous, result in zip(pending, results):
            path = _attempt_path(self.root, previous.relative_path)
            checkpointed, complete = _checkpoint(path, result.stream)
            attempts.append(
                replace(
                    previous,
                    result=result,
                    raw_checkpointed=checkpointed,
                    raw_complete=complete,
                    metadata_hashes=_metadata_hashes(path),
                )
            )
        updated = replace(
            self.manifest,
            attempts=(*self.manifest.attempts[: -len(results)], *attempts),
        )
        _validate_group_members(attempts)
        self._save(updated)

    def finish_run(self, *, cancelled: bool) -> None:
        """Persist the latest run's cancellation state without discarding history."""
        self._save(replace(self.manifest, cancelled=cancelled))
