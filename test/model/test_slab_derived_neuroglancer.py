"""Explicit optical reinterpretation preserves acquired trajectories and pixels."""

from copy import deepcopy
from dataclasses import asdict
import json
from math import sqrt
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
from typing import Any
from urllib.parse import unquote
from urllib.request import urlopen

import numpy as np
import pytest

from navigate.model.slab_manifest import load_slab_manifest
from navigate.model.slab_neuroglancer import (
    export_neuroglancer,
    export_optical_reconstruction,
    main,
    start_viewer,
)
from navigate.model.slab_reader import open_saved_slab
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import SyntheticSweepBackend, SyntheticSweepConfig
from navigate.tools.slab_geometry import SlabPlan
from navigate.tools.slab_optical_geometry import default_optical_geometry
from navigate.tools.slab_reconstruction import SweepTiming
from test.model.test_slab_export import acquire, profile_for
from test.model.test_slab_reader import snapshot
from test.model.test_synthetic_slab_acquisition import make_slab

EXPOSURE_NS = 4_000_000


def nominal_geometry(plan: SlabPlan) -> dict[str, Any]:
    """Use an explicitly assumed camera basis while retaining imported centers."""
    geometry = default_optical_geometry(plan.calibration)
    geometry["geometry_id"] = "derived-nominal45-test"
    for view in geometry["views"]:
        view.update(
            mode="angle_xz",
            angle_xz_deg=-45.0,
            camera_roll_deg=0.0,
            row_sign=1,
            column_sign=1,
            illumination_arm="left",
            detection_arm="right",
        )
        view["qualification"].update(
            status="nominal",
            method="Assumed 45-degree camera row basis",
            date="2026-12-11",
            evidence="Synthetic test; not a measured optical qualification",
        )
    return geometry


@pytest.mark.parametrize("direction", (1, -1))
def test_derived_geometry_preserves_stage_placement_and_raw_pixels(
    tmp_path: Path, direction: int
) -> None:
    """Camera shear changes around each recorded center, never the stage origin."""
    root, plan = acquire(tmp_path, plan=make_slab(multi=True, direction=direction))
    frozen_package = export_neuroglancer(root)
    frozen_schema = json.loads((frozen_package / "sources.json").read_text())["schema"]
    before = snapshot(root)
    profile = profile_for(root, timing=SweepTiming(EXPOSURE_NS))
    geometry = nominal_geometry(plan)
    original_geometry = deepcopy(geometry)
    output = export_optical_reconstruction(root, "nominal45", geometry, profile)
    assert output == root / "reconstructions" / "nominal45"
    document = json.loads((output / "sources.json").read_text())
    assert document["schema"] != frozen_schema
    assert document["schema"] == "navigate.neuroglancer.optical-reconstruction"
    assert document["schema_version"] == 1
    assert (
        document["source_manifest_identity"] == load_slab_manifest(root).identity_hash
    )
    assert document["source_complete"]
    assert document["skipped_sweep_indices"] == []
    assert any("nominal" in warning.lower() for warning in document["warnings"])
    assert geometry == original_geometry
    assert load_slab_manifest(root).plan == plan
    assert json.loads((output / "calibration.json").read_text()) == (
        plan.calibration.to_dict()
    )
    assert (
        json.loads((output / "source-plan.json").read_text())
        == json.loads((root / "slab_manifest.json").read_text())["payload"]["plan"]
    )
    assert json.loads((output / "optical-geometry.json").read_text()) is None
    assert json.loads((output / "derivation.json").read_text())["optical_geometry"] == (
        geometry
    )
    after = snapshot(root)
    assert all(after[name] == digest for name, digest in before.items())
    assert not (root / ".slab-owner").exists()

    row_vector = np.array((sqrt(0.5), 0, -sqrt(0.5)))
    column_vector = np.array((0, 1, 0))
    centers = []
    for sweep, descriptor in zip(plan.sweeps, document["sources"]):
        matrix = np.asarray(descriptor["matrix"])
        np.testing.assert_allclose(matrix[:, 0], (direction, 0, 0))
        np.testing.assert_allclose(matrix[:, 1], row_vector)
        np.testing.assert_allclose(matrix[:, 2], column_vector)
        shape = descriptor["shape"]
        start = np.asarray(descriptor["crop_start"])
        coordinates = np.moveaxis(np.indices(shape, dtype=float), 0, -1)
        native = coordinates + start
        rows, columns = sweep.view.shape
        expected = (
            np.asarray(sweep.origin_um)
            + (native[..., 0, None] * abs(sweep.signed_step_um))
            * np.asarray(sweep.fast_direction)
            + (native[..., 1, None] - (rows - 1) / 2) * row_vector
            + (native[..., 2, None] - (columns - 1) / 2) * column_vector
            + np.asarray(sweep.fast_direction) * sweep.speed_um_s * EXPOSURE_NS * 0.5e-9
        )
        actual = (coordinates + 0.5) @ matrix[:, :3].T + matrix[:, 3]
        np.testing.assert_allclose(actual, expected, atol=1e-12)
        center_input = np.array((0, (rows - 1) / 2, (columns - 1) / 2)) - start
        center = matrix[:, :3] @ (center_input + 0.5) + matrix[:, 3]
        centers.append(center)
        np.testing.assert_allclose(
            center,
            np.asarray(sweep.origin_um)
            + np.asarray(sweep.fast_direction)
            * sweep.speed_um_s
            * EXPOSURE_NS
            * 0.5e-9,
        )
    np.testing.assert_allclose(
        np.diff(centers, axis=0),
        np.diff([sweep.origin_um for sweep in plan.sweeps], axis=0),
        atol=1e-12,
    )

    # A relocated acquisition retains the same derived placement and pixel bytes.
    relocated = tmp_path / "relocated"
    shutil.move(root, relocated)
    with open_saved_slab(relocated) as source:
        pixels, valid = source.sweeps[0].read_region(
            tuple(slice(0, size) for size in source.sweeps[0].shape_zyx)
        )
        assert valid.all()
    service = start_viewer(relocated / "reconstructions" / "nominal45", False)
    try:
        with urlopen(service.data_url + "/state.json", timeout=5) as response:
            state = json.load(response)
        assert "derived optics: derived-nominal45-test" in state["title"]
        assert "approximate/incomplete preview" in state["title"]
        address = state["layers"][0]["source"]["url"].removeprefix("zarr://")
        with urlopen(address + "/.zarray", timeout=5) as response:
            metadata = json.load(response)
        with urlopen(address + "/0.0.0", timeout=5) as response:
            delivered = np.frombuffer(response.read(), dtype=metadata["dtype"]).reshape(
                metadata["chunks"]
            )
        np.testing.assert_array_equal(delivered, pixels)
        np.testing.assert_allclose(
            state["layers"][0]["source"]["transform"]["matrix"],
            document["sources"][0]["matrix"],
        )
    finally:
        service.close()
    assert not (relocated / ".slab-owner").exists()


