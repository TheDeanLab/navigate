from test.model.slab_instrument_helpers import configured_service

"""Worker/UI boundary, frozen planning, cancellation, and persistent slab jobs."""

import copy
import json
import threading
from dataclasses import asdict, replace
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

import pytest

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_manifest import load_slab_manifest
from navigate.model.synthetic_sweep import SyntheticSweepBackend
from test.model.test_synthetic_slab_acquisition import make_slab, read_attempt


def settings_for(tmp_path, *, multi=False, mode="encoder"):
    plan = make_slab(multi=multi, timing_mode=mode)
    return {
        "schema_version": 1,
        "calibration": plan.calibration.to_dict(),
        "request": asdict(plan.request),
        "height_mode": "auto",
        "backend": "synthetic",
        "exposure_time_ms": 0.8,
        "output_directory": str(tmp_path / "slab"),
        "request_id": "preview-1",
    }


def frozen(service, settings):
    return service.preview(settings)["preview"]["normalized_settings"]


@pytest.mark.parametrize("value", [0.0, 100.0, 250.5])
def test_preview_freezes_additional_settling(tmp_path, value: float) -> None:
    settings = settings_for(tmp_path)
    settings["settling_time_ms"] = value
    assert frozen(SlabAcquisitionService(), settings)["settling_time_ms"] == value


@pytest.mark.parametrize("value", [-1, True, "100", None])
def test_invalid_settling_rejected_by_worker(tmp_path, value) -> None:
    settings = settings_for(tmp_path)
    settings["settling_time_ms"] = value
    with pytest.raises(ValueError, match="settling time"):
        frozen(SlabAcquisitionService(), settings)


@pytest.mark.parametrize("source", ["calibration", "explicit"])
def test_preview_preserves_optical_authoring_source(tmp_path, source):
    settings = settings_for(tmp_path)
    settings["optical_geometry_source"] = source
    assert (
        frozen(SlabAcquisitionService(), settings)["optical_geometry_source"] == source
    )


def test_preview_rejects_unknown_optical_authoring_source(tmp_path):
    settings = settings_for(tmp_path)
    settings["optical_geometry_source"] = "unknown"
    with pytest.raises(ValueError, match="Optical geometry source"):
        frozen(SlabAcquisitionService(), settings)


@pytest.mark.parametrize("mode", ["encoder", "cyclic"])
def test_preview_is_readonly_and_complete_multiheight_job_persists_identity(
    tmp_path, mode
):
    events, ownership = [], []
    service = SlabAcquisitionService(
        emit=events.append, active_changed=ownership.append
    )
    request = settings_for(tmp_path, multi=True, mode=mode)
    response = service.preview(request)
    preview = response["preview"]
    assert preview["execution_allowed"] and preview["simulation"]
    assert len(preview["height_positions_um"]) == 2
    assert len(preview["slow_positions_um"]) == 2
    assert preview["sweep_count"] == 4
    assert len(preview["sweeps"]) == 4
    assert not (tmp_path / "slab").exists()
    assert not events and not ownership
    normalized = preview["normalized_settings"]
    initial = service.start(normalized)
    assert initial["status"] == "running"
    assert service.join(10)
    assert ownership == [True, False]
    assert not service.busy
    final = service.status()
    assert final["status"] == "complete" and final["cleanup_safe"]
    assert final["complete_sweeps"] == 4
    assert final["sequence"] > initial["sequence"]
    assert events[-1] == final
    assert any(
        event["status"] == "progress" and event["height_index"] == 1 for event in events
    )
    manifest = load_slab_manifest(tmp_path / "slab")
    assert manifest.plan == make_slab(multi=True, timing_mode=mode)
    assert manifest.requested_context["exposure_time_ms"] == 0.8
    assert manifest.confirmed_context["simulation"] is True
    assert manifest.confirmed_context["physical_camera_settings_confirmed"] is False
    for attempt in manifest.attempts:
        records, checkpoint = read_attempt(attempt.result)
        assert checkpoint["complete"]
        assert len(records) == manifest.plan.sweeps[attempt.sweep_index].frame_count


def test_calibration_loaded_on_worker_is_frozen_even_if_file_changes(tmp_path):
    settings = settings_for(tmp_path)
    path = tmp_path / "calibration.json"
    path.write_text(json.dumps(settings.pop("calibration")))
    settings["calibration_path"] = str(path)
    service = SlabAcquisitionService()
    normalized = frozen(service, settings)
    path.write_text("invalid replacement")
    service.start(normalized)
    assert service.join(10)
    assert service.status()["status"] == "complete"


