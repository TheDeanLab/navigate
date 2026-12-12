"""Real Tk controls drive synthetic disk acquisition and the local viewer process.

No microscope model, camera SDK, serial connection, or physical backend is used.
The small parent harness supplies the application's worker/dispatcher boundary.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit
from urllib.request import urlopen

import numpy as np
import pytest

from navigate.controller.sub_controllers.continuous_slab import ContinuousSlabController
from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_manifest import load_slab_manifest
from navigate.model.slab_reader import open_saved_slab
from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_optical_geometry import default_optical_geometry
from navigate.view.popups.continuous_slab_popup import ContinuousSlabPopup
from test.model.test_slab_acquisition import settings_for
from test.model.test_synthetic_slab_acquisition import read_attempt


class SlabGuiHarness:
    """Dispatch actual slab service calls off Tk and marshal their responses."""

    def __init__(self, root: Any, directory: Path) -> None:
        self.root = root
        self.owner = threading.get_ident()
        self.pending: Queue = Queue()
        self.errors: list[BaseException] = []
        self.threads: list[threading.Thread] = []
        self.operation_threads: list[int] = []
        settings = settings_for(directory, multi=True)
        settings.pop("request_id")
        settings["request"].update(spacing_mode="mechanical")
        settings["request"]["bounds"] = {
            "lower": [0, -5, -2],
            "upper": [3, 5, 2],
        }
        self.optics = default_optical_geometry(
            SlabCalibration.from_dict(settings["calibration"])
        )
        self.optics["geometry_id"] = "microscope-nominal-plus135"
        self.optics["views"][0].update(mode="angle_xz", angle_xz_deg=135)
        self.optics["views"][0]["qualification"]["status"] = "nominal"
        self.configuration = {
            "configuration": {
                "microscopes": {"test": {"slab_optical_geometry": self.optics}}
            },
            "experiment": {
                "MicroscopeState": {"microscope_name": "test"},
                "ContinuousSlab": settings,
            },
        }
        self.threads_pool = SimpleNamespace(createThread=self.create_thread)
        self.view = ContinuousSlabPopup(root)
        self.controller = ContinuousSlabController(self.view, self)
        self.continuous_slab_controller = self.controller
        self.service = SlabAcquisitionService(emit=self.controller.handle_status)

    def _run_on_main_thread(self, callback: Callable, *args: Any) -> None:
        if threading.get_ident() == self.owner:
            callback(*args)
        else:
            self.pending.put((callback, args))

    def create_thread(self, _resource: str, worker: Callable) -> None:
        def run() -> None:
            try:
                worker()
            except BaseException as error:
                self.errors.append(error)

        thread = threading.Thread(target=run, daemon=True)
        self.threads.append(thread)
        thread.start()

    def execute(self, command: str, settings: dict | None = None) -> None:
        assert threading.get_ident() == self.owner
        operations = {
            "slab_calibration": self.service.import_calibration,
            "slab_preview": self.service.preview,
            "slab_acquire": self.service.start,
        }

        def worker() -> None:
            self.operation_threads.append(threading.get_ident())
            response = operations[command](settings)
            self.controller.handle_status(response)

        self.create_thread("model", worker)

    def until(self, condition: Callable[[], bool], timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            assert threading.get_ident() == self.owner
            while True:
                try:
                    callback, args = self.pending.get_nowait()
                except Empty:
                    break
                callback(*args)
            self.root.update()
            assert not self.errors, self.errors
            if condition():
                return
            time.sleep(0.01)
        pytest.fail(f"GUI workflow timed out: {self.view.status.get()}")

    def close(self) -> None:
        if self.service.busy:
            self.service.cancel()
        assert self.service.join(10)
        process = getattr(self, "_slab_viewer_process", None)
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        for thread in self.threads:
            thread.join(timeout=10)
            assert not thread.is_alive()
        if not self.controller._closed:
            self.controller.close_popup()


@pytest.fixture
def workflow(tk_root, tmp_path):
    harness = SlabGuiHarness(tk_root, tmp_path)
    yield harness
    harness.close()


def acquire_changed_specimen(
    workflow: SlabGuiHarness, directory: Path, direction: int
) -> Path:
    """Load a new specimen with different references, then use real buttons."""
    view = workflow.view
    assert view.optical_variables["angle_xz_deg"].get() == "135.0"
    original = workflow.configuration["experiment"]["ContinuousSlab"]["calibration"]
    specimen = copy.deepcopy(original)
    specimen["calibration_id"] = "second-specimen"
    for axis, reference in zip(specimen["axes"], [10, -20, 30, 7]):
        axis["reference_um"] = reference
    path = directory / "second-specimen.json"
    path.write_text(json.dumps(specimen))
    view.variables["calibration_path"].set(str(path))
    view.buttons["load_calibration"].invoke()
    workflow.until(lambda: workflow.controller._calibration == specimen)
    assert workflow.controller._optical_document == workflow.optics
    assert view.optical_variables["angle_xz_deg"].get() == "135.0"
    # Exercise the visible preset after an intentional unsaved angle change.
    view.optical_variables["angle_xz_deg"].set("-45")
    view.buttons["optical_preset"].invoke()
    assert view.optical_variables["angle_xz_deg"].get() == "135.0"
    view.variables["direction"].set("+1" if direction == 1 else "-1")
    view.buttons["preview"].invoke()
    workflow.until(lambda: workflow.controller._preview_settings is not None)
    frozen = workflow.controller._preview_settings
    assert frozen["backend"] == "synthetic"
    assert frozen["save_neuroglancer"] is True
    assert frozen["optical_microscope"] == "test"
    assert frozen["optical_geometry"] == workflow.optics
    assert frozen["calibration"]["axes"] == specimen["axes"]
    assert len(view.sweeps.get_children()) == 4
    assert view.buttons["acquire"].instate(["!disabled"])
    view.buttons["acquire"].invoke()
    workflow.until(lambda: workflow.controller._terminal_received)
    assert workflow.service.join(10)
    status = workflow.service.status()
    assert status["status"] == "complete", status
    assert status["visualization_status"] == "complete", status
    assert status["complete_sweeps"] == 4
    assert "Neuroglancer visualization saved" in view.status.get()
    assert not workflow.controller._busy
    assert workflow.operation_threads
    assert all(t != workflow.owner for t in workflow.operation_threads)
    return Path(frozen["output_directory"])


@pytest.mark.parametrize("direction", [1, -1])
def test_real_tk_specimen_preset_acquisition_and_automatic_export(
    workflow, tmp_path, direction
):
    root = acquire_changed_specimen(workflow, tmp_path, direction)
    manifest = load_slab_manifest(root)
    assert len(manifest.plan.slow_positions_um) == 2
    assert len(manifest.plan.height_positions_um) == 2
    assert manifest.requested_context["optical_geometry"] == workflow.optics
    package = root / "visualization" / "neuroglancer"
    sources = json.loads((package / "sources.json").read_text())
    assert sources["source_root"] == "../.."
    assert sources["source_complete"]
    assert len(sources["sources"]) == 4
    assert any("nominal" in warning for warning in sources["warnings"])
    total = 0
    for source, sweep, attempt in zip(
        sources["sources"], manifest.plan.sweeps, manifest.attempts
    ):
        records, checkpoint = read_attempt(attempt.result)
        assert checkpoint["complete"] and len(records) == sweep.frame_count
        total += len(records)
        assert source["row_index"] == sweep.row_index
        assert source["height_index"] == sweep.height_index
        matrix = np.asarray(source["matrix"])
        np.testing.assert_allclose(matrix[:, 0], [direction, 0, 0])
        np.testing.assert_allclose(
            matrix[:, 1], [-np.sqrt(0.5), 0, np.sqrt(0.5)], atol=1e-12
        )
        ordinal, row, column = source["crop_start"]
        expected = np.asarray(sweep.image_point(ordinal, row, column))
        expected[0] += direction * 0.008  # 0.8 ms midpoint at 20 um/s.
        np.testing.assert_allclose(
            matrix[:, :3] @ np.full(3, 0.5) + matrix[:, 3], expected
        )
    assert total == manifest.plan.total_frames
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize("direction", [1, -1])
def test_gui_local_launcher_serves_client_and_pixels_and_stop_releases_source(
    workflow, tmp_path, monkeypatch, direction
):
    pytest.importorskip("neuroglancer")
    root = acquire_changed_specimen(workflow, tmp_path, direction)
    real_popen = subprocess.Popen
    launches = []

    def no_browser_popen(command: list[str], **kwargs: Any):
        assert threading.get_ident() != workflow.owner
        assert command[1:3] == ["-m", "navigate.model.slab_neuroglancer"]
        launches.append(command)
        return real_popen([*command, "--no-browser"], **kwargs)

    monkeypatch.setattr(
        "navigate.controller.sub_controllers.continuous_slab.subprocess.Popen",
        no_browser_popen,
    )
    workflow.view.buttons["open_neuroglancer"].invoke()
    log = root / "visualization" / "neuroglancer" / "viewer-launch.log"

    def url_logged() -> bool:
        if not log.exists():
            return False
        return any(
            line.startswith("http://127.0.0.1:")
            for line in log.read_text().splitlines()
        )

    workflow.until(url_logged, timeout=30)
    workflow.until(lambda: not getattr(workflow, "_slab_viewer_launching", False))
    url = next(
        line
        for line in log.read_text().splitlines()
        if line.startswith("http://127.0.0.1:")
    )
    assert len(launches) == 1 and (root / ".slab-owner").exists()
    with urlopen(url, timeout=5) as response:
        assert response.status == 200
        html = response.read().decode()
    javascript = re.search(r'<script[^>]+src="([^"]+\.js)"', html)
    assert javascript, html[:1000]
    with urlopen(urljoin(url, javascript.group(1)), timeout=5) as response:
        assert response.status == 200
        assert len(response.read()) > 1000
    # Read the same event stream consumed by the local browser client.
    parsed = urlsplit(url)
    token = parsed.path.strip("/").split("/")[-1]
    origin = f"{parsed.scheme}://{parsed.netloc}"
    with urlopen(f"{origin}/events/{token}?c=pytest&gc=&gs=", timeout=5) as response:
        state = None
        for _ in range(8):
            line = response.readline().decode()
            if line.startswith("data: "):
                event = json.loads(line[6:])
                if event["k"] == "s":
                    state = event["s"]
                    break
    assert state is not None and len(state["layers"]) == 4
    assert state["dimensions"] == {axis: [1e-6, "m"] for axis in "xyz"}
    for layer in state["layers"]:
        data = layer["source"]["url"].removeprefix("zarr://")
        assert data.startswith("http://127.0.0.1:")
        with urlopen(data + "/.zarray", timeout=5) as response:
            metadata = json.load(response)
        with urlopen(data + "/0.0.0", timeout=5) as response:
            chunk = np.frombuffer(response.read(), dtype=metadata["dtype"])
        assert chunk.size == np.prod(metadata["chunks"])
        assert chunk.max() > chunk.min()
    workflow.until(
        lambda: workflow.view.buttons["stop_neuroglancer"].instate(["!disabled"])
    )
    process = workflow._slab_viewer_process
    workflow.view.buttons["stop_neuroglancer"].invoke()
    workflow.until(lambda: getattr(workflow, "_slab_viewer_process", None) is None)
    assert process.poll() == 0
    assert not (root / ".slab-owner").exists()
    with open_saved_slab(root) as source:
        assert len(source.sweeps) == 4
