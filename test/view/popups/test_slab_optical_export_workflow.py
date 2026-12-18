"""Real Tk controls drive synthetic disk acquisition and the local viewer process.

No microscope model, camera SDK, serial connection, or physical backend is used.
The small parent harness supplies the application's worker/dispatcher boundary.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
import gc
import json
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from typing import Any, Callable, Iterator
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
        service_stopped = self.service.join(10)
        process = getattr(self, "_slab_viewer_process", None)
        if process is not None and process.poll() is None:
            from navigate.tools.slab_viewer_process import stop_viewer_process

            stop_viewer_process(process)
        for thread in self.threads:
            thread.join(timeout=10)
            assert not thread.is_alive()
        assert service_stopped, "Synthetic slab acquisition worker did not stop"
        if not self.controller._closed:
            self.controller.close_popup()
        # Release Tk-owning callback cycles before restoring automatic GC.
        self.service._emit = None
        while not self.pending.empty():
            self.pending.get_nowait()
        self.controller._traces.clear()
        self.controller.view = None
        self.controller.parent_controller = None
        self.view = None

    def workers_stopped(self) -> bool:
        """Check every worker before restoring process-wide automatic GC."""
        return self.service.join(0) and all(
            not thread.is_alive() for thread in self.threads
        )


@contextmanager
def main_thread_collection(
    workers_stopped: Callable[[], bool] | None = None,
) -> Iterator[None]:
    """Keep cyclic Tk finalizers on their owner in this in-process harness.

    Navigate normally runs the model in a separate process. This integration
    harness deliberately runs its acquisition worker beside Tk, so automatic
    cyclic collection on that worker could finalize a destroyed Tk interpreter
    left by an earlier test. Collect before workers start and after they join;
    ordinary reference-counted cleanup remains enabled throughout.
    """
    assert threading.current_thread() is threading.main_thread()
    enabled = gc.isenabled()
    gc.disable()
    try:
        gc.collect()
        yield
    finally:
        gc.collect()
        # A failed join must remain a test failure without a later worker GC
        # abort obscuring the diagnostic. Leave automatic GC off on that path.
        if enabled and (workers_stopped is None or workers_stopped()):
            gc.enable()


@pytest.fixture
def workflow(tk_root, tmp_path):
    harness = None
    with main_thread_collection(
        workers_stopped=lambda: harness is None or harness.workers_stopped()
    ):
        harness = SlabGuiHarness(tk_root, tmp_path)
        try:
            yield harness
        finally:
            harness.close()


@pytest.mark.parametrize("originally_enabled", [True, False])
def test_workflow_collects_stale_cycles_on_owner_and_restores_gc(
    originally_enabled: bool,
) -> None:
    """Worker allocations must not finalize stale Tk-like object cycles."""
    previous = gc.isenabled()
    finalized = []
    owner = threading.get_ident()

    class OwnedCycle:
        def __init__(self) -> None:
            self.cycle = self

        def __del__(self) -> None:
            finalized.append(threading.get_ident())

    try:
        gc.disable()
        OwnedCycle()  # Represents a destroyed popup retained by a Python cycle.
        if originally_enabled:
            gc.enable()
        with pytest.raises(RuntimeError, match="test cleanup"):
            with main_thread_collection():
                assert finalized == [owner]
                assert not gc.isenabled()
                worker = threading.Thread(
                    target=lambda: [OwnedCycle() for _ in range(2000)]
                )
                worker.start()
                worker.join(timeout=5)
                assert not worker.is_alive()
                assert finalized == [owner]
                raise RuntimeError("test cleanup")
        assert len(finalized) == 2001
        assert set(finalized) == {owner}
        assert gc.isenabled() == originally_enabled
    finally:
        if previous:
            gc.enable()
        else:
            gc.disable()


def test_failed_worker_join_does_not_restore_unsafe_automatic_gc() -> None:
    """A worker leak remains an explicit failure, never a secondary Tcl abort."""
    previous = gc.isenabled()
    release = threading.Event()
    worker = threading.Thread(target=release.wait, daemon=True)
    try:
        gc.enable()
        with pytest.raises(AssertionError, match="worker did not stop"):
            with main_thread_collection(workers_stopped=lambda: not worker.is_alive()):
                worker.start()
                worker.join(timeout=0.01)
                assert not worker.is_alive(), "worker did not stop"
        assert worker.is_alive()
        assert not gc.isenabled()
    finally:
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        gc.collect()
        if previous:
            gc.enable()
        else:
            gc.disable()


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


def test_real_tk_bigstitcher_forward_then_reverse_without_restart(workflow, tmp_path):
    """One popup and service acquire both directions and publish four raw tiles."""
    view = workflow.view
    controller = workflow.controller
    service = workflow.service
    assert view.variables["create_bigstitcher_project"].get() == "no"
    view.inputs["create_bigstitcher_project"].invoke()
    assert view.variables["create_bigstitcher_project"].get() == "yes"
    assert (
        workflow.configuration["experiment"]["ContinuousSlab"][
            "create_bigstitcher_project"
        ]
        is True
    )
    for direction, name in ((1, "forward"), (-1, "reverse")):
        source_root = tmp_path / name
        view.variables["output_directory"].set(str(source_root))
        view.variables["direction"].set("+1" if direction == 1 else "-1")
        view.buttons["preview"].invoke()
        workflow.until(lambda: controller._preview_settings is not None)
        frozen = copy.deepcopy(controller._preview_settings)
        assert frozen["create_bigstitcher_project"] is True
        assert frozen["optical_geometry"] == workflow.optics
        assert len(view.sweeps.get_children()) == 4
        assert "Minimum achieved" in view.overlap_summary.get()
        assert "below requested overlap" not in view.overlap_summary.get()
        assert view.buttons["acquire"].instate(["!disabled"])
        view.buttons["acquire"].invoke()
        workflow.until(lambda: controller._terminal_received)
        assert service.join(10)
        status = service.status()
        assert status["status"] == "complete", status
        assert status["cleanup_safe"] and not status["recovery_required"]
        assert status["bigstitcher_status"] == "complete", status
        assert status["bigstitcher_error"] is None
        assert status["complete_sweeps"] == 4
        assert not controller._busy
        assert "BigStitcher project saved" in view.status.get()
        assert view.inputs["create_bigstitcher_project"].instate(["!disabled"])

        project = Path(status["bigstitcher_directory"])
        xml = ET.parse(project / "dataset.xml").getroot()
        setups = xml.findall("SequenceDescription/ViewSetups/ViewSetup")
        registrations = xml.findall("ViewRegistrations/ViewRegistration")
        assert len(setups) == len(registrations) == 4
        metadata = json.loads((project / "project.json").read_text())
        assert metadata["source_complete"] is True
        assert metadata["image_data_copied"] is False
        assert metadata["image_data_resampled"] is False
        assert (project / metadata["source_root"]).resolve() == source_root.resolve()
        assert metadata["selected_sweep_indices"] == [0, 1, 2, 3]
        manifest = load_slab_manifest(source_root)
        assert metadata["source_manifest_identity"] == manifest.identity_hash
        assert len(manifest.plan.height_positions_um) == 2
        assert len(manifest.plan.slow_positions_um) == 2
        # Optional project publication must not alter the resumable raw identity.
        assert "create_bigstitcher_project" not in manifest.requested_context
        total_saved = 0
        for registration, setup, sweep, attempt in zip(
            registrations, metadata["setups"], manifest.plan.sweeps, manifest.attempts
        ):
            assert np.sign(sweep.signed_step_um) == direction
            assert setup["height_index"] == sweep.height_index
            assert setup["row_index"] == sweep.row_index
            assert (source_root / setup["raw_array"] / ".zarray").is_file()
            records, checkpoint = read_attempt(attempt.result)
            assert attempt.execution_complete and checkpoint["complete"]
            assert len(records) == sweep.frame_count
            total_saved += len(records)
            affine = np.fromstring(
                registration.findtext("ViewTransform/affine"), sep=" "
            ).reshape(3, 4)
            np.testing.assert_allclose(
                affine[:, 2],
                [direction * manifest.plan.sampling.mechanical_spacing_um, 0, 0],
            )
            np.testing.assert_allclose(
                affine[:, 1], [-np.sqrt(0.5), 0, np.sqrt(0.5)], atol=1e-12
            )
        assert total_saved == manifest.plan.total_frames
        assert not (source_root / ".slab-owner").exists()
        with open_saved_slab(source_root) as source:
            assert len(source.sweeps) == 4
        assert workflow.controller is controller and workflow.service is service
    assert workflow.operation_threads
    assert all(thread != workflow.owner for thread in workflow.operation_threads)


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