@pytest.mark.parametrize(
    "change",
    (
        "matrix",
        "warnings",
        "source_root",
        "optics",
        "source_plan",
        "fingerprint",
        "schema_version",
        "incomplete_policy",
    ),
)
def test_derived_package_rejects_stale_or_redirected_geometry(
    tmp_path: Path, change: str
) -> None:
    """A viewer must recompute derived geometry instead of trusting modified files."""
    root, plan = acquire(tmp_path)
    package = export_optical_reconstruction(root, "nominal45", nominal_geometry(plan))
    sources = package / "sources.json"
    document = json.loads(sources.read_text())
    if change == "matrix":
        document["sources"][0]["matrix"][0][3] += 20
    elif change == "warnings":
        document["warnings"] = []
    elif change == "source_root":
        document["source_root"] = "/tmp"
    elif change == "fingerprint":
        document["derivation_fingerprint"] = "0" * 64
    elif change == "schema_version":
        document["schema_version"] = True
    elif change == "incomplete_policy":
        document["incomplete_policy"] = "silently_fill"
    elif change == "source_plan":
        path = package / "source-plan.json"
        source_plan = json.loads(path.read_text())
        source_plan["calibration"]["axes"][0]["reference_um"] += 20
        path.write_text(json.dumps(source_plan))
    elif change == "optics":
        path = package / "derivation.json"
        derivation = json.loads(path.read_text())
        derivation["optical_geometry"]["views"][0]["angle_xz_deg"] = -30
        path.write_text(json.dumps(derivation))
    sources.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        start_viewer(package, open_browser=False)
    assert not (root / ".slab-owner").exists()
    with open_saved_slab(root):
        pass


@pytest.mark.parametrize("name", ("", ".", "..", "../escape", "/absolute", "a/b"))
def test_derived_reconstruction_name_cannot_escape_its_directory(
    tmp_path: Path, name: str
) -> None:
    root, plan = acquire(tmp_path)
    with pytest.raises(ValueError):
        export_optical_reconstruction(root, name, nominal_geometry(plan))
    assert not (root / ".slab-owner").exists()


