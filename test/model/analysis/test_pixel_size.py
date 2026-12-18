"""Known translations and failure cases for optical calibration."""

import copy

import numpy as np
import pytest
from scipy.ndimage import gaussian_filter, shift

from navigate.model.analysis.pixel_size import (
    fit_pixel_size,
    measure_translation,
    scan_positions,
)


@pytest.fixture
def textured_image():
    rng = np.random.default_rng(18)
    return 500 + 200 * gaussian_filter(rng.normal(size=(256, 256)), 1.6)


@pytest.mark.parametrize("delta", [(3.25, -9.4), (-30.7, 52.1), (0, 0)])
def test_subpixel_translation_with_illumination_change(textured_image, delta):
    moving = shift(textured_image, delta, mode="constant", cval=500) * 0.7 + 80
    result = measure_translation(textured_image, moving)
    np.testing.assert_allclose(result["shift"], -np.array(delta), atol=0.1)
    assert result["correlation"] > 0.95


@pytest.mark.parametrize("sigma", [3, 8, 10])
def test_dense_structures_entering_and_leaving_field_do_not_bias_scale(sigma):
    noise = np.random.default_rng(29).normal(size=(512, 512))
    field = 3000 + 10000 * gaussian_filter(noise, sigma)
    reference = field[128:384, 128:384]
    samples = []
    direction = np.array([0.35, 1.0])
    for index in range(11):
        delta = direction * index * 5.13
        moving = shift(field, delta, mode="reflect")[128:384, 128:384]
        measurement = measure_translation(reference, moving * 0.7 + 80)
        np.testing.assert_allclose(measurement["shift"], -delta, atol=0.1)
        samples.append(
            {
                "pass": "Forward",
                "position": float(np.linalg.norm(delta) * 0.4),
                "valid": True,
                **measurement,
            }
        )
    result = fit_pixel_size(samples, (1, 1))
    assert result["acceptable"], result["problems"]
    assert result["pixel_size_um"] == pytest.approx(0.4, rel=0.002)


def test_blank_unrelated_nonfinite_and_repeated_images_are_rejected(textured_image):
    for bad in (np.ones((256, 256)), np.full((256, 256), np.nan)):
        with pytest.raises(ValueError):
            measure_translation(bad, bad)
    with pytest.raises(ValueError, match="correlation|overlap"):
        measure_translation(
            textured_image, np.random.default_rng(2).normal(size=(256, 256))
        )
    row, col = np.indices((256, 256))
    periodic = np.sin(row * 2 * np.pi / 16) + np.cos(col * 2 * np.pi / 16)
    with pytest.raises(ValueError, match="Ambiguous"):
        measure_translation(periodic, np.roll(periodic, 3, axis=0))


def test_insufficient_overlap_rejected(textured_image):
    with pytest.raises(ValueError, match="overlap"):
        measure_translation(textured_image, shift(textured_image, (107, 0)))


def measurements(binning=(1, 1), reverse=True):
    result = []
    for name, indices in [("Forward", range(11)), ("Reverse", range(10, -1, -1))]:
        if name == "Reverse" and not reverse:
            continue
        for i in indices:
            result.append(
                {
                    "pass": name,
                    "position": 1500 + i * 2,
                    "valid": True,
                    "shift": [i * 3 / binning[1], i * 4 / binning[0]],
                }
            )
    return result


@pytest.mark.parametrize("binning", [(1, 1), (2, 2), (2, 4)])
def test_rotated_camera_and_binning_preserve_unbinned_pixel_size(binning):
    result = fit_pixel_size(measurements(binning), binning)
    assert result["acceptable"], result["problems"]
    assert result["pixel_size_um"] == pytest.approx(0.4)
    assert all(f["r_squared"] == pytest.approx(1) for f in result["fits"])


def test_robust_fit_excludes_an_outlier_without_mutating_measurements():
    points = measurements(reverse=False)
    points[4]["shift"] = [22, 23]
    original = copy.deepcopy(points)
    result = fit_pixel_size(points, (1, 1))
    assert result["acceptable"], result["problems"]
    assert not result["samples"][4]["valid"]
    assert result["pixel_size_um"] == pytest.approx(0.4)
    assert points == original


@pytest.mark.parametrize("error", ["scale", "missing", "stationary", "direction"])
def test_bad_measurements_cannot_be_accepted(error):
    points = measurements()
    for p in points:
        if p["pass"] != "Reverse":
            continue
        if error == "scale":
            p["shift"] = [v * 1.1 for v in p["shift"]]
        elif error == "offset":
            p["shift"][0] += 4
        elif error == "missing":
            p["valid"] = p["position"] > 1512
        elif error == "direction":
            p["shift"] = [p["shift"][1], -p["shift"][0]]
        else:
            p["position"] = 1500
    result = fit_pixel_size(points, (1, 1))
    assert not result["acceptable"]
    assert result["problems"]


