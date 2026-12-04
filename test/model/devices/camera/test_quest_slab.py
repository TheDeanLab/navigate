"""Quest software checks use installed readbacks, never a published frame rate."""

from dataclasses import FrozenInstanceError, replace

import pytest

from navigate.model.devices.camera.quest_slab import (
    QUEST_PROPERTIES,
    QuestReadbacks,
    evaluate_quest_slab,
)


def make_readbacks(**changes):
    values = dict.fromkeys(QUEST_PROPERTIES, 0.0)
    values.update(
        sensor_mode=1,
        readout_speed=2,
        readout_direction=1,
        binning=1,
        subarray_mode=1,
        subarray_hsize=4096,
        subarray_vsize=2304,
        image_width=4096,
        image_height=2304,
        image_pixel_type=2,
        bits_per_channel=16,
        image_row_bytes=8192,
        image_frame_bytes=18874368,
        buffer_pixel_type=2,
        buffer_row_bytes=8192,
        buffer_frame_bytes=18874368,
        exposure_time=0.0008,
        readout_time=0.008,
        minimum_trigger_interval=0.0084,
        trigger_source=2,
        trigger_active=1,
        trigger_mode=1,
        trigger_polarity=2,
    )
    values.update(changes)
    return QuestReadbacks(
        "C15550-22UP",
        "S/N: 12345",
        "CoaXPress",
        "4.0.7087",
        "driver-test",
        "camera-test",
        tuple(values.items()),
        stable_copy=True,
        copy_method="dcambuf_copyframe",
    )


def test_installed_minimum_and_explicit_physical_pending():
    report = evaluate_quest_slab(
        make_readbacks(), frame_period_ns=8_400_000, exposure_time_ns=800_000
    )
    assert report.software_ready
    assert not report.physical_ready
    assert report.required_min_interval_ns == 8_400_000
    assert report.pending_evidence
    assert not evaluate_quest_slab(
        make_readbacks(), frame_period_ns=8_333_334
    ).software_ready
    assert evaluate_quest_slab(
        make_readbacks(readout_time=0.009), frame_period_ns=9_000_000
    ).software_ready


@pytest.mark.parametrize(
    "name,value",
    [
        ("sensor_mode", 12),
        ("readout_speed", 1),
        ("binning", 2),
        ("subarray_hsize", 2048),
        ("subarray_vpos", 1),
        ("image_width", 2048),
        ("image_pixel_type", 1),
        ("bits_per_channel", 8),
        ("buffer_pixel_type", 1),
        ("trigger_source", 1),
        ("trigger_active", 2),
        ("trigger_polarity", 1),
        ("trigger_mode", 2),
        ("trigger_delay", 0.001),
        ("readout_direction", 5),
        ("image_row_bytes", 4096),
        ("buffer_frame_bytes", 1),
        ("buffer_top_offset", -1),
        ("minimum_trigger_interval", 0),
        ("readout_time", None),
        ("minimum_trigger_blank", -1),
    ],
)
def test_unsupported_or_missing_settings_fail_closed(name, value):
    report = evaluate_quest_slab(
        make_readbacks(**{name: value}), frame_period_ns=100_000_000
    )
    assert not report.software_ready
    assert report.blockers
    assert not report.physical_ready


@pytest.mark.parametrize(
    "field,value",
    [
        ("camera_model", "C15550-20UP"),
        ("camera_id", None),
        ("transport", "USB 3.0"),
        ("transport", None),
        ("api_version", ""),
        ("driver_version", None),
        ("camera_version", None),
        ("stable_copy", False),
        ("copy_method", "lockframe"),
        ("errors", ("SDK query failed",)),
    ],
)
def test_missing_identity_or_copy_support_blocks(field, value):
    report = evaluate_quest_slab(
        replace(make_readbacks(), **{field: value}), frame_period_ns=10_000_000
    )
    assert not report.software_ready


def test_digest_changes_with_any_setting_and_serial():
    original = make_readbacks()
    digest = original.fingerprint()
    assert (
        replace(original, properties=tuple(reversed(original.properties))).fingerprint()
        == digest
    )
    assert make_readbacks(readout_direction=2).fingerprint() != digest
    assert replace(original, camera_id="different").fingerprint() != digest
    result = evaluate_quest_slab(
        make_readbacks(exposure_time=0.001),
        frame_period_ns=10_000_000,
        expected_settings_digest=digest,
    )
    assert not result.software_ready
    assert any("changed" in message for message in result.blockers)


def test_exposure_readback_and_explicit_margin():
    assert not evaluate_quest_slab(
        make_readbacks(), frame_period_ns=8_400_000, safety_margin_ns=1
    ).software_ready
    assert not evaluate_quest_slab(
        make_readbacks(), frame_period_ns=10_000_000, exposure_time_ns=700_000
    ).software_ready


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, "1"])
def test_nonfinite_or_unchecked_property_values_are_not_evidence(value):
    with pytest.raises(ValueError):
        make_readbacks(exposure_time=value)


@pytest.mark.parametrize("period", [0, -1, True, 1.5])
def test_invalid_requested_period(period):
    with pytest.raises((TypeError, ValueError)):
        evaluate_quest_slab(make_readbacks(), frame_period_ns=period)


def test_reports_are_frozen_and_detached():
    readbacks = make_readbacks()
    with pytest.raises(FrozenInstanceError):
        readbacks.camera_id = "changed"
    report = evaluate_quest_slab(readbacks, frame_period_ns=10_000_000)
    detached = report.to_dict()
    detached["readbacks"]["camera_id"] = "changed"
    assert report.readbacks.camera_id == "S/N: 12345"