def test_calibration_import_does_not_require_a_valid_plan_and_invalidates_preview(
    tmp_path,
):
    service = SlabAcquisitionService()
    first = frozen(service, settings_for(tmp_path))
    calibration = make_slab().calibration.to_dict()
    value = service.import_calibration(
        {"request_id": "import", "calibration": calibration}
    )
    assert value["status"] == "calibration"
    assert value["calibration"] == calibration
    assert value["request_id"] == "import"
    with pytest.raises(ValueError, match="preview again"):
        service.start(first)
    assert not (tmp_path / "slab").exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("exposure_time_ms", 1.0),
        ("output_directory", "different"),
        ("preview_id", "stale"),
        ("backend", "physical"),
    ],
)
def test_start_requires_exact_preview_snapshot(tmp_path, field, value):
    service = SlabAcquisitionService()
    settings = frozen(service, settings_for(tmp_path))
    settings[field] = value
    with pytest.raises(ValueError, match="preview again"):
        service.start(settings)
    assert not service.busy and not (tmp_path / "slab").exists()


def test_failed_replacement_preview_invalidates_previous_token(tmp_path):
    service = SlabAcquisitionService()
    first = frozen(service, settings_for(tmp_path))
    invalid = settings_for(tmp_path)
    invalid["request"]["spacing_um"] = -1
    with pytest.raises(ValueError):
        service.preview(invalid)
    with pytest.raises(ValueError, match="preview again"):
        service.start(first)


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", True),
        ("schema_version", 2),
        ("backend", "guess"),
        ("resume", "yes"),
        ("request_id", ""),
        ("output_directory", 5),
        ("exposure_time_ms", True),
        ("exposure_time_ms", float("nan")),
        ("exposure_time_ms", 0),
        ("height_mode", "guess"),
    ],
)
def test_bad_settings_fail_without_output(tmp_path, field, value):
    settings = settings_for(tmp_path)
    settings[field] = value
    with pytest.raises((TypeError, ValueError)):
        SlabAcquisitionService().preview(settings)
    assert not (tmp_path / "slab").exists()


def test_missing_or_oversized_calibration_is_not_invented(tmp_path):
    settings = settings_for(tmp_path)
    settings.pop("calibration")
    service = SlabAcquisitionService()
    with pytest.raises(ValueError, match="Import a calibrated"):
        service.preview(settings)
    path = tmp_path / "large.json"
    path.write_bytes(b" " * (4 * 1024 * 1024 + 1))
    settings["calibration_path"] = str(path)
    with pytest.raises(ValueError, match="4 MiB"):
        service.preview(settings)


def test_documented_demo_calibration_covers_default_box_at_multiple_heights(tmp_path):
    settings = settings_for(tmp_path)
    settings.pop("calibration")
    settings["calibration_path"] = str(
        Path(__file__).parents[2] / "docs/examples/synthetic_slab_calibration.json"
    )
    settings["request"].update(
        bounds={"lower": [0, 0, 0], "upper": [100, 100, 100]},
        frame_rate_hz=120,
        focus_positions_um=[],
        slow_overlap=0.1,
        height_overlap=0.1,
    )
    service = SlabAcquisitionService()
    preview = service.preview(settings)["preview"]
    assert len(preview["height_positions_um"]) == 2
    assert len(preview["slow_positions_um"]) == 2
    service.start(preview["normalized_settings"])
    try:
        # This writes the full documented demo through the durable Zarr writer.
        # Windows CI under coverage can take over ten seconds; this checks
        # completion and saved coverage, not host filesystem throughput.
        assert service.join(60), service.status()
        assert service.status()["status"] == "complete"
        assert service.status()["complete_sweeps"] == 4
        manifest = load_slab_manifest(tmp_path / "slab")
        assert len(manifest.attempts) == 4
        assert all(attempt.execution_complete for attempt in manifest.attempts)
    finally:
        if service.busy:
            service.cancel()
            assert service.join(30), service.status()


@pytest.mark.parametrize("mode", ["list", "range"])
def test_explicit_height_controls_preserve_physical_positions(tmp_path, mode):
    settings = settings_for(tmp_path, multi=True)
    settings["height_mode"] = mode
    settings["request"]["height_positions_um"] = [-1, 1]
    settings["height_range_um"] = [-1, 1, 2]
    preview = SlabAcquisitionService().preview(settings)["preview"]
    assert preview["height_positions_um"] == [-1, 1]
    assert preview["normalized_settings"]["request"]["height_positions_um"] == [-1, 1]


