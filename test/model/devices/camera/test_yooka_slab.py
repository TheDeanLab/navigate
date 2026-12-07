"""Readback provenance, strict mode checks and camera-neutral preview contracts."""

import json
from dataclasses import replace
from threading import RLock
from types import SimpleNamespace
from typing import Any

import pytest

from navigate.model.devices.camera.yooka_slab import (
    YOOKA_PROPERTIES,
    YookaReadbacks,
    YookaReadinessError,
    evaluate_yooka_slab,
    read_yooka_readbacks,
)
from navigate.model.slab_acquisition import SlabAcquisitionService
from test.controller.sub_controllers.test_continuous_slab import make_controller
from test.model.test_slab_acquisition import bare_model, settings_for


def readbacks(**changes):
    payload_size = changes.pop("PayloadSize", 5120 * 4096)
    values = {
        "DeviceVendorName": "Prodrive Technologies",
        "DeviceModelName": "Yooka-21F",
        "DeviceSerialNumber": "camera-serial",
        "DeviceFirmwareVersion": "5.0.0",
        "SensorWidth": 5120,
        "SensorHeight": 4096,
        "Width": 5120,
        "Height": 4096,
        "OffsetX": 0,
        "OffsetY": 0,
        "BinningHorizontal": 1,
        "BinningVertical": 1,
        "PixelFormat": "Mono8",
        "AcquisitionMode": "Continuous",
        "TriggerSelector": "FrameStart",
        "TriggerMode": "On",
        "TriggerSource": "Line0",
        "TriggerActivation": "RisingEdge",
        "TriggerOverlap": "Readout",
        "TriggerDelay": 0.0,
        "ExposureMode": "Timed",
        "ExposureTime": 800.0,
        "ptDeviceState": "Idle",
        "ptImageSource": "Sensor",
    }
    values.update(changes)
    return YookaReadbacks(
        tuple(values.items()),
        (
            ("cti_path", "/installed/producer.cti"),
            ("api_version", "harvesters-test"),
            ("producer_version", "test-producer"),
            ("stream_count", 1),
            ("minimum_buffers", 3),
            ("stable_copy", True),
            ("payload_size", payload_size),
            ("payload_source", "GenTL stream payload_size"),
        ),
        frame_rate_max_hz=1000.0,
        stable_copy=True,
        acquisition_start_trigger_mode="Off",
    )


def test_complete_readbacks_bind_units_and_budget_but_never_certify_hardware():
    result = evaluate_yooka_slab(
        readbacks(), frame_period_ns=1_000_000, exposure_time_ns=800_000
    )
    assert result.software_ready and not result.physical_ready
    assert result.external_trigger_min_interval_ns is None
    assert result.required_min_interval_ns == 1_000_000
    assert result.throughput is not None
    assert result.throughput.wire_bytes_per_second == 20_971_520_000
    assert result.throughput.memory_bytes == 335_544_320
    assert len(result.pending_evidence) == 4
    document = json.loads(json.dumps(result.to_dict(), allow_nan=False))
    assert document["readbacks"]["property_units"]["ExposureTime"] == "us"
    assert document["camera_family"] == "Yooka 21F"
    with pytest.raises(ValueError, match="physical"):
        replace(result, physical_ready=True)


@pytest.mark.parametrize("name", YOOKA_PROPERTIES)
def test_missing_readback_is_not_replaced_with_a_configuration_default(name):
    result = evaluate_yooka_slab(readbacks(**{name: None}), frame_period_ns=1_000_000)
    assert not result.software_ready
    assert any(name in item for item in result.blockers)


@pytest.mark.parametrize(
    "changes",
    [
        {"DeviceModelName": "Yooka-21M"},
        {"Width": 2560},
        {"OffsetX": 1},
        {"BinningVertical": True},
        {"PixelFormat": "Mono10p"},
        {"PixelFormat": "Mono12Packed"},
        {"PixelFormat": "Mono16"},
        {"PayloadSize": 1},
        {"PayloadSize": 5120 * 4096 + 128},
        {"TriggerSelector": "AcquisitionStart"},
        {"TriggerMode": "Off"},
        {"TriggerSource": "Software"},
        {"TriggerActivation": "AnyEdge"},
        {"TriggerDelay": 1.0},
        {"ExposureMode": "TriggerWidth"},
        {"ptDeviceState": "Active"},
        {"ptImageSource": "SensorTPG"},
        {"ExposureTime": 0},
        {"ExposureTime": 1e308},
    ],
)
def test_incompatible_modes_and_partial_or_padded_payloads_are_blocked(changes):
    assert not evaluate_yooka_slab(
        readbacks(**changes), frame_period_ns=1_000_000
    ).software_ready


