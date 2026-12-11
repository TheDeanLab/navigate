"""Instrument configuration and adapter boundaries, without physical devices."""

from copy import deepcopy
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock
import json
import numpy as np
import pytest

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.physical_sweep import PhysicalEncoderBackend
from navigate.model.slab_device_interfaces import (
    SlabStageAdapter,
    SlabMotionSession,
    SlabCameraAdapter,
    SlabCameraCapture,
    register_slab_adapter,
)
from navigate.model.frame_pipeline import FrameBatch, FrameStream
from navigate.model.sweep_contract import SweepSpec
from navigate.model.devices.daq.ni_encoder import (
    NIEncoderStatus,
    NIEncoderDevice,
    NIEncoderExecutor,
    NIEncoderError,
)
from test.model.slab_instrument_helpers import (
    instrument,
    inventory,
    instrument_configuration,
    configured_service,
)
from test.model.test_slab_acquisition import settings_for
from navigate.model.synthetic_sweep import SyntheticSweepBackend
from test.model.test_synthetic_slab_acquisition import make_slab


def test_profile_snapshot_is_immutable_and_serialization_is_stable():
    source = instrument().to_dict()
    value = SlabInstrument.from_dict(source)
    source["camera"]["serial_number"] = "changed"
    returned = value.to_dict()
    returned["stage"]["axes"]["fast"] = "another-axis"
    assert value.fingerprint == instrument().fingerprint
    assert SlabInstrument.from_dict(json.loads(value.configuration_json)) == value


@pytest.mark.parametrize(
    "path,value",
    [
        (("schema_version",), 2),
        (("schema_version",), True),
        (("illumination_mode",), "laser"),
        (("stage", "axes", "slow"), "z"),
        (("stage", "encoder_counts_per_mm"), 0),
        (("motion", "max_height_span_um"), 2001),
        (("motion", "max_frames"), True),
        (("camera", "serial_number"), ""),
        (("camera", "shape"), [2304, -1]),
        (("camera", "dtype"), "uint8"),
        (("daq", "devices", "counter", "serial_number"), 45541015),
        (("daq", "devices", "counter", "name"), "PXI1Slot4"),
        (("native", "sample_clock"), "counter/PXI_Trig1"),
        (("native", "timestamp_hz"), 1000),
        (
            ("native", "latched_counters"),
            ["counter/ctr0", "counter/ctr4", "counter/ctr5", "counter/ctr6"],
        ),
        (("native", "sync_input"), "unknown/port0/line0"),
    ],
)
def test_invalid_profile_fails_without_device_access(path, value):
    data = instrument().to_dict()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises((ValueError, TypeError, KeyError)):
        SlabInstrument.from_dict(data)


def test_native_input_cannot_share_waveform_port_even_on_different_line():
    data = instrument().to_dict()
    data["native"].update(
        sync_input="waveform/port0/line7", export_terminal="waveform/PXI_Trig0"
    )
    with pytest.raises(ValueError, match="conflicts"):
        SlabInstrument.from_dict(data)


def test_renamed_ni_devices_resolve_by_identity_and_all_routes_follow():
    devices = inventory()[::-1]
    for i, device in enumerate(devices):
        device["name"] = f"Renamed{i}"
    resolved = instrument().resolved(devices)
    p = resolved.program(20, native=True)
    assert p.device == "Renamed0"
    assert p.encoder_terminal == "/Renamed0/PFI0"
    assert p.receiver.sync_input == "Renamed1/port0/line0"
    assert p.receiver.sample_clock == "Renamed2/PXI_Trig0"
    assert p.receiver.latched_counters == tuple(f"Renamed2/ctr{i}" for i in range(3, 7))
    assert all("pxi1slot" not in resource for resource in p.resources)
    assert resolved.fingerprint != instrument().fingerprint


@pytest.mark.parametrize(
    "change", ["missing", "duplicate", "simulated", "model", "serial"]
)
def test_unconfirmed_ni_identity_is_rejected(change):
    devices = inventory()
    if change == "missing":
        devices.pop()
    elif change == "duplicate":
        devices.append(deepcopy(devices[0]))
    elif change == "simulated":
        devices[0]["is_simulated"] = True
    elif change == "model":
        devices[0]["product_type"] = "different"
    else:
        devices[0]["serial_number"] += 1
    with pytest.raises(ValueError, match="identity"):
        instrument().resolved(devices)


def test_operating_point_reports_quantized_cadence_and_rejects_unqualified_rate():
    p = instrument().operating_point(10, 10, spacing_um=1.4)
    assert p["spacing_um"] / p["speed_um_s"] * 1000 == pytest.approx(101.8181818)
    with pytest.raises(ValueError, match="operating point"):
        instrument().operating_point(20, 10, spacing_um=1.4)