def test_encoder_fast_role_change_requires_matching_calibration(tmp_path):
    settings = settings_for(tmp_path)
    settings["axis_roles"] = {
        "fast": "across",
        "slow": "travel",
        "height": "vertical",
        "focus": "objective",
    }
    with pytest.raises(ValueError, match="matching calibration"):
        SlabAcquisitionService().preview(settings)


def test_cyclic_fast_role_change_does_not_transfer_encoder_calibration(tmp_path):
    settings = settings_for(tmp_path, mode="cyclic")
    calibration = settings["calibration"]
    calibration["axes"].append({**calibration["axes"][0], "name": "alternate"})
    settings["axis_roles"] = {**calibration["roles"], "fast": "alternate"}
    normalized = frozen(SlabAcquisitionService(), settings)
    assert normalized["calibration"]["encoder_step_um"] is None
    assert normalized["calibration"]["roles"]["fast"] == "alternate"
    normalized["request"]["timing_mode"] = "encoder"
    with pytest.raises(ValueError, match="encoder"):
        SlabAcquisitionService().preview(normalized)


def test_physical_preview_uses_readbacks_but_cannot_activate_hardware(tmp_path):
    reads = []

    def readiness(period, exposure):
        reads.append((period, exposure))
        return {"software_ready": True, "physical_ready": False, "blockers": []}

    service = SlabAcquisitionService(quest_readiness=readiness)
    settings = settings_for(tmp_path)
    settings["backend"] = "physical"
    preview = service.preview(settings)["preview"]
    assert reads == [(50_000_000, 800_000)]
    assert not preview["execution_allowed"]
    assert preview["quest_readiness"]["software_ready"]
    with pytest.raises(ValueError, match="unqualified"):
        service.start(preview["normalized_settings"])
    assert not (tmp_path / "slab").exists()


def test_cancel_after_progress_keeps_partial_data_and_allows_checked_resume(tmp_path):
    service = None

    def emit(value):
        if value["status"] == "progress" and value["saved_frames"] >= 1:
            service.cancel()

    service = SlabAcquisitionService(emit=emit)
    settings = frozen(service, settings_for(tmp_path, multi=True))
    service.start(settings)
    assert service.join(10)
    assert service.status()["status"] == "cancelled"
    manifest = load_slab_manifest(tmp_path / "slab")
    assert manifest.cancelled and manifest.attempts
    assert all(item.result is not None for item in manifest.attempts)
    resumed = SlabAcquisitionService()
    settings.update(resume=True, request_id="resume-preview")
    normalized = frozen(resumed, settings)
    assert normalized["acquisition_id"] == manifest.acquisition_id
    resumed.start(normalized)
    assert resumed.join(10)
    assert resumed.status()["status"] == "complete"
    final = load_slab_manifest(tmp_path / "slab")
    assert len(final.attempts) > len(manifest.attempts)


def test_resume_changed_exposure_is_rejected_before_any_new_attempt(tmp_path):
    service = SlabAcquisitionService()
    settings = frozen(service, settings_for(tmp_path))
    service.start(settings)
    assert service.join(10)
    old = load_slab_manifest(tmp_path / "slab")
    settings.update(resume=True, exposure_time_ms=1.0, request_id="resume")
    service.start(frozen(service, settings))
    assert service.join(10)
    assert service.status()["status"] == "failed"
    assert "settings" in service.status()["error"]
    assert load_slab_manifest(tmp_path / "slab") == old


def test_job_returns_promptly_and_rejects_concurrent_work(tmp_path):
    entered, release = threading.Event(), threading.Event()

    class BlockingBackend(SyntheticSweepBackend):
        def create_session(self, spec, ring_capacity):
            entered.set()
            assert release.wait(5)
            return super().create_session(spec, ring_capacity)

    service = SlabAcquisitionService(backend_factory=BlockingBackend)
    settings = frozen(service, settings_for(tmp_path))
    try:
        response = service.start(settings)
        assert response["status"] == "running" and entered.wait(5)
        with pytest.raises(RuntimeError):
            service.start(settings)
        with pytest.raises(RuntimeError):
            service.preview(settings)
        assert service.cancel()["status"] == "cancelling"
        assert not service.join(0.001)
    finally:
        release.set()
        assert service.join(10)
    assert service.status()["status"] == "cancelled"


def test_worker_start_failure_releases_model_and_can_shut_down(tmp_path, monkeypatch):
    def cannot_start(_thread):
        raise RuntimeError("Worker unavailable")

    ownership = []
    service = SlabAcquisitionService(active_changed=ownership.append)
    settings = frozen(service, settings_for(tmp_path))
    monkeypatch.setattr(threading.Thread, "start", cannot_start)
    with pytest.raises(RuntimeError, match="Worker unavailable"):
        service.start(settings)
    assert ownership == [True, False]
    assert service.join()
    assert not (tmp_path / "slab").exists()