@pytest.mark.parametrize("pixel_format", ["Mono10", "Mono12"])
def test_wider_pixels_require_real_host_memory_and_preserve_meaningful_bits(
    pixel_format,
):
    evidence = readbacks(PixelFormat=pixel_format, PayloadSize=2 * 5120 * 4096)
    too_large = evaluate_yooka_slab(evidence, frame_period_ns=4_000_000)
    assert not too_large.software_ready
    assert any("budget" in item for item in too_large.blockers)
    small_ring = evaluate_yooka_slab(
        evidence,
        frame_period_ns=4_000_000,
        ring_capacity=4,
        owned_capacity=4,
        writer_capacity=4,
    )
    assert small_ring.software_ready
    assert small_ring.throughput is not None
    assert small_ring.throughput.storage_dtype == "uint16"
    assert small_ring.throughput.wire_bytes_per_frame == 2 * 5120 * 4096


@pytest.mark.parametrize(
    "key,value",
    [
        ("stream_count", 2),
        ("minimum_buffers", 9),
        ("api_version", None),
        ("producer_version", ""),
        ("cti_path", ""),
        ("payload_size", None),
        ("payload_source", "guessed"),
    ],
)
def test_transport_identity_and_limits_are_required(key, value):
    evidence = readbacks()
    info = dict(evidence.transport)
    info[key] = value
    result = evaluate_yooka_slab(
        replace(evidence, transport=tuple(info.items())), frame_period_ns=1_000_000
    )
    assert not result.software_ready


def test_live_rate_bound_exposure_margin_and_stale_fingerprint():
    evidence = readbacks()
    assert not evaluate_yooka_slab(evidence, frame_period_ns=999_999).software_ready
    assert not evaluate_yooka_slab(
        evidence, frame_period_ns=1_000_000, safety_margin_ns=1
    ).software_ready
    assert not evaluate_yooka_slab(
        evidence, frame_period_ns=1_000_000, exposure_time_ns=900_000
    ).software_ready
    assert not evaluate_yooka_slab(
        replace(evidence, frame_rate_max_hz=None), frame_period_ns=1_000_000
    ).software_ready
    assert not evaluate_yooka_slab(
        replace(evidence, frame_rate_max_hz=1e-310), frame_period_ns=1_000_000
    ).software_ready
    changed = readbacks(ExposureTime=700)
    assert evidence.fingerprint() != changed.fingerprint()
    assert not evaluate_yooka_slab(
        changed,
        frame_period_ns=1_000_000,
        expected_settings_digest=evidence.fingerprint(),
    ).software_ready
    assert (
        replace(evidence, properties=tuple(reversed(evidence.properties))).fingerprint()
        == evidence.fingerprint()
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("frame_period_ns", True),
        ("frame_period_ns", 0),
        ("exposure_time_ns", 0),
        ("safety_margin_ns", -1),
        ("ring_capacity", 0),
        ("writer_capacity", 9),
    ],
)
def test_invalid_request_limits_fail_before_evaluation(field, value):
    arguments: dict[str, Any] = {"frame_period_ns": 1_000_000, field: value}
    with pytest.raises((ValueError, TypeError)):
        evaluate_yooka_slab(readbacks(), **arguments)