def test_signed_scan_and_exact_endpoint():
    assert scan_positions(10, 2, -9) == [10, 8, 6, 4, 2, 1]
    assert scan_positions(0, 0.1, 1)[-1] == 1


@pytest.mark.parametrize(
    "args", [(0, 0, 2), (0, -1, 5), (0, 1, 3), (0, 1, 101), (float("nan"), 1, 5)]
)
def test_invalid_scan(args):
    with pytest.raises(ValueError):
        scan_positions(*args)


@pytest.mark.parametrize("distance_sign", [1, -1])
def test_many_exclusions_accepted_when_retained_span_is_sufficient(distance_sign):
    points = measurements()
    for point in points:
        index = int((point["position"] - 1500) / 2)
        point["position"] *= distance_sign
        if index % 2:
            point.update(valid=False, reason="Weak image correlation")
    result = fit_pixel_size(points, (1, 1))
    assert result["acceptable"], result["problems"]
    assert result["pixel_size_um"] == pytest.approx(0.4)
    assert all(f["coverage"] == pytest.approx(1) for f in result["fits"])
    assert len(result["warnings"]) == 2


def test_small_retained_region_rejected_despite_perfect_fit():
    points = measurements(reverse=False)
    for point in points:
        point["shift"] = [v * 2 for v in point["shift"]]
        if point["position"] > 1508:
            point.update(valid=False, reason="Weak image correlation")
    result = fit_pixel_size(points, (1, 1))
    assert not result["acceptable"]
    assert any("50%" in p for p in result["problems"])
    assert result["fits"][0]["r_squared"] == pytest.approx(1)


def test_reversal_offset_is_warning_only_with_agreeing_slopes():
    points = measurements()
    for point in points:
        if point["pass"] == "Reverse":
            point["shift"][0] += 4
    result = fit_pixel_size(points, (1, 1))
    assert result["acceptable"], result["problems"]
    assert result["pixel_size_um"] == pytest.approx(0.4)
    assert any("Reversal offset" in w for w in result["warnings"])
    for point in points:
        if point["pass"] == "Reverse":
            point["shift"] = [v * 1.1 for v in point["shift"]]
    result = fit_pixel_size(points, (1, 1))
    assert not result["acceptable"]
    assert any("Reversal offset" in p for p in result["problems"])


def test_plot_keeps_failed_registrations_visible_without_inventing_shifts(tmp_path):
    from matplotlib.figure import Figure
    from navigate.view.popups.pixel_size_calibration_popup import (
        draw_calibration_figure,
    )

    points = measurements(reverse=False)
    points[-1] = dict(
        position=1520,
        valid=False,
        **{"pass": "Forward"},
        reason="Weak image correlation",
    )
    result = fit_pixel_size(points, (1, 1))
    figure = Figure(figsize=(10, 6), layout="constrained")
    grid = figure.add_gridspec(2, 2, height_ratios=(4, 1))
    axes = [
        figure.add_subplot(grid[0, 0]),
        figure.add_subplot(grid[0, 1]),
        figure.add_subplot(grid[1, :]),
    ]
    draw_calibration_figure(figure, axes, result)
    assert axes[0].get_xlim()[1] > 20
    np.testing.assert_allclose(axes[2].collections[1].get_offsets(), [[20, 0]])
    assert len(axes[0].collections[0].get_offsets()) == 10
    for suffix in ("svg", "pdf"):
        output = tmp_path / f"calibration.{suffix}"
        figure.savefig(output)
        assert output.stat().st_size > 1000


def test_plot_shows_all_rejections_when_no_fit_is_possible():
    from matplotlib.figure import Figure
    from navigate.view.popups.pixel_size_calibration_popup import (
        draw_calibration_figure,
    )

    points = [
        dict(
            position=i * 5,
            valid=False,
            **{"pass": "Forward"},
            reason="Weak correlation",
        )
        for i in range(6)
    ]
    result = fit_pixel_size(points, (1, 1))
    figure = Figure()
    axes = list(figure.subplots(3, 1))
    draw_calibration_figure(figure, axes, result)
    assert not result["acceptable"]
    assert len(axes[2].collections[1].get_offsets()) == 6
    draw_calibration_figure(figure, axes, None)
    assert not axes[2].collections