def test_cleanup_failure_latches_ownership_and_refuses_shutdown_and_reuse(tmp_path):
    ownership = []

    def backend(config):
        return SyntheticSweepBackend(replace(config, fail_methods=("restore_stage",)))

    service = SlabAcquisitionService(
        backend_factory=backend, active_changed=ownership.append
    )
    settings = frozen(service, settings_for(tmp_path))
    service.start(settings)
    assert not service.join(10)
    assert service.busy
    assert ownership == [True, True]
    assert not service.status()["cleanup_safe"]
    assert service.status()["recovery_required"]
    with pytest.raises(RuntimeError):
        service.start(settings)


def test_observer_failure_and_mutated_return_values_do_not_change_job(tmp_path):
    def disconnected(_payload):
        raise BrokenPipeError()

    service = SlabAcquisitionService(emit=disconnected)
    response = service.preview(settings_for(tmp_path))
    original = copy.deepcopy(response["preview"]["normalized_settings"])
    response["preview"]["normalized_settings"]["request"]["spacing_um"] = -1
    service.start(original)
    assert service.join(10)
    status = service.status()
    status["status"] = "fake"
    assert service.status()["status"] == "complete"


def bare_model():
    from navigate.model.model import Model

    model = Model.__new__(Model)
    camera = SimpleNamespace(is_acquiring=False)
    model.active_microscope = SimpleNamespace(camera=camera)
    model.microscopes = {"main": model.active_microscope}
    model.virtual_microscopes = {}
    model.is_acquiring = False
    model.data_buffer = None
    model.event_queue = Queue()
    return model


def test_reference_capture_uses_fresh_readback_and_reanchors_next_plan(tmp_path):
    from unittest.mock import Mock

    model = bare_model()
    model.active_microscope_name = "main"
    settings = settings_for(tmp_path)
    original = copy.deepcopy(settings["calibration"])
    old = model.run_command("slab_preview", settings)["preview"]["normalized_settings"]
    positions = dict(
        travel_pos=10.5, across_pos=-20.25, vertical_pos=30.75, objective_pos=9
    )
    model.active_microscope.get_stage_position = Mock(return_value=positions)
    result = model.run_command(
        "slab_reference",
        {
            "request_id": "new-reference",
            "microscope": "main",
            "calibration": original,
            "axis_roles": original["roles"],
        },
    )
    model.active_microscope.get_stage_position.assert_called_once_with(
        require_fresh=True
    )
    assert result["status"] == "calibration"
    assert result["operation"] == "reference"
    captured = result["calibration"]
    assert captured["calibration_id"] != original["calibration_id"]
    expected = copy.deepcopy(original)
    expected["calibration_id"] = captured["calibration_id"]
    for axis in expected["axes"]:
        axis["reference_um"] = positions[axis["name"] + "_pos"]
    assert captured == expected
    assert settings["calibration"] == original
    rejected = model.run_command("slab_acquire", old)
    assert rejected["status"] == "failed" and "preview again" in rejected["error"]
    settings["calibration"] = captured
    settings["request"]["focus_positions_um"] = []
    model.run_command("slab_preview", settings)
    plan = model._slab_service._plan
    assert plan.height_positions_um == (30.75,)
    assert plan.slow_positions_um == (-20.25,)
    assert plan.sweeps[0].fast_start_um == 10.5
    assert plan.sweeps[0].focus_um == 9
    assert not (tmp_path / "slab").exists()


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True, "25"])
def test_reference_capture_rejects_invalid_readback_without_partial_updates(
    tmp_path, bad
):
    model = bare_model()
    model.active_microscope_name = "main"
    settings = settings_for(tmp_path)
    calibration = copy.deepcopy(settings["calibration"])
    model.active_microscope.get_stage_position = lambda **_: dict(
        travel_pos=10, across_pos=20, vertical_pos=bad, objective_pos=8
    )
    response = model.run_command(
        "slab_reference",
        dict(
            request_id="reference",
            microscope="main",
            calibration=calibration,
            axis_roles=calibration["roles"],
        ),
    )
    assert response["status"] == "failed"
    assert "finite fresh position" in response["error"]
    assert response["cleanup_safe"]
    assert calibration == settings["calibration"]
    assert model._slab_service._plan is None