@pytest.mark.parametrize("rate", [10, 13.75 / 1.4])
@pytest.mark.parametrize("spacing", [1.4, 2.8])
def test_operating_point_distinguishes_equal_cadences_by_spacing(rate, spacing):
    data = instrument().to_dict()
    second = dict(
        data["timing"]["operating_points"][0], spacing_um=2.8, speed_um_s=27.5
    )
    data["timing"]["operating_points"].append(second)
    profile = SlabInstrument.from_dict(data)
    point = profile.operating_point(rate, 10, spacing_um=spacing)
    assert point["spacing_um"] == spacing
    assert point["speed_um_s"] == pytest.approx(spacing * 13.75 / 1.4)
    with pytest.raises(ValueError, match="operating point"):
        profile.operating_point(rate, 10, spacing_um=2)


@pytest.mark.parametrize("interval", [100, 1.4 / 13.75 * 1000])
def test_indistinguishable_operating_points_rejected_at_load(interval):
    data = instrument().to_dict()
    data["timing"]["operating_points"].append(
        dict(data["timing"]["operating_points"][0], nominal_interval_ms=interval)
    )
    with pytest.raises(ValueError, match="Indistinguishable"):
        SlabInstrument.from_dict(data)


@pytest.mark.parametrize("spacing", [1.4, 2.8])
@pytest.mark.parametrize("mode", ["normal", "mechanical"])
def test_preview_selects_quantized_spacing_and_accepts_its_normalized_rate(
    tmp_path, spacing, mode
):
    data = instrument().to_dict()
    data["timing"]["operating_points"].append(
        dict(data["timing"]["operating_points"][0], spacing_um=2.8, speed_um_s=27.5)
    )
    profile = SlabInstrument.from_dict(data)

    def factory(settings):
        backend = SyntheticSweepBackend()
        backend.instrument = profile
        backend.confirmed_context = lambda: {
            "simulation": False,
            "instrument_fingerprint": profile.fingerprint,
        }
        return backend

    service = SlabAcquisitionService(
        physical_backend_factory=factory,
        instrument_configuration=lambda: {"microscope": "test", "profile": data},
    )
    settings = settings_for(tmp_path)
    settings.update(backend="physical", scope_only=True, exposure_time_ms=10)
    settings["request"].update(
        frame_rate_hz=10, spacing_um=spacing + 0.098, spacing_mode=mode
    )
    frozen = service.preview(settings)["preview"]["normalized_settings"]
    assert frozen["operating_point"]["spacing_um"] == spacing
    assert frozen["request"]["frame_rate_hz"] == pytest.approx(13.75 / 1.4)
    again = service.preview(frozen)["preview"]["normalized_settings"]
    assert again["operating_point"] == frozen["operating_point"]
    assert not (tmp_path / "slab").exists()


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(
    "missing", ["get_slab_device_inventory", "preflight_slab_program", "capture"]
)
def test_incompatible_daq_reports_readiness_before_device_access(native, missing):
    from navigate.model.physical_native_raster import PhysicalNativeRasterBackend

    capture = "create_native_encoder_sweep" if native else "create_encoder_sweep"
    methods = {
        name: MagicMock()
        for name in ("get_slab_device_inventory", "preflight_slab_program", capture)
    }
    del methods[capture if missing == "capture" else missing]
    backend = PhysicalNativeRasterBackend if native else PhysicalEncoderBackend
    profile = instrument().to_dict()
    with pytest.raises(ValueError, match="real shared NI DAQ"):
        backend(
            camera=object(),
            stage=object(),
            daq=SimpleNamespace(**methods),
            instrument=profile,
            operating_point=profile["timing"]["operating_points"][0],
        )
    for operation in methods.values():
        operation.assert_not_called()


@pytest.mark.parametrize(
    "change", ["profile", "microscope", "stage_binding", "stage_limit"]
)
def test_configuration_change_invalidates_preview_before_new_backend(tmp_path, change):
    seen = []

    def factory(settings):
        seen.append(settings)
        backend = SyntheticSweepBackend()
        backend.confirmed_context = lambda: {"simulation": False}
        return backend

    service = configured_service(factory)
    current = instrument_configuration()
    current["bindings"] = {
        "stage": {
            "axes_mapping": ["X", "Y", "Z"],
            **{
                f"{axis}_{bound}": limit
                for axis in ("travel", "across", "vertical", "objective")
                for bound, limit in (("min", -100), ("max", 100))
            },
        }
    }
    service._instrument_configuration = lambda: current
    settings = settings_for(tmp_path)
    settings.update(backend="physical", scope_only=True, exposure_time_ms=10)
    settings["request"]["frame_rate_hz"] = 10
    settings["request"]["spacing_um"] = 1.4
    frozen = service.preview(settings)["preview"]["normalized_settings"]
    if change == "profile":
        current["profile"]["profile_id"] = "changed"
    elif change == "microscope":
        current["microscope"] = "another"
    elif change == "stage_limit":
        current["bindings"]["stage"]["vertical_max"] = 50
    else:
        current["bindings"]["stage"]["axes_mapping"][0] = "W"
    with pytest.raises(ValueError, match="changed"):
        service.start(frozen)
    assert len(seen) == 1 and not service.busy
    assert not (tmp_path / "slab").exists()


