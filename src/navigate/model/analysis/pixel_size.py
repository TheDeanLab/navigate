# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Translation-based pixel size measurement, independent of devices and Tk."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy.ndimage import gaussian_filter, shift as shift_image
from scipy.stats import theilslopes
from skimage.registration import phase_cross_correlation


def scan_positions(start: float, step: float, distance: float) -> list[float]:
    """Plan a signed scan including its exact endpoint.

    Parameters
    ----------
    start : float
        Absolute coordinate in micrometers.
    step : float
        Positive step length in micrometers.
    distance : float
        Signed distance from the start in micrometers.

    Returns
    -------
    list[float]
        Between five and 101 positions, in travel order.
    """
    if not all(math.isfinite(v) for v in (start, step, distance)):
        raise ValueError("Scan coordinates must be finite.")
    if step <= 0 or distance == 0:
        raise ValueError("Step must be positive and distance must be nonzero.")
    intervals = abs(distance) / step
    if not 4 <= intervals <= 100:
        raise ValueError("Choose a distance spanning 4 to 100 steps.")
    count = int(math.ceil(intervals - 1e-10))
    direction = math.copysign(1, distance)
    positions = [start + direction * i * step for i in range(count)]
    return positions + [start + distance]


def measure_translation(reference: np.ndarray, moving: np.ndarray) -> dict[str, Any]:
    """Measure subpixel row/column translation and check the overlapping image.

    Parameters
    ----------
    reference, moving : numpy.ndarray
        Unscaled two-dimensional camera images of the same shape.

    Returns
    -------
    dict
        Alignment shift in acquired pixels, overlap fraction and normalized
        correlation. Raises ``ValueError`` for unusable or ambiguous images.

    Notes
    -----
    The common-reference scan stays below half a field to avoid FFT wraparound.
    Background removal reduces illumination gradients. Unnormalized correlation
    avoids amplifying weak, noisy spatial frequencies. Subpixel refinement uses
    tapered matching crops so features entering or leaving the frame do not bias
    the scale. Quality is measured again in real space using the valid overlap.
    """
    if reference.shape != moving.shape or reference.ndim != 2:
        raise ValueError("Calibration requires matching two-dimensional frames.")
    if min(reference.shape) < 64:
        raise ValueError("Use a camera ROI at least 64 pixels wide and high.")
    images = []
    for image in (reference, moving):
        value = np.asarray(image, dtype=np.float32)
        if not np.isfinite(value).all():
            raise ValueError("The image contains nonfinite values.")
        spread = float(np.percentile(value, 99) - np.percentile(value, 1))
        if spread <= max(1e-6, abs(float(value.mean())) * 1e-6):
            raise ValueError(
                "Insufficient image texture; choose a structured specimen."
            )
        value = gaussian_filter(value, 0.7) - gaussian_filter(value, 5)
        images.append(value)
    shift, _, _ = phase_cross_correlation(
        *images, upsample_factor=20, normalization=None
    )
    if not np.isfinite(shift).all() or any(
        abs(delta) >= 0.4 * size for delta, size in zip(shift, reference.shape)
    ):
        raise ValueError("Insufficient overlap; reduce the total scan distance.")
    # First remove the integer displacement without interpolating either image.
    # Tapering the shared field then suppresses FFT boundary artifacts while the
    # remaining displacement is small compared with the window dimensions.
    integer = np.rint(shift).astype(int)
    crops = []
    for image, offset in zip(images, (integer, -integer)):
        crop = image[
            tuple(
                slice(max(0, delta) + 6, min(size, size + delta) - 6)
                for delta, size in zip(offset, image.shape)
            )
        ]
        crops.append(crop)
    window = np.outer(
        np.hanning(crops[0].shape[0]), np.hanning(crops[0].shape[1])
    ).astype(np.float32)
    correction, _, _ = phase_cross_correlation(
        crops[0] * window, crops[1] * window, upsample_factor=20, normalization=None
    )
    if not np.isfinite(correction).all() or np.max(abs(correction)) > 2:
        raise ValueError("Inconsistent subpixel correlation; check image texture.")
    shift = integer + correction
    aligned = shift_image(images[1], shift, order=1, mode="constant", prefilter=False)
    slices = tuple(
        slice(max(0, math.ceil(delta)) + 6, min(size, math.floor(size + delta)) - 6)
        for delta, size in zip(shift, reference.shape)
    )
    a, b = images[0][slices].ravel(), aligned[slices].ravel()
    overlap = float(a.size / reference.size)
    if overlap < 0.5:
        raise ValueError("Less than 50% usable overlap; reduce the scan distance.")
    a, b = a - a.mean(), b - b.mean()
    denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
    correlation = float(np.dot(a, b) / denominator) if denominator > 0 else 0.0
    if correlation < 0.65:
        raise ValueError(
            f"Weak image correlation ({correlation:.2f}); check focus, texture and motion."
        )
    # A second peak nearly as good as the best indicates a repeating specimen.
    spectrum = np.fft.rfftn(images[0]) * np.conj(np.fft.rfftn(images[1]))
    correlation_map = np.fft.irfftn(spectrum, s=reference.shape, axes=(0, 1)).real
    peak = np.unravel_index(np.argmax(correlation_map), reference.shape)
    maximum = float(correlation_map[peak])
    for row in range(-5, 6):
        for col in range(-5, 6):
            correlation_map[
                (peak[0] + row) % reference.shape[0],
                (peak[1] + col) % reference.shape[1],
            ] = -np.inf
    if maximum <= 0 or float(correlation_map.max()) / maximum > 0.9:
        raise ValueError(
            "Ambiguous correlation peaks; choose a less repetitive region."
        )
    return {"shift": shift.tolist(), "correlation": correlation, "overlap": overlap}


