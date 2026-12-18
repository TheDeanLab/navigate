"""Analytic specimen phantom for signed, sheared multi-strip viewer validation."""

from dataclasses import asdict
import json
from math import sqrt
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt
import pytest

from navigate.model.frame_pipeline import FrameReceipt
from navigate.model.slab_neuroglancer import export_neuroglancer
from navigate.model.slab_reader import open_saved_slab
from navigate.model.sweep_contract import SweepSpec
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import (
    SyntheticSweepBackend,
    SyntheticSweepConfig,
    SyntheticSweepSession,
)
from navigate.tools.slab_calibration import (
    AxisCalibration,
    AxisRoles,
    SlabCalibration,
    ViewCalibration,
)
from navigate.tools.slab_geometry import (
    Bounds3D,
    SlabPlan,
    SlabRequest,
    SweepPlan,
    plan_slab,
)
from navigate.tools.slab_optical_geometry import default_optical_geometry

EXPOSURE_NS = 1_000_000
ROOT_HALF = sqrt(0.5)
LANDMARKS = (
    (-4.0, -16.0, -7.0),
    (4.0, 16.0, -7.0),
    (4.0, -16.0, 7.0),
    (-4.0, 16.0, 7.0),
)


def make_landmark_plan(direction: int) -> SlabPlan:
    """Build two rows and heights with an independently checkable 45° shear."""
    calibration = SlabCalibration(
        "neuroglancer-world-phantom-45deg",
        (
            AxisCalibration("x", (1, 0, 0), (-1000, 1000)),
            AxisCalibration("y", (0, 1, 0), (-1000, 1000)),
            AxisCalibration("z", (0, 0, 1), (-1000, 1000)),
        ),
        AxisRoles("x", "y", "z"),
        (ViewCalibration("right", (0, 1, 0), (ROOT_HALF, 0, -ROOT_HALF), (32, 48)),),
        encoder_step_um=0.1,
    )
    return plan_slab(
        calibration,
        SlabRequest(
            Bounds3D((-10, -40, -18), (10, 40, 18)),
            2,
            10,
            spacing_mode="mechanical",
            channels=("landmarks",),
            slow_overlap=0.1,
            height_overlap=0.1,
            direction=direction,
        ),
    )


def world_coordinates(
    sweep: SweepPlan, indices: npt.ArrayLike
) -> npt.NDArray[np.float64]:
    """Compute XYZ independently of the production reconstruction transform."""
    k, r, c = np.moveaxis(np.asarray(indices, dtype=float), -1, 0)
    signed_speed = sweep.fast_direction[0] * sweep.speed_um_s
    x = (
        sweep.fast_start_um
        + k * sweep.signed_step_um
        + (r - 15.5) * ROOT_HALF
        + signed_speed * EXPOSURE_NS * 0.5e-9
    )
    y = sweep.slow_um + c - 23.5
    z = sweep.height_um - (r - 15.5) * ROOT_HALF
    return np.stack((x, y, z), axis=-1)


def world_phantom(xyz: npt.ArrayLike) -> npt.NDArray[np.uint16]:
    """Return a world-aligned ramp, beads and orthogonal coordinate-plane bars."""
    xyz = np.asarray(xyz, dtype=float)
    x, y, z = np.moveaxis(xyz, -1, 0)
    value = 1500 + 4 * x + 3 * y + 2 * z
    # X=0 plane intersects every strip, revealing incorrect reverse/shear signs.
    value += 6000 * np.exp(-0.5 * (x / 0.9) ** 2)
    # Two thin beams cross strip boundaries in world Y and Z.
    value += 4500 * np.exp(-0.5 * ((x - 6) / 1.2) ** 2 - 0.5 * (z / 1.0) ** 2)
    value += 3500 * np.exp(-0.5 * ((x + 6) / 1.2) ** 2 - 0.5 * (y / 1.0) ** 2)
    for number, center in enumerate(LANDMARKS):
        distance = np.sum(((xyz - center) / 1.7) ** 2, axis=-1)
        value += (18000 + 5000 * number) * np.exp(-0.5 * distance)
    return np.rint(value).astype(np.uint16)


class LandmarkBackend(SyntheticSweepBackend):
    """Keep all simulator accounting but sample a static world-space specimen."""

    def create_session(
        self, spec: SweepSpec, ring_capacity: int
    ) -> SyntheticSweepSession:
        session = super().create_session(spec, ring_capacity)
        original_copy = session.copy_frame
        rows, columns = np.indices(spec.sweep.view.shape, dtype=float)

        def copy_frame(receipt: FrameReceipt, target: npt.NDArray[Any]) -> None:
            original_copy(receipt, target)
            indices = np.stack(
                (np.full_like(rows, receipt.camera_sequence), rows, columns), axis=-1
            )
            target[:] = world_phantom(world_coordinates(spec.sweep, indices))

        session.copy_frame = copy_frame
        return session