def test_missing_profile_never_uses_commissioning_example(tmp_path):
    factory = MagicMock()
    service = SlabAcquisitionService(physical_backend_factory=factory)
    settings = settings_for(tmp_path)
    settings.update(backend="physical", scope_only=True, exposure_time_ms=10)
    with pytest.raises(ValueError, match="Configure"):
        service.preview(settings)
    factory.assert_not_called()


def test_changed_device_is_detected_before_first_output_write(monkeypatch):
    program = instrument().program(2)
    executor = NIEncoderExecutor(program)
    executor.expect_devices({"PXI1Slot4": ("PXIe-6738", 45541015)})
    executor._identities = {"pxi1slot4": NIEncoderDevice("PXI1Slot4", "PXIe-6738", 1)}
    monkeypatch.setattr(executor, "_discover", lambda: None)
    inhibit = MagicMock()
    monkeypatch.setattr(executor, "_set_inhibit", inhibit)
    with pytest.raises(NIEncoderError, match="identity"):
        executor.prepare()
    inhibit.assert_not_called()
    assert not executor._tasks


def test_non_asi_stage_and_non_dcam_camera_use_only_defined_interfaces(monkeypatch):
    """Alternative adapters need no Tiger handle, axis letters or DCAM methods."""
    calls = []

    class Motion(SlabMotionSession):
        def set_cancel_check(self, check):
            self.check = check

        def prepare(self):
            calls.append("motion.prepare")

        def verify_ready(self):
            calls.append("motion.ready")

        def start(self):
            calls.append("motion.start")

        def poll_idle(self):
            return True

        def wait_until_stopped(self):
            calls.append("motion.stationary")

        def stop(self, *, natural):
            calls.append(("motion.stop", natural))

        def restore(self):
            calls.append("motion.restore")

        def finalize_position(self, *, success):
            calls.append(("motion.return", success))

        def release(self):
            calls.append("motion.release")

    class Stage(SlabStageAdapter):
        supports_encoder_frame_events = True

        def __init__(self, **kwargs):
            self.connection = kwargs["stage"]

        def preflight(self, plan, *, native):
            assert not native
            calls.append("stage.preflight")

        def create_session(self, specs, evidence):
            return Motion()

        def confirmed_context(self):
            return {
                "axis_bindings": {
                    "fast": "axis-4",
                    "slow": "axis-7",
                    "height": "axis-9",
                }
            }

    class Capture(SlabCameraCapture):
        def arm(self):
            self.capture_started = self.receipts_armed = True

        def stop_capture(self):
            calls.append("camera.stop")
            return True

        def restore(self):
            calls.append("camera.restore")
            self.receipts_armed = False

    class Camera(SlabCameraAdapter):
        def __init__(self, **kwargs):
            self.connection = kwargs["camera"]

        def preflight(self, **kwargs):
            calls.append("camera.preflight")

        def create_capture(self, spec, ring_capacity, evidence):
            return Capture()

    register_slab_adapter("test-stage-interface", Stage, category="stage")
    register_slab_adapter("test-camera-interface", Camera, category="camera")
    profile = instrument().to_dict()
    profile["stage"]["adapter"] = "test-stage-interface"
    profile["camera"].update(
        adapter="test-camera-interface",
        transport="frame-grabber-test",
        serial_number="other-camera",
        shape=[2, 2],
    )
    raw_camera = SimpleNamespace(
        is_acquiring=False,
        get_frame_receipts=lambda **kw: FrameBatch(camera_count=0),
        copy_frame=lambda receipt, target: target.fill(42),
    )
    ni = MagicMock()
    ni.poll.return_value = NIEncoderStatus("armed", 0, 0, 0, 0, 0, False)
    ni.close.return_value = True
    daq = MagicMock()
    daq.get_slab_device_inventory.return_value = inventory()
    daq.create_encoder_sweep.return_value = ni
    backend = PhysicalEncoderBackend(
        camera=raw_camera,
        stage=object(),
        daq=daq,
        instrument=profile,
        operating_point=profile["timing"]["operating_points"][0],
        scope_only=True,
        controller_exclusive=True,
    )
    original = make_slab()
    sweep = replace(
        original.sweeps[0],
        view=replace(original.sweeps[0].view, shape=(2, 2)),
        frame_count=2,
        valid_frame_stop=2,
        signed_step_um=1.4,
        speed_um_s=13.75,
        focus_um=None,
    )
    plan = replace(original, sweeps=(sweep,))
    backend.preflight(plan)
    spec = SweepSpec(
        sweep,
        FrameStream("a", "0", 0, "other-camera"),
        "encoder",
        101818182,
        0,
        0,
        (1, 1, 1, 2),
    )
    session = backend.create_session(spec, 2)
    session.prepare()
    session.arm_camera()
    session.arm_daq()
    session.arm_receiver()
    session.start_scan()
    session.inhibit_outputs()
    session.stop_stage()
    session.stop_camera()
    session.restore_camera()
    session.restore_daq()
    session.restore_stage()
    session.restore_polling()
    assert session.restored
    assert (
        calls.index("motion.ready")
        < calls.index("motion.start")
        < calls.index("camera.stop")
        < calls.index("motion.release")
    )
    assert backend.describe(sweep).camera_id == "other-camera"
    assert backend.confirmed_context()["axis_bindings"]["fast"] == "axis-4"