def test_derived_reconstruction_requires_explicit_incomplete_policy(
    tmp_path: Path,
) -> None:
    root, plan = acquire(tmp_path, plan=make_slab(multi=True), stop_after_sweep=True)
    geometry = nominal_geometry(plan)
    with pytest.raises(ValueError):
        export_optical_reconstruction(root, "nominal45", geometry)
    output = export_optical_reconstruction(
        root, "nominal45", geometry, incomplete_policy="skip"
    )
    document = json.loads((output / "sources.json").read_text())
    assert not document["source_complete"]
    assert document["skipped_sweep_indices"] == [1, 2, 3]
    assert len(document["sources"]) == 1
    assert any("incomplete" in warning.lower() for warning in document["warnings"])
    with pytest.raises(FileExistsError):
        export_optical_reconstruction(
            root, "nominal45", geometry, incomplete_policy="skip"
        )
    assert not (root / ".slab-owner").exists()


def test_frozen_export_still_rejects_changed_optics(tmp_path: Path) -> None:
    """The explicit derived workflow must not weaken ordinary frozen exports."""
    root, plan = acquire(tmp_path)
    with pytest.raises(ValueError, match="vectors differ"):
        export_neuroglancer(root, optical_geometry=nominal_geometry(plan))
    assert not (root / ".slab-owner").exists()


def test_derived_camera_basis_rejects_global_registration(tmp_path: Path) -> None:
    """A global transform would also move the recorded stage row/height origins."""
    root, plan = acquire(tmp_path)
    profile = profile_for(root, translation=(0, 10, 20))
    with pytest.raises(ValueError, match="registration"):
        export_optical_reconstruction(
            root, "nominal45", nominal_geometry(plan), profile
        )
    assert not (root / ".slab-owner").exists()


def test_derived_geometry_rejects_different_confirmed_camera(tmp_path: Path) -> None:
    """Nominal geometry from a different camera is not silently attached."""
    root = tmp_path / "raw"
    plan = make_slab()
    config = SyntheticSweepConfig(exposure_ns=EXPOSURE_NS, row_interval_ns=0)
    result = SweepCoordinator(SyntheticSweepBackend(config)).run_slab(
        plan,
        root,
        "camera-identity-test",
        confirmed_context={
            "camera_serial": "saved-camera-123",
            "simulation": True,
            "synthetic_config": asdict(config),
        },
    )
    assert result.complete
    geometry = nominal_geometry(plan)
    geometry["views"][0]["camera_identity"] = "another-camera-456"
    with pytest.raises(ValueError, match="camera identity"):
        export_optical_reconstruction(root, "nominal45", geometry)
    assert not (root / ".slab-owner").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX SIGTERM cleanup")
def test_cli_exports_serves_and_closes_separate_derived_reconstruction(
    tmp_path: Path,
) -> None:
    """The documented CLI creates a usable package and releases it on Stop."""
    root, plan = acquire(tmp_path)
    geometry_path = tmp_path / "nominal-optics.json"
    geometry_path.write_text(json.dumps(nominal_geometry(plan)))
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "navigate.model.slab_neuroglancer",
            str(root),
            "--export",
            "--derive-optics",
            str(geometry_path),
            "--reconstruction-name",
            "nominal45",
            "--no-browser",
            "--viewer-url",
            "http://localhost:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert select.select([process.stdout], [], [], 20)[0]
        url = process.stdout.readline().strip()
        assert url.startswith("http://localhost:1/#!")
        state = json.loads(unquote(url.split("#!", 1)[1]))
        source_url = state["layers"][0]["source"]["url"].removeprefix("zarr://")
        with urlopen(source_url + "/0.0.0", timeout=5) as response:
            assert response.status == 200 and response.read()
        assert (root / ".slab-owner").exists()
        assert (root / "reconstructions/nominal45/derivation.json").is_file()
        assert not (root / "visualization").exists()
        process.terminate()
        _, errors = process.communicate(timeout=10)
        assert process.returncode == 0, errors
        assert not (root / ".slab-owner").exists()
        with open_saved_slab(root):
            pass
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)


@pytest.mark.parametrize(
    "arguments",
    (
        ("--derive-optics", "geometry.json"),
        ("--export", "--derive-optics", "geometry.json"),
        ("--export", "--reconstruction-name", "nominal45"),
    ),
)
def test_cli_requires_explicit_derived_geometry_and_name(
    arguments: tuple[str, ...],
) -> None:
    with pytest.raises(SystemExit) as error:
        main(["source", *arguments])
    assert error.value.code == 2