def fit_pixel_size(samples: list[dict], binning: tuple[int, int]) -> dict[str, Any]:
    """Fit two-dimensional displacement against stage readback, per direction.

    Parameters
    ----------
    samples : list[dict]
        Measurements containing ``position``, ``pass``, ``shift`` and ``valid``.
        Shift components are row, column alignment shifts in acquired pixels.
    binning : tuple[int, int]
        Camera X and Y binning. Fits use unbinned sensor pixels.

    Returns
    -------
    dict
        Pixel size in micrometers, individual fits, residuals, excluded samples,
        and quality failures. ``acceptable`` gates saving in the popup.

    Notes
    -----
    A free intercept exposes reversal offsets. Fitting vector components before
    taking their norm accommodates camera rotation without assuming that the
    stage axis matches a camera row or column. Fit scatter is repeatability,
    not an absolute accuracy claim about the stage or optical geometry.
    """
    if len(binning) != 2 or any(v < 1 for v in binning):
        raise ValueError("Invalid camera binning.")
    points = [dict(sample) for sample in samples]
    fits, problems, warnings = [], [], []
    for pass_name in dict.fromkeys(p["pass"] for p in points):
        candidates = [p for p in points if p["pass"] == pass_name and p["valid"]]
        if len(candidates) < 5:
            problems.append(f"{pass_name}: fewer than five reliable positions.")
            continue
        x = np.array([p["position"] for p in candidates], dtype=float)
        y = np.array([p["shift"] for p in candidates], dtype=float)
        y *= np.array([binning[1], binning[0]])
        x0 = float(x[0])
        x = x - x0
        if (
            not np.isfinite(x).all()
            or not np.isfinite(y).all()
            or len(np.unique(x)) < 5
        ):
            problems.append(f"{pass_name}: invalid or stationary stage readback.")
            continue
        slope = np.array([theilslopes(y[:, j], x).slope for j in range(2)])
        intercept = np.median(y - x[:, None] * slope, axis=0)
        errors = np.linalg.norm(y - intercept - x[:, None] * slope, axis=1)
        median = float(np.median(errors))
        mad = float(np.median(abs(errors - median)))
        keep = errors <= max(0.5, median + 3 * 1.4826 * mad)
        for point, accepted in zip(candidates, keep):
            if not accepted:
                point.update(valid=False, reason="Excluded by robust fit")
        if keep.sum() < 5:
            problems.append(f"{pass_name}: fewer than five inliers after fitting.")
            continue
        design = np.column_stack((x[keep], np.ones(keep.sum())))
        slope, intercept = np.linalg.lstsq(design, y[keep], rcond=None)[0]
        rate = float(np.linalg.norm(slope))
        span = float(np.ptp(x[keep]) * rate)
        if rate <= 0 or span < 20:
            problems.append(
                f"{pass_name}: measure at least 20 unbinned pixels of travel."
            )
            continue
        residuals = y - (x[:, None] * slope + intercept)
        rms = float(np.sqrt(np.mean(np.sum(residuals[keep] ** 2, axis=1))))
        tss = float(np.sum((y[keep] - y[keep].mean(axis=0)) ** 2))
        r2 = 1 - float(np.sum(residuals[keep] ** 2)) / max(tss, 1e-12)
        for point, value, residual in zip(candidates, y, residuals):
            point["pixels"] = float(value @ (slope / rate))
            point["residual"] = float(residual @ (slope / rate))
        total = sum(p["pass"] == pass_name for p in points)
        measured_positions = [p["position"] for p in points if p["pass"] == pass_name]
        full_span = float(np.ptp(measured_positions))
        coverage = float(np.ptp(x[keep]) / full_span) if full_span > 0 else 0.0
        if coverage < 0.5:
            problems.append(
                f"{pass_name}: reliable positions span less than 50% of the scan range."
            )
        if total > keep.sum():
            warnings.append(
                f"{pass_name}: {total - int(keep.sum())} of {total} positions excluded; retained span {coverage:.0%}."
            )
        fits.append(
            {
                "pass": pass_name,
                "pixel_size_um": 1 / rate,
                "slope": slope.tolist(),
                "intercept": (intercept - x0 * slope).tolist(),
                "r_squared": r2,
                "rms_pixels": rms,
                "span_pixels": span,
                "inliers": int(keep.sum()),
                "total_positions": total,
                "coverage": coverage,
            }
        )
        if r2 < 0.995 or rms > max(0.5, span * 0.01):
            problems.append(
                f"{pass_name}: excessive fit residuals; check drift or focus."
            )
    if len(fits) == 2:
        first, second = fits
        difference = abs(first["pixel_size_um"] / second["pixel_size_um"] - 1)
        if difference > 0.02:
            problems.append("Forward and reverse pixel sizes differ by more than 2%.")
        first_slope, second_slope = np.array(first["slope"]), np.array(second["slope"])
        cosine = float(
            np.dot(first_slope, second_slope)
            / (np.linalg.norm(first_slope) * np.linalg.norm(second_slope))
        )
        if cosine < math.cos(math.radians(2)):
            problems.append(
                "Forward and reverse image motion directions differ by more than 2 degrees."
            )
        origin = samples[0]["position"]
        offset = np.linalg.norm(
            np.array(first["intercept"])
            + origin * np.array(first["slope"])
            - np.array(second["intercept"])
            - origin * np.array(second["slope"])
        )
        if offset > max(1.0, first["span_pixels"] * 0.01):
            message = f"Reversal offset is {offset:.3g} unbinned pixels; exceeds 1% of travel (or one pixel)."
            if difference <= 0.02 and cosine >= math.cos(math.radians(2)):
                warnings.append(
                    message
                    + " Slopes agree; inspect backlash or drift before accepting."
                )
            else:
                problems.append(message)
    return {
        "acceptable": bool(fits) and not problems,
        "pixel_size_um": (
            float(np.mean([f["pixel_size_um"] for f in fits])) if fits else None
        ),
        "fits": fits,
        "samples": points,
        "problems": problems,
        "warnings": warnings,
    }
