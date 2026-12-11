"""Read-only Neuroglancer packages, signed geometry and bounded HTTP pixel access."""

from dataclasses import replace
import json
from pathlib import Path
import shutil
from urllib.error import HTTPError
from urllib.request import urlopen

import numpy as np
import pytest

from navigate.model.slab_neuroglancer import export_neuroglancer, start_viewer
from navigate.model.slab_reader import open_saved_slab
from navigate.tools.slab_reconstruction import SweepTiming, SweepTransform
from navigate.tools.slab_optical_geometry import default_optical_geometry
from test.model.test_slab_export import acquire, profile_for
from test.model.test_slab_reader import snapshot
from test.model.test_synthetic_slab_acquisition import make_slab


@pytest.mark.parametrize("direction", [1, -1])
def test_package_preserves_raw_and_maps_all_rows_heights_to_pixel_centers(
    tmp_path, direction
):
    root, plan = acquire(tmp_path, plan=make_slab(multi=True, direction=direction))
    before = snapshot(root)
    profile = profile_for(root, flips=(True, False), translation=(2, 4, 6))
    output = export_neuroglancer(
        root, profile, optical_geometry=default_optical_geometry(plan.calibration)
    )
    assert output == root / "visualization" / "neuroglancer"
    document = json.loads((output / "sources.json").read_text())
    assert len(document["sources"]) == 4
    assert document["source_complete"]
    assert document["source_root"] == "../.."
    assert all(snapshot(root)[name] == value for name, value in before.items())
    for descriptor, sweep in zip(document["sources"], plan.sweeps):
        transform = SweepTransform(sweep, profile.calibration_for(sweep))
        matrix = np.asarray(descriptor["matrix"])
        assert matrix.shape == (3, 4)
        for index in ((0, 0, 0), tuple(n - 1 for n in descriptor["shape"])):
            ng_center = np.asarray(index) + 0.5
            actual = matrix[:, :3] @ ng_center + matrix[:, 3]
            expected = transform.map_points(
                np.asarray(index) + descriptor["crop_start"]
            )
            np.testing.assert_allclose(actual, expected)
        assert descriptor["dtype"] == "<u2"
        assert (
            0 <= descriptor["contrast_range"][0] < descriptor["contrast_range"][1] < 100
        )
    state = json.loads((output / "state.template.json").read_text())
    assert state["dimensions"] == {a: [1e-6, "m"] for a in "xyz"}
    assert list(state["layers"][0]["source"]["transform"]["inputDimensions"]) == [
        "frame",
        "row",
        "column",
    ]
    assert "approximate" in state["title"]
    assert (
        state["layers"][0]["shaderControls"]["intensity"]["range"]
        == document["sources"][0]["contrast_range"]
    )
    assert all(
        "__NAVIGATE_DATA_ROOT__" in layer["source"]["url"] for layer in state["layers"]
    )
    assert (
        "raw" not in (output / "sources.json").read_text()
    )  # No absolute source path.
    with pytest.raises(FileExistsError):
        export_neuroglancer(root, profile)


def test_confirmed_synthetic_timing_is_saved_without_an_explicit_profile(tmp_path):
    root, _ = acquire(tmp_path)
    output = export_neuroglancer(root)
    profile = json.loads((output / "reconstruction-profile.json").read_text())
    assert profile["profile_id"] == "confirmed-synthetic-timing"
    assert profile["bindings"][0]["calibration"]["timing"]["provenance"] == "synthetic"


def test_grouped_timing_rejected_before_any_package_is_published(tmp_path):
    root, _ = acquire(tmp_path)
    profile = profile_for(
        root,
        timing=SweepTiming(
            1_000_000, row_model="grouped", row_interval_ns=1000, row_group_size=2
        ),
    )
    with pytest.raises(ValueError, match="nonaffine"):
        export_neuroglancer(root, profile)
    assert not (root / "visualization").exists()


def test_partial_run_requires_explicit_skip_and_keeps_omitted_identities(tmp_path):
    root, plan = acquire(tmp_path, plan=make_slab(multi=True), stop_after_sweep=True)
    with pytest.raises(ValueError, match="incomplete"):
        export_neuroglancer(root)
    output = export_neuroglancer(root, incomplete_policy="skip")
    document = json.loads((output / "sources.json").read_text())
    assert not document["source_complete"]
    assert document["skipped_sweep_indices"] == list(range(1, len(plan.sweeps)))
    assert len(document["sources"]) == 1
    assert any("Incomplete" in warning for warning in document["warnings"])