def test_idle_snapshot_is_read_only_and_preserves_unavailable_readings():
    evidence = readbacks()
    calls = []
    connection = SimpleNamespace(
        lock=RLock(),
        running=False,
        transport_info=dict(evidence.transport),
        read_nodes=lambda names: (
            calls.append(tuple(names)) or dict(evidence.properties),
            (),
        ),
        describe_node=lambda name: {"maximum": 1000.0},
    )
    captured = read_yooka_readbacks(connection, acquisition_start_trigger_mode="Off")
    assert calls == [YOOKA_PROPERTIES]
    assert captured.fingerprint() == evidence.fingerprint()
    connection.describe_node = lambda name: {"maximum": None}
    assert read_yooka_readbacks(connection).frame_rate_max_hz is None
    connection.running = True
    with pytest.raises(RuntimeError, match="Stop"):
        read_yooka_readbacks(connection)
    with pytest.raises(ValueError, match="extensions"):
        read_yooka_readbacks(connection, timing_nodes={"readout_time_us": "guessed"})


def test_generic_camera_report_reaches_model_preview_and_ui_without_enabling_devices(
    tmp_path,
):
    model = bare_model()
    assert model.active_microscope is not None
    report = evaluate_yooka_slab(readbacks(), frame_period_ns=50_000_000)
    model.active_microscope.camera.get_slab_readiness = lambda **kwargs: report
    settings = settings_for(tmp_path)
    settings["backend"] = "physical"
    result = model.run_command("slab_preview", settings)
    preview = result["preview"]
    assert preview["camera_readiness"]["camera_family"] == "Yooka 21F"
    assert preview["camera_readiness"] == preview["quest_readiness"]
    assert not preview["execution_allowed"]
    controller, _, view, _ = make_controller()
    controller._render_preview(preview)
    rendered = view.show_readiness.call_args.args[0]
    assert "Yooka 21F" in rendered and "Camera checked settings" in rendered
    assert "Quest checked settings" not in rendered
    assert not (tmp_path / "slab").exists()


def test_ambiguous_readiness_provider_is_rejected():
    with pytest.raises(ValueError, match="one camera"):
        SlabAcquisitionService(
            quest_readiness=lambda *_: {}, camera_readiness=lambda *_: {}
        )


@pytest.mark.parametrize("mode", [None, "On", "Unknown"])
def test_acquisition_start_bank_is_checked_and_bound_to_identity(mode):
    original = readbacks()
    changed = replace(original, acquisition_start_trigger_mode=mode)
    assert changed.fingerprint() != original.fingerprint()
    report = evaluate_yooka_slab(changed, frame_period_ns=1_000_000)
    assert not report.software_ready
    assert any("AcquisitionStart" in item for item in report.blockers)


def test_failed_readiness_selector_restore_retains_model_and_ui_ownership(tmp_path):
    ownership = []

    def failed(*args):
        raise YookaReadinessError("selector restoration failed", recovery_required=True)

    service = SlabAcquisitionService(
        camera_readiness=failed, active_changed=ownership.append
    )
    settings = settings_for(tmp_path)
    settings["backend"] = "physical"
    with pytest.raises(YookaReadinessError) as error:
        service.preview(settings)
    response = service.failure("slab_preview", error.value, settings)
    assert response["recovery_required"] and not response["cleanup_safe"]
    assert ownership == [True]
    assert service.busy and not service.join(0)
    status = service.query_status()
    assert status["recovery_required"] and not status["cleanup_safe"]
    assert status["status"] == "failed"
    assert status["request_id"] == settings["request_id"]
    assert status["error"] == "selector restoration failed"
    with pytest.raises(RuntimeError, match="Stop"):
        service.preview(settings_for(tmp_path))


def test_failed_model_readiness_remains_visible_after_status_refresh(tmp_path):
    def failed(**kwargs):
        raise YookaReadinessError("selector restoration failed", recovery_required=True)

    model = bare_model()
    model.active_microscope.camera.get_slab_readiness = failed
    settings = settings_for(tmp_path)
    settings["backend"] = "physical"
    response = model.run_command("slab_preview", settings)
    assert response["recovery_required"] and model.is_acquiring
    status = model.run_command("slab_status")
    assert status["request_id"] == settings["request_id"]
    assert status["recovery_required"] and not status["cleanup_safe"]

    controller, _, view, _ = make_controller()
    controller._request_id = settings["request_id"]
    controller.handle_status(status)
    assert controller._busy and controller._recovery_required
    assert view.buttons["preview"].options["state"] == "disabled"
    assert view.buttons["acquire"].options["state"] == "disabled"
    assert not (tmp_path / "slab").exists()