def test_abstract_adapters_cannot_claim_support_without_required_methods():
    with pytest.raises(TypeError):
        SlabStageAdapter()
    with pytest.raises(TypeError):
        SlabCameraAdapter()
    with pytest.raises(TypeError):
        register_slab_adapter("invalid", object, category="stage")


@pytest.mark.parametrize("execution", ["independent", "native"])
def test_physical_preview_uses_current_stage_bounds_not_old_calibration(
    tmp_path: Path, execution: str
) -> None:
    """Widening bounds works; shrinking them rejects targets before backend creation."""
    seen = []

    def factory(settings):
        seen.append(settings)
        backend = SyntheticSweepBackend()
        backend.confirmed_context = lambda: {"simulation": False}
        backend.execution_groups = lambda plan: tuple((s,) for s in plan.sweeps)
        return backend

    service = configured_service(factory)
    current = instrument_configuration()
    stage = {
        f"{axis}_{bound}": limit
        for axis in ("travel", "across", "vertical", "objective")
        for bound, limit in (("min", -100), ("max", 100))
    }
    current["bindings"] = {"stage": stage}
    service._instrument_configuration = lambda: current
    settings = settings_for(tmp_path)
    settings.update(
        backend="physical",
        scope_only=True,
        exposure_time_ms=10,
        scan_execution=execution,
        native_sync_confirmed=True,
    )
    settings["request"].update(frame_rate_hz=10, spacing_um=1.4)
    # Stale calibration would reject this request without current stage bounds.
    for axis in settings["calibration"]["axes"]:
        if axis["name"] == "travel":
            axis["limits_um"] = [-1, 1]
    preview = service.preview(settings)["preview"]
    frozen = preview["normalized_settings"]["calibration"]
    assert next(a for a in frozen["axes"] if a["name"] == "travel")["limits_um"] == [
        -100,
        100,
    ]
    assert settings["calibration"]["axes"][0]["limits_um"] == [-1, 1]
    assert not (tmp_path / "slab").exists()
    count = len(seen)
    stage["travel_max"] = 1
    with pytest.raises(ValueError, match="limits"):
        service.preview(settings)
    assert len(seen) == count


def test_physical_preview_requires_complete_current_stage_bounds(
    tmp_path: Path,
) -> None:
    service = configured_service(MagicMock())
    current = instrument_configuration()
    current["bindings"] = {"stage": {}}
    service._instrument_configuration = lambda: current
    settings = settings_for(tmp_path)
    settings.update(backend="physical", scope_only=True)
    with pytest.raises(ValueError, match="Advanced Stage"):
        service.preview(settings)


def test_relocated_stage_window_preserves_calibration_origin(tmp_path: Path) -> None:
    """A new legal window must not require moving the calibrated geometric origin."""

    def factory(settings):
        backend = SyntheticSweepBackend()
        backend.confirmed_context = lambda: {"simulation": False}
        return backend

    service = configured_service(factory)
    current = instrument_configuration()
    stage = {
        f"{axis}_{bound}": limit
        for axis in ("travel", "across", "vertical", "objective")
        for bound, limit in (("min", -100), ("max", 100))
    }
    stage.update(travel_min=100, travel_max=200)
    current["bindings"] = {"stage": stage}
    service._instrument_configuration = lambda: current
    settings = settings_for(tmp_path)
    settings.update(backend="physical", scope_only=True, exposure_time_ms=10)
    settings["request"].update(
        frame_rate_hz=10,
        spacing_um=1.4,
        bounds={"lower": [101, -1, -1], "upper": [104, 1, 1]},
    )
    preview = service.preview(settings)["preview"]
    calibration = preview["normalized_settings"]["calibration"]
    axis = next(a for a in calibration["axes"] if a["name"] == "travel")
    assert axis["reference_um"] == 0
    assert axis["limits_um"] == [100, 200]
    assert calibration["views"] == settings["calibration"]["views"]