@pytest.mark.parametrize(
    "blocked", ["acquisition", "camera", "prepared", "resolution", "microscope", "slab"]
)
def test_reference_capture_rejects_busy_or_changed_microscope_before_reading(
    tmp_path, blocked
):
    from unittest.mock import Mock

    model = bare_model()
    model.active_microscope_name = "main"
    read = model.active_microscope.get_stage_position = Mock()
    settings = settings_for(tmp_path)
    calibration = settings["calibration"]
    if blocked == "acquisition":
        model.is_acquiring = True
    elif blocked == "camera":
        model.active_microscope.camera.is_acquiring = True
    elif blocked == "prepared":
        model._prepared_camera_token = (1, "main")
    elif blocked == "resolution":
        model._resolution_change_task = SimpleNamespace(
            worker=SimpleNamespace(is_alive=lambda: True)
        )
    elif blocked == "slab":
        model._slab_service = SlabAcquisitionService()
        model._slab_service._recovery_required = True
    else:
        model.active_microscope_name = "other"
    result = model.run_command(
        "slab_reference",
        dict(
            request_id="reference",
            microscope="main",
            calibration=calibration,
            axis_roles=calibration["roles"],
        ),
    )
    assert result["status"] == "failed"
    read.assert_not_called()


def test_reference_capture_keeps_encoder_role_binding_and_ignores_unselected_focus(
    tmp_path,
):
    calibration = settings_for(tmp_path)["calibration"]
    roles = {**calibration["roles"], "fast": "across", "slow": "travel", "focus": None}
    service = SlabAcquisitionService()
    response = service.capture_reference(
        dict(request_id="reference", calibration=calibration, axis_roles=roles),
        lambda: dict(travel_pos=10, across_pos=20, vertical_pos=30),
    )
    assert response["calibration"]["roles"] == calibration["roles"]
    assert response["calibration"]["axes"][-1] == calibration["axes"][-1]


def test_model_routes_slab_without_legacy_shared_buffer_or_feature_pipeline(tmp_path):
    model = bare_model()
    preview = model.run_command("slab_preview", settings_for(tmp_path))
    model.run_command("slab_acquire", preview["preview"]["normalized_settings"])
    assert model._slab_service.join(10)
    assert not model.is_acquiring
    assert model.run_command("slab_status")["status"] == "complete"
    assert model.event_queue.get_nowait()[0] == "slab_status"


@pytest.mark.parametrize("busy", ["acquisition", "camera", "prepared", "resolution"])
def test_model_rejects_preview_during_legacy_hardware_ownership(tmp_path, busy):
    model = bare_model()
    if busy == "acquisition":
        model.is_acquiring = True
    elif busy == "camera":
        model.active_microscope.camera.is_acquiring = True
    elif busy == "prepared":
        model._prepared_camera_token = (1, "main")
    else:
        model._resolution_change_task = SimpleNamespace(
            worker=SimpleNamespace(is_alive=lambda: True)
        )
    response = model.run_command("slab_preview", settings_for(tmp_path))
    assert response["status"] == "failed"
    assert "finish device changes" in response["error"]
    assert response["request_id"] == "preview-1"
    assert response["cleanup_safe"]
    assert not model._slab_service.busy


def test_model_invalid_output_is_a_structured_safe_rejection(tmp_path):
    model = bare_model()
    settings = settings_for(tmp_path)
    settings["output_directory"] = ""
    response = model.run_command("slab_preview", settings)
    rejected = model.run_command(
        "slab_acquire", response["preview"]["normalized_settings"]
    )
    assert rejected["status"] == "failed"
    assert rejected["cleanup_safe"] and not rejected["recovery_required"]
    assert rejected["sequence"] > response["sequence"]
    assert "output directory" in rejected["error"]
    assert not model.is_acquiring


@pytest.mark.parametrize("command", ["slab_status", "slab_cancel"])
def test_model_explicit_idle_query_can_resolve_an_acquire_that_never_arrived(
    tmp_path, command
):
    model = bare_model()
    preview = model.run_command("slab_preview", settings_for(tmp_path))
    status = model.run_command(command)
    assert status["status"] == "idle" and status["cleanup_safe"]
    assert status["request_id"] == preview["request_id"]
    assert status["sequence"] > preview["sequence"]
    assert not model.is_acquiring


def test_model_legacy_acquire_cannot_run_continuous_slab_features():
    model = bare_model()
    model.data_buffer = [object()]
    model.configuration = {
        "experiment": {"MicroscopeState": {"image_mode": "continuous-slab"}}
    }
    with pytest.raises(RuntimeError, match="frozen preview"):
        model.run_command("acquire")
    assert not model.is_acquiring