def test_virtual_zarr_serves_cropped_pixels_after_folder_move(tmp_path):
    root, _ = acquire(tmp_path, plan=make_slab(multi=True, direction=-1))
    export_neuroglancer(root)
    relocated = tmp_path / "relocated"
    shutil.move(root, relocated)
    with open_saved_slab(relocated) as source:
        first = source.sweeps[0]
        expected, _ = first.read_region(tuple(slice(0, n) for n in first.shape_zyx))
    service = start_viewer(relocated, open_browser=False)
    try:
        assert service.url.startswith("https://neuroglancer-demo.appspot.com/#!")
        with urlopen(service.data_url + "/state.json", timeout=5) as response:
            state = json.load(response)
        url = state["layers"][0]["source"]["url"].removeprefix("zarr://")
        with urlopen(url + "/.zarray", timeout=5) as response:
            metadata = json.load(response)
        assert metadata["zarr_format"] == 2
        assert metadata["compressor"] is None
        assert len(metadata["shape"]) == 3
        with urlopen(url + "/.zattrs", timeout=5) as response:
            attributes = json.load(response)
            assert attributes["dimension_units"] == ["1e-6 m"] * 3
            assert attributes["_ARRAY_DIMENSIONS"] == [
                "frame",
                "row",
                "column",
            ]
        with urlopen(url + "/0.0.0", timeout=5) as response:
            pixels = np.frombuffer(response.read(), dtype=metadata["dtype"]).reshape(
                metadata["chunks"]
            )
            assert (
                response.headers["Access-Control-Allow-Origin"]
                == "https://neuroglancer-demo.appspot.com"
            )
        np.testing.assert_array_equal(pixels, expected)
        for path in (
            "/sources/sweep-000000/zarr.json",
            "/../slab_manifest.json",
            "/%2e%2e/slab_manifest.json",
            "/sources/sweep-000000/../../../../etc/passwd",
            "/sources/sweep-000000/999999.0.0",
        ):
            with pytest.raises(HTTPError) as error:
                urlopen(service.data_url + path, timeout=5)
            assert error.value.code == 404
            assert (
                error.value.headers["Access-Control-Allow-Origin"]
                == "https://neuroglancer-demo.appspot.com"
            )
    finally:
        service.close()
        service.close()
    # Closing releases the lease; readers can reopen without restarting Navigate.
    with open_saved_slab(relocated):
        pass


def test_modified_viewer_transform_cannot_redirect_or_misplace_data(tmp_path):
    root, _ = acquire(tmp_path)
    output = export_neuroglancer(root)
    path = output / "sources.json"
    document = json.loads(path.read_text())
    document["sources"][0]["matrix"][0][3] += 100
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="transforms differ"):
        start_viewer(output, open_browser=False)
    with open_saved_slab(root):
        pass


def test_optical_override_cannot_change_saved_pixel_geometry(tmp_path):
    root, plan = acquire(tmp_path)
    geometry = default_optical_geometry(plan.calibration)
    geometry["views"][0]["row_vector_um"] = [0, 1, 1]
    with pytest.raises(ValueError, match="vectors differ"):
        export_neuroglancer(root, optical_geometry=geometry)


def test_unreadable_verified_chunk_returns_error_not_zarr_fill(tmp_path):
    root, _ = acquire(tmp_path)
    export_neuroglancer(root)
    service = start_viewer(root, open_browser=False, viewer_url="http://localhost:8000")
    try:
        assert service.url.startswith("http://localhost:8000/#!")
        chunk = next(
            (root / "sweep-000000" / "attempt-000" / "pixels").glob("0.0.0.0.0.0")
        )
        chunk.unlink()
        with pytest.raises(HTTPError) as error:
            urlopen(service.data_url + "/sources/sweep-000000/0.0.0", timeout=5)
        assert error.value.code == 500
    finally:
        service.close()


def test_physical_default_is_explicitly_assumed_and_requires_saved_exposure():
    from types import SimpleNamespace
    from navigate.model.slab_neuroglancer import _default_profile

    source = SimpleNamespace(
        manifest=SimpleNamespace(
            capabilities=[SimpleNamespace(simulation=False)],
            requested_context={"exposure_time_ms": 1.0},
            identity_hash="a" * 64,
            plan=make_slab(),
        )
    )
    profile, warnings = _default_profile(source)
    assert profile.bindings[0].calibration.timing.provenance == "assumed"
    assert profile.bindings[0].calibration.timing.exposure_ns == 1_000_000
    assert profile.bindings[0].calibration.timing.row_model == "global"
    assert "Geometric preview only" in warnings[0]
    source.manifest.requested_context = {}
    with pytest.raises(ValueError, match="saved exposure_time_ms"):
        _default_profile(source)


def test_export_defaults_to_frozen_optical_snapshot(tmp_path):
    from dataclasses import asdict
    from navigate.model.sweep_coordinator import SweepCoordinator
    from navigate.model.synthetic_sweep import (
        SyntheticSweepBackend,
        SyntheticSweepConfig,
    )

    plan = make_slab()
    geometry = default_optical_geometry(plan.calibration)
    config = SyntheticSweepConfig()
    root = tmp_path / "raw"
    result = SweepCoordinator(SyntheticSweepBackend(config)).run_slab(
        plan,
        root,
        "optical-snapshot",
        requested_context={"optical_geometry": geometry},
        confirmed_context={"simulation": True, "synthetic_config": asdict(config)},
    )
    assert result.complete
    output = export_neuroglancer(root)
    assert json.loads((output / "optical-geometry.json").read_text()) == geometry
    changed = json.loads(json.dumps(geometry))
    changed["geometry_id"] = "different"
    with pytest.raises(ValueError, match="frozen acquisition snapshot"):
        export_neuroglancer(root, optical_geometry=changed)


def test_sigterm_releases_cli_viewer_source_lease(tmp_path):
    import os
    import subprocess
    import sys

    if os.name != "posix":
        pytest.skip("POSIX SIGTERM behavior")
    root, _ = acquire(tmp_path)
    export_neuroglancer(root)
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "navigate.model.slab_neuroglancer",
            str(root),
            "--no-browser",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().startswith(
            "https://neuroglancer-demo.appspot.com/#!"
        )
        process.terminate()
        output, error = process.communicate(timeout=10)
        assert process.returncode == 0, error
        with open_saved_slab(root):
            pass
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)


def test_qualification_warning_cannot_be_removed_from_saved_package(tmp_path):
    root, _ = acquire(tmp_path)
    output = export_neuroglancer(root)
    path = output / "sources.json"
    document = json.loads(path.read_text())
    document["warnings"] = []
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="qualification warnings differ"):
        start_viewer(output, open_browser=False)
