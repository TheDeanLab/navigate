"""Bind editable optics to frozen slab plans before any physical device access."""

from copy import deepcopy
import math
from unittest.mock import MagicMock

import numpy as np
import pytest

from navigate.model.slab_acquisition import SlabAcquisitionService, _normalize
from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_optical_geometry import default_optical_geometry
from test.model.slab_instrument_helpers import instrument_configuration
from test.model.test_slab_acquisition import settings_for


def optical_settings(tmp_path):
    settings = settings_for(tmp_path)
    settings["acquisition_id"] = "optical-binding"
    settings["optical_geometry"] = default_optical_geometry(
        SlabCalibration.from_dict(settings["calibration"])
    )
    return settings


def test_imported_optics_preserve_existing_planning_and_normalized_geometry(tmp_path):
    settings = optical_settings(tmp_path)
    without_optics = deepcopy(settings)
    without_optics.pop("optical_geometry")
    baseline, baseline_plan = _normalize(without_optics)
    normalized, plan = _normalize(settings)
    assert plan == baseline_plan
    assert normalized["calibration"] == baseline["calibration"]
    assert normalized["optical_geometry"] == settings["optical_geometry"]


@pytest.mark.parametrize("angle", [-45, 35])
@pytest.mark.parametrize("direction", [1, -1])
def test_nominal_optics_change_planned_geometry_and_normalize_idempotently(
    tmp_path, angle, direction
):
    settings = optical_settings(tmp_path)
    settings["request"]["direction"] = direction
    _, baseline = _normalize(settings)
    view = settings["optical_geometry"]["views"][0]
    view.update(mode="angle_xz", angle_xz_deg=angle)
    view["qualification"]["status"] = "nominal"
    normalized, plan = _normalize(settings)
    again, second_plan = _normalize(normalized)
    assert again == normalized
    assert second_plan == plan
    assert plan.calibration.axes == baseline.calibration.axes
    assert plan.calibration.roles == baseline.calibration.roles
    assert plan.calibration.calibration_id != baseline.calibration.calibration_id
    theta = math.radians(angle)
    np.testing.assert_allclose(
        plan.calibration.views[0].row_vector_um,
        [math.cos(theta), 0, math.sin(theta)],
    )
    assert plan.sweeps[0].frame_count > baseline.sweeps[0].frame_count
    assert plan.sweeps[0].origin_um != baseline.sweeps[0].origin_um
    sweep = plan.sweeps[0]
    np.testing.assert_allclose(
        np.subtract(sweep.image_center(1), sweep.image_center(0)),
        [direction * abs(sweep.signed_step_um), 0, 0],
    )
    # Native camera row displacement retains optical orientation in either scan direction.
    np.testing.assert_allclose(
        np.subtract(sweep.image_point(0, 1, 0), sweep.image_point(0, 0, 0)),
        [math.cos(theta), 0, math.sin(theta)],
    )


def test_physical_optical_camera_mismatch_fails_before_backend_or_readiness_access(
    tmp_path,
):
    settings = optical_settings(tmp_path)
    settings.update(backend="physical", scope_only=True, exposure_time_ms=10)
    settings["request"].update(
        frame_rate_hz=10, spacing_um=1.4, spacing_mode="mechanical"
    )
    settings["optical_geometry"]["views"][0]["camera_identity"] = "wrong-camera"
    factory = MagicMock(
        side_effect=AssertionError("Hardware backend must not be constructed")
    )
    readiness = MagicMock(side_effect=AssertionError("Camera must not be queried"))
    service = SlabAcquisitionService(
        physical_backend_factory=factory,
        instrument_configuration=instrument_configuration,
        camera_readiness=readiness,
    )
    with pytest.raises(
        ValueError, match="Optical camera identity.*configured slab camera"
    ):
        service.preview(settings)
    factory.assert_not_called()
    readiness.assert_not_called()
    assert not service.busy
    assert not (tmp_path / "slab").exists()


def test_optical_shape_mismatch_fails_before_backend_access(tmp_path):
    settings = optical_settings(tmp_path)
    settings.update(backend="physical", scope_only=True, exposure_time_ms=10)
    settings["request"].update(frame_rate_hz=10, spacing_um=1.4)
    settings["optical_geometry"]["views"][0]["shape"] = [8, 12]
    factory = MagicMock()
    service = SlabAcquisitionService(
        physical_backend_factory=factory,
        instrument_configuration=instrument_configuration,
    )
    with pytest.raises(ValueError, match="Camera shape changed"):
        service.preview(settings)
    factory.assert_not_called()
    assert not (tmp_path / "slab").exists()