def test_model_stop_routes_to_slab_and_terminate_retains_unreleased_devices():
    model = bare_model()
    calls = []
    model._slab_service = SimpleNamespace(
        busy=True,
        cancel=lambda: calls.append("cancel") or {"status": "cancelling"},
        join=lambda **kwargs: False,
    )
    assert model.run_command("stop")["status"] == "cancelling"
    with pytest.raises(RuntimeError, match="complete cleanup"):
        model.run_command("move_stage", {})
    with pytest.raises(RuntimeError, match="devices remain owned"):
        model.run_command("terminate")
    assert calls == ["cancel", "cancel"]


def test_installed_physical_service_requires_scope_confirmation(tmp_path):
    from unittest.mock import Mock

    factory = Mock(side_effect=AssertionError("Unconfirmed backend constructed"))
    readback = Mock(return_value={"camera_family": "generic", "blockers": []})
    service = SlabAcquisitionService(
        physical_backend_factory=factory, camera_readiness=readback
    )
    value = settings_for(tmp_path)
    value["backend"] = "physical"
    value["request"]["frame_rate_hz"] = 10.0
    value["request"]["spacing_um"] = 1.4
    preview = service.preview(value)["preview"]
    assert not preview["execution_allowed"]
    assert any("scope-only" in blocker for blocker in preview["blockers"])
    assert preview["camera_readiness"]["camera_family"] == "generic"
    factory.assert_not_called()
    readback.assert_called_once_with(100_000_000, 800_000)
    with pytest.raises(ValueError, match="unqualified"):
        service.start(preview["normalized_settings"])
    assert not (tmp_path / "slab").exists()


@pytest.mark.parametrize("settling", [0.0, 100.0, 20000.0])
def test_physical_service_uses_backend_and_reports_actual_cadence(
    tmp_path, settling: float
) -> None:
    class Backend(SyntheticSweepBackend):
        def create_session(self, spec, ring_capacity):
            # Allow the production writer thread to run as virtual events advance.
            import time

            session = super().create_session(spec, ring_capacity)
            advance = session.clock.advance_to

            def yield_and_advance(target):
                time.sleep(0.001)
                advance(target)

            session.clock.advance_to = yield_and_advance
            return session

        def confirmed_context(self):
            return {
                "simulation": False,
                "scope_only": True,
                "physical_camera_settings_confirmed": True,
            }

    seen = []

    def factory(settings):
        seen.append(settings)
        return Backend()

    service = configured_service(factory)
    value = settings_for(tmp_path)
    value.update(backend="physical", scope_only=True, exposure_time_ms=10.0)
    value["settling_time_ms"] = settling
    value["request"]["frame_rate_hz"] = 10.0
    value["request"]["spacing_um"] = 1.4
    preview = service.preview(value)["preview"]
    assert preview["execution_allowed"] and not preview["simulation"]
    assert preview["normalized_settings"]["request"]["frame_rate_hz"] == pytest.approx(
        13.75 / 1.4
    )
    assert seen[-1]["settling_time_ms"] == settling
    service.start(preview["normalized_settings"])
    assert service.join(10)
    assert service.status()["status"] == "complete", service.status()
    assert service.status()["simulation"] is False
    manifest = load_slab_manifest(tmp_path / "slab")
    assert manifest.confirmed_context["scope_only"] is True
    assert manifest.confirmed_context["simulation"] is False
    assert manifest.requested_context.get("settling_time_ms", 0) == settling
    assert manifest.options.sweep_timeout_ns >= (2 * settling / 1000 + 30) * 1e9


@pytest.mark.parametrize("verified", [False, True])
def test_recovery_only_releases_ownership_after_backend_verification(verified):
    events, ownership = [], []
    service = SlabAcquisitionService(
        emit=events.append, active_changed=ownership.append
    )
    backend = SimpleNamespace(
        sessions=[SimpleNamespace(restored=verified)], recover=lambda: verified
    )
    service._backend = backend
    service._settings = {"request_id": "recover"}
    service._recovery_required = True
    service.recover()
    service.join(5)
    assert service.busy is not verified
    assert service.status()["cleanup_safe"] is verified
    assert ownership[-1] is not verified
    assert service.status()["status"] == ("recovered" if verified else "failed")