def create_landmark_run(root: Path, direction: int) -> tuple[Path, SlabPlan]:
    """Save an isolated test-only acquisition and its portable viewer package."""
    plan = make_landmark_plan(direction)
    config = SyntheticSweepConfig(exposure_ns=EXPOSURE_NS, row_interval_ns=0)
    geometry = default_optical_geometry(plan.calibration)
    result = SweepCoordinator(LandmarkBackend(config)).run_slab(
        plan,
        root,
        f"neuroglancer-landmarks-{direction:+d}",
        requested_context={
            "optical_geometry": geometry,
            "phantom": "analytic static XYZ ramp, four beads, X=0 plane and crossing bars",
        },
        confirmed_context={"simulation": True, "synthetic_config": asdict(config)},
    )
    assert result.complete
    assert len(result.attempts) == 4
    assert sum(a.reconciliation.written_frames for a in result.attempts) == 92
    package = export_neuroglancer(root)
    return package, plan


@pytest.mark.parametrize("direction", (1, -1))
def test_world_phantom_render_coordinates_and_strip_placement(
    tmp_path: Path, direction: int
) -> None:
    package, plan = create_landmark_run(tmp_path / "raw", direction)
    document = json.loads((package / "sources.json").read_text())
    assert plan.slow_positions_um == (-16, 16)
    assert len(plan.height_positions_um) == 2
    with open_saved_slab(tmp_path / "raw") as source:
        for saved, description in zip(source.sweeps, document["sources"]):
            pixels, valid = saved.read_region(
                tuple(slice(0, n) for n in saved.shape_zyx)
            )
            assert valid.all() and saved.shape_zyx == (23, 32, 48)
            indices = np.moveaxis(np.indices(saved.shape_zyx, dtype=float), 0, -1)
            independent_xyz = world_coordinates(saved.sweep, indices)
            np.testing.assert_array_equal(pixels, world_phantom(independent_xyz))
            matrix = np.asarray(description["matrix"])
            rendered_xyz = (indices + 0.5) @ matrix[:, :3].T + matrix[:, 3]
            np.testing.assert_allclose(rendered_xyz, independent_xyz, atol=2e-13)
            np.testing.assert_allclose(matrix[:, 0], (2 * direction, 0, 0))
            np.testing.assert_allclose(matrix[:, 1], (ROOT_HALF, 0, -ROOT_HALF))
            np.testing.assert_allclose(matrix[:, 2], (0, 1, 0))
    # Translation between spatial neighbors must be independent of scan sign.
    translations = [np.asarray(item["matrix"])[:, 3] for item in document["sources"]]
    np.testing.assert_allclose(translations[1] - translations[0], (0, 32, 0))
    np.testing.assert_allclose(
        translations[2] - translations[0],
        (0, 0, plan.height_positions_um[1] - plan.height_positions_um[0]),
    )


def test_forward_reverse_bead_peaks_share_specimen_positions(tmp_path: Path) -> None:
    """Locate bright beads in saved pixels, using the exported renderer transform."""
    peak_positions = []
    for direction in (1, -1):
        root = tmp_path / str(direction)
        package, _plan = create_landmark_run(root, direction)
        descriptions = json.loads((package / "sources.json").read_text())["sources"]
        peaks = []
        with open_saved_slab(root) as source:
            for saved, descriptor, landmark in zip(
                source.sweeps, descriptions, LANDMARKS
            ):
                pixels, _ = saved.read_region(
                    tuple(slice(0, n) for n in saved.shape_zyx)
                )
                indices = np.moveaxis(np.indices(pixels.shape, dtype=float), 0, -1)
                matrix = np.asarray(descriptor["matrix"])
                xyz = (indices + 0.5) @ matrix[:, :3].T + matrix[:, 3]
                distance = np.linalg.norm(xyz - landmark, axis=-1)
                selected = np.unravel_index(
                    np.argmax(np.where(distance < 3, pixels, 0)), pixels.shape
                )
                # A 2 µm scan pitch and 1 µm camera pixels bound peak localization.
                # Check intensity too: a shifted strip cannot pass on background.
                assert pixels[selected] > 15000
                assert distance[selected] < 1.5
                peaks.append(xyz[selected])
        peak_positions.append(peaks)
    difference = np.linalg.norm(
        np.asarray(peak_positions[0]) - peak_positions[1], axis=1
    )
    assert np.all(difference < 1.5), difference
