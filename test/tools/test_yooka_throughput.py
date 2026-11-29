"""Selected pixel representations, bounded counts and explicit capacity contracts."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, replace
from fractions import Fraction
from typing import Any, cast

import numpy as np
import pytest

from navigate.model.frame_pipeline import FrameStream
from navigate.tools.yooka_throughput import (
    YookaStreamEvidence,
    YookaThroughputBudget,
    YookaThroughputEvidence,
    YookaThroughputRequirements,
    evaluate_yooka_throughput,
)


def budget(**changes: Any) -> YookaThroughputBudget:
    """Use a small arithmetic fixture, without assuming a supported sensor ROI."""
    return replace(
        YookaThroughputBudget(
            width_px=5,
            height_px=3,
            pixel_format="Mono12",
            wire_bits_per_pixel=16,
            storage_dtype="uint16",
            frame_period_ns=1_000_000,
            camera_count=1,
            ring_capacity=8,
            owned_capacity=6,
            writer_capacity=4,
            max_buffer_bytes=100_000,
        ),
        **changes,
    )


def evidence(
    selected: YookaThroughputBudget, **changes: Any
) -> YookaThroughputEvidence:
    """Build independent count evidence for one thousand selected-period frames."""
    frames = 1000
    streams = tuple(
        YookaStreamEvidence(
            stream=FrameStream("capture", f"view-{camera}", 0, f"camera-{camera}"),
            expected_frames=frames,
            position_events=frames,
            frame_launches=frames,
            camera_frames=frames,
            received_frames=frames,
            written_frames=frames,
            ring_highwater=3,
            owned_highwater=3,
            writer_highwater=2,
            checkpointed=True,
            cleanup_complete=True,
        )
        for camera in range(selected.camera_count)
    )
    return replace(
        YookaThroughputEvidence(
            selected.fingerprint(),
            streams,
            frames * selected.frame_period_ns,
            frames * selected.frame_period_ns,
            frames * selected.camera_count * selected.stored_bytes_per_frame,
        ),
        **changes,
    )


def requirements(**changes: Any) -> YookaThroughputRequirements:
    """Set explicit short software-test thresholds, not physical acceptance."""
    return replace(
        YookaThroughputRequirements(minimum_capture_ns=1_000_000_000), **changes
    )


@pytest.mark.parametrize(
    "pixel_format,wire_bits,dtype,meaningful,wire_bytes,stored_bytes",
    [
        ("Mono8", 8, "uint8", 8, 15, 15),
        ("Mono8", 8, "uint16", 8, 15, 30),
        ("Mono10", 16, "uint16", 10, 30, 30),
        ("Mono10p", 10, "uint16", 10, 19, 30),
        ("Mono12", 16, "uint16", 12, 30, 30),
        ("Mono12p", 12, "uint16", 12, 23, 30),
    ],
)
def test_meaningful_depth_wire_packing_and_unpacked_storage_are_distinct(
    pixel_format: str,
    wire_bits: int,
    dtype: str,
    meaningful: int,
    wire_bytes: int,
    stored_bytes: int,
) -> None:
    selected = budget(
        pixel_format=pixel_format,
        wire_bits_per_pixel=wire_bits,
        storage_dtype=dtype,
    )
    assert selected.meaningful_bits == meaningful
    assert selected.wire_bytes_per_frame == wire_bytes
    assert selected.host_bytes_per_frame == stored_bytes
    assert selected.stored_bytes_per_frame == stored_bytes


def test_packed_payload_does_not_invent_row_padding() -> None:
    packed = budget(pixel_format="Mono10p", wire_bits_per_pixel=10)
    assert packed.wire_bytes_per_frame == 19  # 150 contiguous bits, rounded once.
    rows = replace(packed, wire_row_stride_bytes=7)
    assert rows.wire_bytes_per_frame == 21  # Explicit row alignment changes layout.
    padded = replace(rows, wire_frame_payload_bytes=32, host_row_stride_bytes=16)
    assert padded.minimum_wire_bytes_per_frame == 21
    assert padded.wire_bytes_per_frame == 32
    assert padded.host_bytes_per_frame == 48
    assert padded.stored_bytes_per_frame == 30


def test_rates_are_exact_aggregate_rational_payload_demands() -> None:
    selected = budget(
        pixel_format="Mono10p",
        wire_bits_per_pixel=10,
        frame_period_ns=3,
        camera_count=2,
        host_row_stride_bytes=16,
    )
    assert selected.wire_bytes_per_second == Fraction(38_000_000_000, 3)
    assert selected.host_bytes_per_second == 32_000_000_000
    assert selected.write_bytes_per_second == 20_000_000_000
    assert selected.minimum_copy_bytes_per_second == 52_000_000_000
    serialized = selected.to_dict()["wire_bytes_per_second"]
    assert serialized["numerator"] == 38_000_000_000
    assert serialized["denominator"] == 3
    assert not selected.to_dict()["physical_ready"]


def test_writer_capacity_aliases_owned_memory_and_headrooms_are_separate() -> None:
    selected = budget(camera_count=2, host_row_stride_bytes=16)
    assert selected.memory_bytes == 2 * (8 * 48 + 6 * 30)
    assert replace(selected, writer_capacity=1).memory_bytes == selected.memory_bytes
    assert selected.ring_headroom_ns == 8_000_000
    assert selected.owned_headroom_ns == 6_000_000
    assert selected.writer_headroom_ns == 4_000_000
    assert replace(selected, max_buffer_bytes=1128).fits_memory
    excessive = replace(selected, max_buffer_bytes=1127)
    assert not excessive.fits_memory
    assert excessive.to_dict()["memory_bytes"] == 1128


def test_declared_wire_capacity_is_optional_and_checks_exact_boundary() -> None:
    selected = budget()
    assert selected.wire_capacity_ok is None
    assert replace(selected, wire_capacity_bytes_per_s=30_000).wire_capacity_ok
    assert not replace(selected, wire_capacity_bytes_per_s=29_999).wire_capacity_ok


def test_budget_roundtrip_is_detached_strict_and_immutable() -> None:
    selected = budget()
    serialized = json.loads(json.dumps(selected.to_dict()))
    assert YookaThroughputBudget.from_dict(serialized["settings"]) == selected
    serialized["settings"]["width_px"] = 10
    assert selected.width_px == 5
    with pytest.raises(FrozenInstanceError):
        cast(Any, selected).width_px = 10
    with pytest.raises(ValueError, match="fields"):
        YookaThroughputBudget.from_dict(serialized)
    settings = selected.to_dict()["settings"]
    settings["guessed_limit"] = 1000
    with pytest.raises(ValueError, match="fields"):
        YookaThroughputBudget.from_dict(settings)


@pytest.mark.parametrize(
    "changes",
    [
        {"width_px": 6},
        {"height_px": 4},
        {"pixel_format": "Mono10"},
        {"frame_period_ns": 1_000_001},
        {"camera_count": 2},
        {"ring_capacity": 9},
        {"owned_capacity": 7},
        {"writer_capacity": 3},
        {"max_buffer_bytes": 100_001},
        {"wire_row_stride_bytes": 12},
        {"host_row_stride_bytes": 12},
        {"wire_frame_payload_bytes": 32},
        {"wire_capacity_bytes_per_s": 100_000},
    ],
)
def test_fingerprint_binds_every_selected_mode_and_capacity_setting(
    changes: dict[str, Any],
) -> None:
    selected = budget()
    assert replace(selected, **changes).fingerprint() != selected.fingerprint()


@pytest.mark.parametrize(
    "changes",
    [
        {"pixel_format": "Mono16"},
        {"pixel_format": "Mono10Packed"},
        {"pixel_format": "Mono12Packed"},
        {"pixel_format": "mono12"},
        {"wire_bits_per_pixel": 12},
        {"storage_dtype": "uint8"},
        {"storage_dtype": "float32"},
        {"width_px": 0},
        {"height_px": -1},
        {"frame_period_ns": 0},
        {"camera_count": 1025},
        {"ring_capacity": 0},
        {"owned_capacity": 3},
        {"writer_capacity": 7},
        {"max_buffer_bytes": 0},
        {"wire_row_stride_bytes": 9},
        {"host_row_stride_bytes": 9},
        {"wire_frame_payload_bytes": 29},
        {"wire_capacity_bytes_per_s": 0},
        {"schema_version": True},
        {"schema_version": 2},
        {"width_px": 2**63},
        {"width_px": 2**62},
    ],
)
def test_invalid_formats_layouts_counts_and_allocation_overflows_are_rejected(
    changes: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        budget(**changes)


@pytest.mark.parametrize("value", [True, 1.0, "1", None])
def test_integer_inputs_are_not_silently_coerced(value: Any) -> None:
    with pytest.raises(TypeError):
        budget(frame_period_ns=value)


def test_numpy_integer_inputs_normalize_to_json_safe_values() -> None:
    selected = budget(width_px=np.int64(5))
    assert type(selected.width_px) is int
    json.dumps(selected.to_dict())


@pytest.mark.parametrize("cameras", [1, 2])
def test_complete_accounting_reports_exact_rates_without_physical_acceptance(
    cameras: int,
) -> None:
    selected = budget(camera_count=cameras)
    report = evaluate_yooka_throughput(selected, evidence(selected), requirements())
    assert report.evidence_complete
    assert not report.physical_ready
    assert report.issues == ()
    assert report.observed_host_bytes_per_second == 30_000 * cameras
    assert report.observed_write_bytes_per_second == 30_000 * cameras
    assert report.free_headroom_ns == tuple(
        (f"camera-{camera}", 5_000_000, 3_000_000, 2_000_000)
        for camera in range(cameras)
    )
    record = json.loads(json.dumps(report.to_dict()))
    assert record["evidence_complete"]
    assert record["physical_ready"] is False
    record["issues"].append("detached")
    assert report.issues == ()


def test_physical_label_and_reference_still_cannot_enable_hardware() -> None:
    selected = budget()
    measured = evidence(selected, provenance="physical", evidence_reference="run.json")
    report = evaluate_yooka_throughput(selected, measured, requirements())
    assert report.evidence_complete
    assert not report.physical_ready
    report = evaluate_yooka_throughput(
        selected, replace(measured, evidence_reference=None), requirements()
    )
    assert not report.evidence_complete
    assert any("reference" in issue for issue in report.issues)


@pytest.mark.parametrize(
    "changes,expected_issue",
    [
        ({"position_events": None}, "position_events"),
        ({"frame_launches": 999}, "frame_launches"),
        ({"camera_frames": 1001}, "camera_frames"),
        ({"received_frames": 999}, "received_frames"),
        ({"written_frames": 999}, "written_frames"),
        ({"missing_frames": 1}, "missing_frames"),
        ({"rejected_triggers": 1}, "rejected_triggers"),
        ({"duplicate_frames": 1}, "duplicate_frames"),
        ({"overwritten_frames": 1}, "overwritten_frames"),
        ({"corrupt_frames": 1}, "corrupt_frames"),
        ({"checkpointed": False}, "checkpoint"),
        ({"cleanup_complete": False}, "cleanup"),
        ({"ring_highwater": None}, "ring buffer highwater is unknown"),
        ({"owned_highwater": None}, "owned buffer highwater is unknown"),
        ({"writer_highwater": None}, "writer buffer highwater is unknown"),
        ({"ring_highwater": 0}, "contradicts"),
        ({"owned_highwater": 0}, "contradicts"),
        ({"writer_highwater": 0}, "contradicts"),
        ({"ring_highwater": 9}, "exceeds capacity"),
        ({"owned_highwater": 6}, "insufficient spare"),
        ({"writer_highwater": 4}, "insufficient spare"),
        ({"writer_highwater": 3, "owned_highwater": 2}, "shared owned-pool"),
    ],
)
def test_independent_counts_losses_checkpoints_and_buffer_maxima_are_required(
    changes: dict[str, Any], expected_issue: str
) -> None:
    selected = budget()
    observed = evidence(selected)
    observed = replace(observed, streams=(replace(observed.streams[0], **changes),))
    report = evaluate_yooka_throughput(selected, observed, requirements())
    assert not report.evidence_complete
    assert any(expected_issue in issue for issue in report.issues)


@pytest.mark.parametrize(
    "changes,expected_issue",
    [
        ({"settings_fingerprint": "0" * 64}, "fingerprint"),
        ({"stored_pixel_bytes": 29_999}, "Stored pixel bytes"),
        ({"capture_elapsed_ns": 999_000_000}, "Capture duration"),
        ({"capture_elapsed_ns": 998_999_999}, "cannot contain"),
        ({"capture_elapsed_ns": 1_000_000_001}, "host payload rate"),
        ({"storage_elapsed_ns": 1_000_000_001}, "pixel write rate"),
    ],
)
def test_changed_mode_impossible_cadence_and_unsustained_rates_fail_accounting(
    changes: dict[str, Any], expected_issue: str
) -> None:
    selected = budget()
    report = evaluate_yooka_throughput(
        selected, evidence(selected, **changes), requirements()
    )
    assert not report.evidence_complete
    assert any(expected_issue in issue for issue in report.issues)


def test_policy_controls_minimum_duration_frame_count_and_free_slots() -> None:
    selected = budget()
    observed = evidence(selected)
    assert not evaluate_yooka_throughput(selected, observed).evidence_complete
    report = evaluate_yooka_throughput(
        selected, observed, requirements(minimum_frames_per_camera=1001)
    )
    assert any("too few" in issue for issue in report.issues)
    full = replace(
        observed,
        streams=(
            replace(
                observed.streams[0],
                ring_highwater=8,
                owned_highwater=6,
                writer_highwater=4,
            ),
        ),
    )
    report = evaluate_yooka_throughput(
        selected, full, requirements(minimum_free_slots=0)
    )
    assert report.evidence_complete
    assert report.free_headroom_ns == (("camera-0", 0, 0, 0),)


@pytest.mark.parametrize(
    "changes,expected_issue",
    [
        ({"camera_count": 2}, "camera count"),
        ({"max_buffer_bytes": 1}, "memory bound"),
        ({"wire_capacity_bytes_per_s": 29_999}, "wire capacity"),
    ],
)
def test_known_insufficient_budget_cannot_pass_evidence(
    changes: dict[str, Any], expected_issue: str
) -> None:
    selected = budget(**changes)
    observed = replace(evidence(budget()), settings_fingerprint=selected.fingerprint())
    report = evaluate_yooka_throughput(selected, observed, requirements())
    assert not report.evidence_complete
    assert any(expected_issue in issue for issue in report.issues)


@pytest.mark.parametrize("identity", [{"acquisition_id": "other"}, {"attempt_id": 1}])
def test_simultaneous_camera_windows_must_belong_to_the_same_attempt(
    identity: dict[str, Any],
) -> None:
    selected = budget(camera_count=2)
    observed = evidence(selected)
    right = replace(
        observed.streams[1], stream=replace(observed.streams[1].stream, **identity)
    )
    observed = replace(observed, streams=(observed.streams[0], right))
    report = evaluate_yooka_throughput(selected, observed, requirements())
    assert not report.evidence_complete
    assert any("common acquisition attempt" in issue for issue in report.issues)


def test_simultaneous_views_can_use_distinct_sweeps_but_not_duplicate_cameras() -> None:
    selected = budget(camera_count=2)
    observed = evidence(selected)
    assert observed.streams[0].stream.sweep_id != observed.streams[1].stream.sweep_id
    assert evaluate_yooka_throughput(
        selected, observed, requirements()
    ).evidence_complete
    right = replace(
        observed.streams[1],
        stream=replace(observed.streams[1].stream, camera_id="camera-0"),
    )
    with pytest.raises(ValueError, match="distinct"):
        replace(observed, streams=(observed.streams[0], right))


def test_simultaneous_cameras_must_share_expected_frame_count() -> None:
    selected = budget(camera_count=2)
    observed = evidence(selected)
    right = replace(observed.streams[1], expected_frames=1001)
    report = evaluate_yooka_throughput(
        selected,
        replace(observed, streams=(observed.streams[0], right)),
        requirements(),
    )
    assert any("inconsistent expected" in issue for issue in report.issues)


def test_evidence_json_roundtrip_preserves_streams_and_detaches_mutable_input() -> None:
    observed = evidence(budget(camera_count=2))
    raw = json.loads(json.dumps(observed.to_dict()))
    assert YookaThroughputEvidence.from_dict(raw) == observed
    raw["streams"][0]["stream"]["camera_id"] = "changed"
    assert observed.streams[0].stream.camera_id == "camera-0"
    streams = list(observed.streams)
    detached = replace(observed, streams=streams)
    streams.clear()
    assert detached == observed
    with pytest.raises(FrozenInstanceError):
        cast(Any, observed).capture_elapsed_ns = 1


@pytest.mark.parametrize("scope", ["record", "stream", "identity"])
def test_evidence_schema_rejects_unknown_fields_at_every_level(scope: str) -> None:
    raw = json.loads(json.dumps(evidence(budget()).to_dict()))
    targets = {
        "record": raw,
        "stream": raw["streams"][0],
        "identity": raw["streams"][0]["stream"],
    }
    targets[scope]["extra"] = 0
    with pytest.raises(ValueError, match="fields"):
        YookaThroughputEvidence.from_dict(raw)


@pytest.mark.parametrize(
    "changes",
    [
        {"settings_fingerprint": "x" * 64},
        {"settings_fingerprint": "A" * 64},
        {"settings_fingerprint": "0" * 63},
        {"capture_elapsed_ns": 0},
        {"storage_elapsed_ns": -1},
        {"stored_pixel_bytes": -1},
        {"provenance": "assumed"},
        {"evidence_reference": " "},
        {"evidence_reference": "x" * 4097},
        {"schema_version": True},
    ],
)
def test_malformed_evidence_values_fail_validation(changes: dict[str, Any]) -> None:
    with pytest.raises((TypeError, ValueError)):
        evidence(budget(), **changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"expected_frames": 0},
        {"received_frames": -1},
        {"written_frames": 2**63},
        {"position_events": 1.0},
        {"camera_frames": True},
        {"ring_highwater": -1},
        {"checkpointed": 1},
        {"cleanup_complete": "yes"},
        {"stream": FrameStream("x" * 513, "sweep", 0, "camera")},
        {"stream": FrameStream("acquisition", "sweep", 2**63, "camera")},
    ],
)
def test_malformed_stream_counts_and_identifiers_are_rejected(
    changes: dict[str, Any],
) -> None:
    observed = evidence(budget()).streams[0]
    with pytest.raises((TypeError, ValueError)):
        replace(observed, **changes)


def test_evidence_cardinality_is_bounded_before_materialization() -> None:
    observed = evidence(budget())
    for streams in ((), iter(observed.streams), observed.streams * 1025):
        with pytest.raises(ValueError, match="bounded"):
            replace(observed, streams=streams)
    raw = observed.to_dict()
    raw["streams"] = [raw["streams"][0]] * 1025
    with pytest.raises(ValueError, match="bounded"):
        YookaThroughputEvidence.from_dict(raw)


def test_issue_truncation_does_not_hide_failure_or_grow_with_frame_count() -> None:
    selected = budget(camera_count=1024, max_buffer_bytes=1)
    observed = evidence(selected)
    streams = tuple(replace(item, checkpointed=False) for item in observed.streams)
    report = evaluate_yooka_throughput(
        selected, replace(observed, streams=streams), requirements()
    )
    assert not report.evidence_complete
    assert len(report.issues) == 256
    assert report.omitted_issue_count == 769
    assert len(report.free_headroom_ns) == 1024


@pytest.mark.parametrize(
    "changes",
    [
        {"minimum_capture_ns": 0},
        {"minimum_frames_per_camera": 0},
        {"minimum_free_slots": -1},
        {"minimum_free_slots": True},
    ],
)
def test_evidence_requirements_are_explicit_validated_integers(
    changes: dict[str, Any],
) -> None:
    with pytest.raises((TypeError, ValueError)):
        requirements(**changes)