@pytest.mark.parametrize(
    "method,args",
    [
        ("move_stage", ({"z_abs": 0},)),
        ("get_stage_position", ()),
        ("query_select_microscope", ("scope",)),
        ("update_stage_limits", ("scope",)),
        ("change_resolution", ("scope",)),
        ("prepare_camera_buffers", ("scope",)),
        ("cancel_prepared_capture", ()),
        ("update_mirror", ()),
        ("prepare_acquisition", ()),
        ("end_acquisition", ()),
    ],
)
def test_direct_model_calls_cannot_bypass_slab_device_ownership(method, args):
    from navigate.model.model import Model

    model = Model.__new__(Model)
    model._slab_service = SimpleNamespace(busy=True)
    with pytest.raises(RuntimeError, match="slab owns"):
        getattr(model, method)(*args)


def test_direct_stage_stop_requests_coordinated_slab_cancel():
    from unittest.mock import Mock
    from navigate.model.model import Model

    model = Model.__new__(Model)
    model._slab_service = SimpleNamespace(busy=True, cancel=Mock())
    model.stop_stage()
    model._slab_service.cancel.assert_called_once_with()


@pytest.mark.parametrize(
    "field,value,match",
    [
        ("frame_rate_hz", 20.0, "operating point"),
        ("exposure_time_ms", 1.0, "operating point"),
    ],
)
def test_installed_profile_rejects_unsupported_timing_before_backend(
    tmp_path, field, value, match
):
    from unittest.mock import Mock

    factory = Mock()
    service = configured_service(factory)
    request = settings_for(tmp_path)
    request.update(backend="physical", scope_only=True, exposure_time_ms=10.0)
    request["request"]["frame_rate_hz"] = 10.0
    request["request"]["spacing_um"] = 1.4
    if field == "frame_rate_hz":
        request["request"][field] = value
    else:
        request[field] = value
    with pytest.raises(ValueError, match=match):
        service.preview(request)
    factory.assert_not_called()


@pytest.mark.parametrize(
    "cleanup_name, recoverable",
    [
        ("writer.close", False),
        ("writer.close (000473)", False),
        ("finalize_position", True),
        ("restore_camera (000473)", True),
        ("stop_camera (camera:1)", True),
        ("restore_stage (shared)", True),
        ("restore_polling (shared)", True),
        ("unknown_cleanup (shared)", False),
    ],
)
@pytest.mark.parametrize("cancelled", [False, True])
def test_hardware_recovery_distinguishes_device_return_from_writer_ownership(
    tmp_path: Path, cleanup_name: str, recoverable: bool, cancelled: bool
) -> None:
    from unittest.mock import Mock

    backend = SyntheticSweepBackend()
    backend.recover = Mock(return_value=True)
    service = SlabAcquisitionService()
    service._backend = backend
    settings = settings_for(tmp_path)
    settings["acquisition_id"] = "writer-failure"
    settings["resume"] = False
    service._settings = settings
    attempt = SimpleNamespace(
        complete=False,
        error="writer timeout",
        cleanup_errors=(cleanup_name + ": cleanup unconfirmed",),
    )
    coordinator = SimpleNamespace(
        run_slab=Mock(
            return_value=SimpleNamespace(
                complete=False, cancelled=cancelled, attempts=[attempt]
            )
        )
    )
    service._run(make_slab(), settings, backend, coordinator)
    assert service.busy
    assert service.status()["status"] == ("cancelled" if cancelled else "failed")
    if cancelled:
        assert service.status()["error"] == "Slab cancelled"
    service.recover()
    assert service.join(5) is recoverable
    backend.recover.assert_called_once_with()
    assert service.busy is not recoverable
    assert service.status()["cleanup_safe"] is recoverable
    if not recoverable:
        assert "writer/coordinator ownership" in service.status()["error"]


@pytest.mark.parametrize("uncertain", [False, True])
def test_start_rechecks_preflight_and_preserves_new_backend_on_failure(
    tmp_path, uncertain
):
    class ReadbackFailure(RuntimeError):
        recovery_required = uncertain

    class Backend(SyntheticSweepBackend):
        fail = False

        def preflight(self, plan):
            if self.fail:
                raise ReadbackFailure("device changed since preview")
            super().preflight(plan)

        def confirmed_context(self):
            return {"simulation": False}

        def recover(self):
            return True

    initial, changed = Backend(), Backend()
    changed.fail = True
    backends = iter((initial, changed))
    service = configured_service(lambda _: next(backends))
    value = settings_for(tmp_path)
    value.update(backend="physical", scope_only=True, exposure_time_ms=10.0)
    value["request"]["frame_rate_hz"] = 10.0
    value["request"]["spacing_um"] = 1.4
    frozen = service.preview(value)["preview"]["normalized_settings"]
    with pytest.raises(ReadbackFailure):
        service.start(frozen)
    assert service._backend is changed
    assert service._plan is None
    assert not (tmp_path / "slab").exists()
    assert service.busy is uncertain
    if uncertain:
        service.recover()
        assert not service.join(5)
        assert service.busy  # An empty session list cannot prove readback cleanup.
    else:
        with pytest.raises(ValueError, match="preview again"):
            service.start(frozen)


def test_failed_coordinator_reservation_does_not_write_other_run_evidence(tmp_path):
    from unittest.mock import Mock

    backend = SyntheticSweepBackend()
    backend.confirmed_context = lambda: {"simulation": False}
    service = SlabAcquisitionService()
    settings = settings_for(tmp_path)
    settings.update(backend="physical", acquisition_id="not-owned", resume=False)
    from test.model.slab_instrument_helpers import instrument

    settings.update(
        instrument=instrument().to_dict(),
        instrument_microscope="test",
        instrument_bindings={},
        instrument_fingerprint=instrument().fingerprint,
        operating_point=instrument().operating_point(10, 10, spacing_um=1.4),
    )
    output = tmp_path / "slab"
    output.mkdir()
    evidence = output / "hardware-evidence.json"
    evidence.write_text("other acquisition")
    coordinator = SimpleNamespace(
        run_slab=Mock(side_effect=RuntimeError("directory already owned"))
    )
    service._run(make_slab(), settings, backend, coordinator)
    assert evidence.read_text() == "other acquisition"


@pytest.mark.parametrize("restored", [False, True])
def test_physical_recovery_records_outcome_without_overwriting_failed_attempt(
    tmp_path, restored
):
    from unittest.mock import Mock

    output = tmp_path / "run"
    output.mkdir()
    original = output / "hardware-evidence.json"
    original.write_text("original failure")
    backend = SimpleNamespace(
        sessions=[SimpleNamespace(restored=restored)],
        recover=Mock(return_value=restored),
        confirmed_context=lambda: {
            "simulation": False,
            "sessions": [{"restored": restored}],
        },
    )
    service = SlabAcquisitionService()
    service._backend = backend
    service._settings = {
        "backend": "physical",
        "request_id": "recovery",
        "output_directory": str(output),
    }
    service._recovery_required = True
    service.recover()
    service.join(5)
    record = json.loads((output / "hardware-recovery.json").read_text())
    assert record["cleanup_safe"] is restored
    assert record["hardware"]["sessions"][0]["restored"] is restored
    assert bool(record["error"]) is not restored
    assert record["completed_at_unix_ns"] > 0
    assert original.read_text() == "original failure"


def test_recovery_persistence_failure_retains_ownership_until_retry(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock
    import navigate.model.slab_manifest as manifest_module

    backend = SimpleNamespace(
        sessions=[SimpleNamespace(restored=True)],
        recover=Mock(return_value=True),
        confirmed_context=lambda: {"simulation": False},
    )
    service = SlabAcquisitionService()
    service._backend = backend
    service._settings = {
        "backend": "physical",
        "request_id": "recovery",
        "output_directory": str(tmp_path),
    }
    service._recovery_required = True
    with monkeypatch.context() as patch:
        patch.setattr(
            manifest_module,
            "_atomic_json",
            Mock(side_effect=OSError("disk write failed")),
        )
        service.recover()
        assert not service.join(5)
        assert service.busy and "record could not be saved" in service.status()["error"]
    service.recover()
    assert service.join(5)
    assert service.status()["cleanup_safe"] is True
    assert (tmp_path / "hardware-recovery.json").is_file()


@pytest.mark.parametrize("stale_backend", [False, True])
def test_preview_recovery_targets_failed_camera_not_previous_backend(
    tmp_path, stale_backend
):
    from unittest.mock import Mock
    from navigate.model.devices.camera.yooka_slab import YookaReadinessError

    recover_camera = Mock(side_effect=[False, True])
    old = SimpleNamespace(recover=Mock(return_value=True), sessions=[])

    def readiness(*args):
        raise YookaReadinessError(
            "selector rollback failed", recovery_required=True, recover=recover_camera
        )

    service = SlabAcquisitionService(camera_readiness=readiness)
    service._backend = old if stale_backend else None
    settings = settings_for(tmp_path)
    settings["backend"] = "physical"
    with pytest.raises(YookaReadinessError):
        service.preview(settings)
    assert service._backend is None and service.busy
    assert service.recover()["request_id"] == settings["request_id"]
    assert not service.join(5) and service.busy
    service.recover()
    assert service.join(5) and not service.busy
    assert service.status()["cleanup_safe"]
    assert service.status()["request_id"] == settings["request_id"]
    old.recover.assert_not_called()
    assert recover_camera.call_count == 2
