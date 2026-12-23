"""Read-only Neuroglancer packages, signed geometry and bounded HTTP pixel access."""

from dataclasses import replace
import copy
import json
from pathlib import Path
import shutil
from urllib.error import HTTPError
from urllib.request import urlopen

import numpy as np
import pytest

from navigate.model.slab_neuroglancer import _state, export_neuroglancer, start_viewer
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


def test_strip_display_contrast_is_shared_only_within_a_view_and_channel():
    """Identical pixel values must not change brightness at strip boundaries."""
    sources = []
    for index, (view, channel, contrast) in enumerate(
        (
            ("right", "green", [100.0, 300.0]),
            ("right", "green", [120.0, 500.0]),
            ("left", "green", [1000.0, 2000.0]),
            ("right", "red", [20.0, 40.0]),
        )
    ):
        sources.append(
            {
                "id": f"sweep-{index:06d}",
                "view_id": view,
                "channel_id": channel,
                "height_index": index // 2,
                "row_index": index % 2,
                "shape": [4, 6, 8],
                "matrix": np.eye(4)[:3].tolist(),
                "contrast_range": contrast,
            }
        )
    original = copy.deepcopy(sources)
    state = _state(sources, [])
    assert [
        layer["shaderControls"]["intensity"]["range"] for layer in state["layers"]
    ] == [[100.0, 500.0], [100.0, 500.0], [1000.0, 2000.0], [20.0, 40.0]]
    assert sources == original  # Preserve each strip's sampled source estimate.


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


def test_roundoff_in_saved_descriptors_is_portable_but_served_values_are_rebuilt(
    tmp_path,
):
    root, _ = acquire(tmp_path)
    output = export_neuroglancer(root)
    path = output / "sources.json"
    document = json.loads(path.read_text())
    expected = document["sources"][0]["matrix"][0][3]
    document["sources"][0]["matrix"][0][3] = float(np.nextafter(expected, np.inf))
    document["sources"][0]["contrast_range"][1] = float(
        np.nextafter(document["sources"][0]["contrast_range"][1], np.inf)
    )
    path.write_text(json.dumps(document))
    service = start_viewer(output, open_browser=False)
    try:
        from urllib.parse import unquote

        state = json.loads(unquote(service.url.split("#!", 1)[1]))
        assert state["layers"][0]["source"]["transform"]["matrix"][0][3] == expected
    finally:
        service.close()


@pytest.mark.parametrize("key", ["shape", "crop_start", "chunks"])
def test_integer_descriptor_fields_remain_exact(tmp_path, key):
    root, _ = acquire(tmp_path)
    output = export_neuroglancer(root)
    path = output / "sources.json"
    document = json.loads(path.read_text())
    document["sources"][0][key][0] += 1
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="transforms differ"):
        start_viewer(output, open_browser=False)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True])
def test_nonfinite_or_boolean_geometry_coefficients_are_rejected(value):
    from navigate.model.slab_neuroglancer import _same_metadata

    assert not _same_metadata({"matrix": [[1.0]]}, {"matrix": [[value]]})


def test_optical_recompile_allows_only_roundoff_and_reads_utf8(tmp_path, monkeypatch):
    from navigate.tools.slab_optical_geometry import OpticalGeometryDocument

    root, plan = acquire(tmp_path)
    geometry = default_optical_geometry(plan.calibration)
    geometry["views"][0]["camera_identity"] = "camera µ ±"
    output = export_neuroglancer(root, optical_geometry=geometry)
    geometry_path = output / "optical-geometry.json"
    geometry_path.write_text(json.dumps(geometry, ensure_ascii=False), encoding="utf-8")
    read_text = Path.read_text

    def portable_read(path, *args, **kwargs):
        if path.parent == output:
            assert kwargs.get("encoding") == "utf-8"
        return read_text(path, *args, **kwargs)

    compile_geometry = OpticalGeometryDocument.compile

    def roundoff(document, calibration):
        compiled = compile_geometry(document, calibration)
        view = compiled.views[0]
        row = list(view.row_vector_um)
        row[0] = float(np.nextafter(row[0], np.inf))
        return replace(
            compiled,
            views=(replace(view, row_vector_um=tuple(row)), *compiled.views[1:]),
        )

    monkeypatch.setattr(Path, "read_text", portable_read)
    monkeypatch.setattr(OpticalGeometryDocument, "compile", roundoff)
    service = start_viewer(output, open_browser=False)
    service.close()


def test_export_directory_inherits_normal_umask_permissions(tmp_path):
    import os
    import stat

    if os.name != "posix":
        pytest.skip("POSIX permission bits")
    root, _ = acquire(tmp_path)
    sibling = root / "ordinary-directory"
    sibling.mkdir()
    output = export_neuroglancer(root)
    assert stat.S_IMODE(output.stat().st_mode) == stat.S_IMODE(sibling.stat().st_mode)


@pytest.mark.parametrize("stop_before_ready", [False, True])
def test_stdin_eof_releases_cli_lease_on_all_platforms(tmp_path, stop_before_ready):
    import subprocess
    import sys
    import queue
    import threading

    from navigate.tools.slab_viewer_process import stop_viewer_process

    root, _ = acquire(tmp_path)
    export_neuroglancer(root)
    script = """
import sys, time
from navigate.model import slab_neuroglancer, slab_reader
original = slab_reader._verify_complete
def slow_verify(*args, **kwargs):
    print('source lease held', flush=True)
    time.sleep(0.5)
    return original(*args, **kwargs)
slab_reader._verify_complete = slow_verify
raise SystemExit(slab_neuroglancer.main(sys.argv[1:]))
"""
    command = (
        [sys.executable, "-c", script]
        if stop_before_ready
        else [sys.executable, "-m", "navigate.model.slab_neuroglancer"]
    )
    command += [
        str(root),
        "--no-browser",
        "--exit-on-stdin-eof",
        "--viewer-url",
        "https://neuroglancer-demo.appspot.com",
    ]
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        lines = queue.Queue()
        reader = threading.Thread(
            target=lambda: lines.put(process.stdout.readline()), daemon=True
        )
        reader.start()
        line = lines.get(timeout=20)
        reader.join(timeout=1)
        assert not reader.is_alive()
        assert line.startswith(
            "source lease held"
            if stop_before_ready
            else "https://neuroglancer-demo.appspot.com/#!"
        )
        assert (root / ".slab-owner").exists()
        stop_viewer_process(process)
        assert not (root / ".slab-owner").exists()
        with open_saved_slab(root):
            pass
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        process.stdout.close()
        process.stderr.close()


def test_failed_startup_exits_cleanly_while_owner_stdin_is_still_open(tmp_path):
    import subprocess
    import sys

    root, _ = acquire(tmp_path)
    output = export_neuroglancer(root)
    path = output / "sources.json"
    document = json.loads(path.read_text())
    document["sources"][0]["matrix"][0][3] += 100
    path.write_text(json.dumps(document))
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "navigate.model.slab_neuroglancer",
            str(root),
            "--exit-on-stdin-eof",
            "--no-browser",
            "--viewer-url",
            "http://localhost:8000",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Deliberately keep the GUI's pipe open while the startup exception exits.
        assert process.wait(timeout=20) == 1
        error = process.stderr.read()
        assert "transforms differ" in error
        assert "Fatal Python error" not in error
        assert not (root / ".slab-owner").exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        process.stdin.close()
        process.stdout.close()
        process.stderr.close()


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_browser_launch_failure_stops_server_before_releasing_source(
    tmp_path, monkeypatch, failure
):
    """An interrupted browser launch must not leave a source-reading thread alive."""
    import threading
    from navigate.model import slab_neuroglancer

    root, _ = acquire(tmp_path)
    export_neuroglancer(root)
    started_threads = []
    start = threading.Thread.start

    def record_start(self):
        started_threads.append(self)
        return start(self)

    def fail_open(_url):
        assert started_threads[0].is_alive()
        assert (root / ".slab-owner").exists()
        raise failure("Browser launch failed")

    monkeypatch.setattr(threading.Thread, "start", record_start)
    monkeypatch.setattr(slab_neuroglancer.webbrowser, "open", fail_open)
    with pytest.raises(failure, match="Browser launch failed"):
        start_viewer(root)
    assert len(started_threads) == 1
    assert not started_threads[0].is_alive()
    assert not (root / ".slab-owner").exists()
    with open_saved_slab(root):
        pass


def test_server_thread_start_failure_releases_source_without_shutdown_deadlock(
    tmp_path, monkeypatch
):
    """A server which never started must close without waiting for serve_forever."""
    import threading
    from navigate.model import slab_neuroglancer

    root, _ = acquire(tmp_path)
    export_neuroglancer(root)

    def fail_start(self):
        raise RuntimeError("No thread resources available")

    def unexpected_shutdown(self):
        pytest.fail("shutdown would block: serve_forever was never started")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    monkeypatch.setattr(
        slab_neuroglancer.ThreadingHTTPServer, "shutdown", unexpected_shutdown
    )
    with pytest.raises(RuntimeError, match="No thread resources available"):
        start_viewer(root, open_browser=False)
    assert not (root / ".slab-owner").exists()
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


@pytest.mark.parametrize(
    "disconnect", [BrokenPipeError, ConnectionResetError, ConnectionAbortedError]
)
def test_cancelled_chunk_is_not_reported_as_a_source_failure(
    tmp_path, monkeypatch, disconnect
):
    """A cancelled browser request must not damage later reads or report 500."""
    from http.client import RemoteDisconnected

    root, _ = acquire(tmp_path)
    export_neuroglancer(root)
    service = start_viewer(root, open_browser=False)
    try:
        handler = service._server.RequestHandlerClass
        send = handler._send
        reported_errors = []
        request_errors = []
        cancelled = False

        def cancel_one_chunk(self, content, mime="application/json"):
            nonlocal cancelled
            if mime == "application/octet-stream" and not cancelled:
                cancelled = True
                raise disconnect("Browser cancelled obsolete chunk")
            return send(self, content, mime)

        monkeypatch.setattr(handler, "_send", cancel_one_chunk)
        monkeypatch.setattr(
            handler, "send_error", lambda self, *args: reported_errors.append(args)
        )
        monkeypatch.setattr(
            service._server,
            "handle_error",
            lambda *args: request_errors.append(args),
        )
        url = service.data_url + "/sources/sweep-000000/0.0.0"
        with pytest.raises(RemoteDisconnected):
            urlopen(url, timeout=5)
        with urlopen(url, timeout=5) as response:
            assert response.status == 200
            assert response.read()
        assert cancelled
        assert reported_errors == []
        assert request_errors == []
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
            "--viewer-url",
            "https://neuroglancer-demo.appspot.com",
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


@pytest.mark.parametrize("export", [False, True])
def test_sigterm_during_source_verification_releases_cli_lease(tmp_path, export):
    """Stop while startup/export owns the source, before a viewer URL exists."""
    import os
    import select
    import subprocess
    import sys

    if os.name != "posix":
        pytest.skip("POSIX SIGTERM behavior")
    root, _ = acquire(tmp_path)
    if not export:
        export_neuroglancer(root)
    script = """
import sys
import threading
from navigate.model import slab_neuroglancer, slab_reader

def hold_verification(*args, **kwargs):
    print("source lease held", flush=True)
    threading.Event().wait()

slab_reader._verify_complete = hold_verification
raise SystemExit(slab_neuroglancer.main(sys.argv[1:]))
"""
    command = [
        sys.executable,
        "-c",
        script,
        str(root),
        "--no-browser",
        "--viewer-url",
        "https://neuroglancer-demo.appspot.com",
    ]
    if export:
        command.append("--export")
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "source lease held"
        assert (root / ".slab-owner").exists()
        process.terminate()
        _, error = process.communicate(timeout=10)
        assert process.returncode == 0, error
        assert not (root / ".slab-owner").exists()
        with open_saved_slab(root):
            pass
        if export:
            assert not (root / "visualization").exists()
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


def test_explicit_default_profile_preserves_launch_warning_provenance(
    tmp_path, monkeypatch
):
    """Supplying the assumed-default profile explicitly must remain launchable."""
    from navigate.model import slab_neuroglancer

    root, _ = acquire(tmp_path)
    profile = replace(
        profile_for(root), profile_id="geometric-preview-assumed-global-timing"
    )
    warning = "Geometric preview only: explicitly reused assumed timing."
    monkeypatch.setattr(
        slab_neuroglancer, "_default_profile", lambda source: (profile, [warning])
    )
    output = export_neuroglancer(root, profile)
    assert warning in json.loads((output / "sources.json").read_text())["warnings"]
    service = start_viewer(root, open_browser=False)
    service.close()


def test_missing_local_client_does_not_lock_source(tmp_path, monkeypatch):
    from navigate.model import slab_neuroglancer

    root, _ = acquire(tmp_path)
    export_neuroglancer(root)

    def missing(name):
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(slab_neuroglancer.importlib, "import_module", missing)
    with pytest.raises(RuntimeError, match=r"navigate-micro\[neuroglancer\]"):
        slab_neuroglancer.start_local_viewer(root, open_browser=False)
    assert not (root / ".slab-owner").exists()


@pytest.fixture
def fake_local_client(monkeypatch):
    """Exercise local client ownership without requiring the optional dependency."""
    from types import SimpleNamespace
    from navigate.model import slab_neuroglancer

    client = SimpleNamespace(running=False, stopped=0, state=None)
    client.server = SimpleNamespace(
        is_server_running=lambda: client.running,
        get_server_url=lambda: "http://127.0.0.1:54321",
    )

    def bind(address, port):
        client.bound = (address, port)

    def viewer():
        client.running = True

        def set_state(state):
            client.state = state

        return SimpleNamespace(
            set_state=set_state,
            get_viewer_url=lambda: "http://127.0.0.1:54321/v/token/",
        )

    def stop():
        client.running = False
        client.stopped += 1

    client.set_server_bind_address = bind
    client.Viewer = viewer
    client.stop = stop
    monkeypatch.setattr(
        slab_neuroglancer.importlib, "import_module", lambda name: client
    )
    return client


@pytest.mark.parametrize("direction", [1, -1])
def test_local_client_keeps_verified_multistrip_state_and_releases_lease(
    tmp_path, fake_local_client, direction
):
    from navigate.model.slab_neuroglancer import start_local_viewer

    root, _ = acquire(tmp_path, plan=make_slab(multi=True, direction=direction))
    package = export_neuroglancer(root)
    before = snapshot(root)
    service = start_local_viewer(package, open_browser=False)
    try:
        assert service.url == "http://127.0.0.1:54321/v/token/"
        assert fake_local_client.bound == ("127.0.0.1", 0)
        assert len(fake_local_client.state["layers"]) == 4
        with urlopen(service.data_url + "/state.json", timeout=5) as response:
            assert json.load(response) == fake_local_client.state
        layer = fake_local_client.state["layers"][0]
        with urlopen(
            layer["source"]["url"].removeprefix("zarr://") + "/0.0.0", timeout=5
        ) as response:
            assert response.read()
            assert (
                response.headers["Access-Control-Allow-Origin"]
                == "http://127.0.0.1:54321"
            )
    finally:
        service.close()
        service.close()
    assert fake_local_client.stopped == 1
    assert not fake_local_client.running
    assert snapshot(root) == before
    with open_saved_slab(root):
        pass


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_local_browser_failure_closes_client_and_source(
    tmp_path, fake_local_client, monkeypatch, failure
):
    from navigate.model import slab_neuroglancer

    root, _ = acquire(tmp_path)
    export_neuroglancer(root)

    def fail(url):
        assert fake_local_client.running
        assert (root / ".slab-owner").exists()
        raise failure("browser failed")

    monkeypatch.setattr(slab_neuroglancer.webbrowser, "open", fail)
    with pytest.raises(failure, match="browser failed"):
        slab_neuroglancer.start_local_viewer(root)
    assert not fake_local_client.running
    assert fake_local_client.stopped == 1
    with open_saved_slab(root):
        pass


def test_local_source_failure_stops_client(tmp_path, fake_local_client):
    from navigate.model.slab_neuroglancer import start_local_viewer

    with pytest.raises(FileNotFoundError):
        start_local_viewer(tmp_path, open_browser=False)
    assert fake_local_client.stopped == 1
    assert not fake_local_client.running


def test_local_launcher_does_not_take_over_an_existing_client(
    tmp_path, fake_local_client
):
    from navigate.model.slab_neuroglancer import start_local_viewer

    fake_local_client.running = True
    with pytest.raises(RuntimeError, match="already running"):
        start_local_viewer(tmp_path, open_browser=False)
    assert fake_local_client.running
    assert fake_local_client.stopped == 0


@pytest.mark.parametrize("external", [False, True])
def test_cli_selects_local_client_unless_explicitly_overridden(
    tmp_path, monkeypatch, external
):
    from types import SimpleNamespace
    from navigate.model import slab_neuroglancer

    calls = []

    def start(package, **kwargs):
        calls.append((package, kwargs))
        return SimpleNamespace(url="http://test", close=lambda: calls.append("closed"))

    monkeypatch.setattr(
        slab_neuroglancer,
        "start_local_viewer" if not external else "start_viewer",
        start,
    )

    def unused(*args, **kwargs):
        pytest.fail("Wrong client selected")

    monkeypatch.setattr(
        slab_neuroglancer,
        "start_viewer" if not external else "start_local_viewer",
        unused,
    )
    monkeypatch.setattr(
        slab_neuroglancer.threading.Event, "wait", lambda self, timeout=None: True
    )
    args = [str(tmp_path), "--no-browser"]
    if external:
        args += ["--viewer-url", "http://localhost:8000"]
    assert slab_neuroglancer.main(args) == 0
    assert calls == [
        (
            tmp_path,
            {
                "open_browser": False,
                **(
                    {"viewer_url": "http://localhost:8000"} if external else {"port": 0}
                ),
            },
        ),
        "closed",
    ]


@pytest.mark.parametrize("signal_name", ["SIGINT", "SIGTERM"])
def test_late_shutdown_signal_cannot_interrupt_lease_cleanup(
    tmp_path, monkeypatch, signal_name
):
    import signal
    from types import SimpleNamespace
    from navigate.model import slab_neuroglancer

    cleaned = []
    previous = signal.getsignal(getattr(signal, signal_name))

    def close():
        signal.raise_signal(getattr(signal, signal_name))
        cleaned.append(True)

    monkeypatch.setattr(
        slab_neuroglancer,
        "start_local_viewer",
        lambda *args, **kwargs: SimpleNamespace(url="http://test", close=close),
    )
    monkeypatch.setattr(
        slab_neuroglancer.threading.Event, "wait", lambda self, timeout=None: True
    )
    assert slab_neuroglancer.main([str(tmp_path), "--no-browser"]) == 0
    assert cleaned == [True]
    assert signal.getsignal(getattr(signal, signal_name)) == previous


@pytest.mark.parametrize("direction", [1, -1])
def test_installed_local_client_serves_its_own_assets_and_pixels(tmp_path, direction):
    """Optional integration check; the HTTP client/assets do not use the internet."""
    client = pytest.importorskip("neuroglancer")
    from navigate.model.slab_neuroglancer import start_local_viewer

    root, _ = acquire(tmp_path, plan=make_slab(multi=True, direction=direction))
    export_neuroglancer(root)
    service = start_local_viewer(root, open_browser=False)
    try:
        assert service.url.startswith("http://127.0.0.1:")
        with urlopen(service.url, timeout=10) as response:
            html = response.read()
            assert response.status == 200
            assert b"neuroglancer" in html.lower()
        import re
        from urllib.parse import urljoin, urlsplit

        scripts = re.findall(r'src="([^"]+\.js)"', html.decode())
        assert scripts
        for script in scripts:
            script_url = urljoin(service.url, script)
            assert urlsplit(script_url).netloc == urlsplit(service.url).netloc
            with urlopen(script_url, timeout=10) as response:
                assert response.status == 200
                assert response.read()
        with urlopen(service.data_url + "/state.json", timeout=5) as response:
            state = json.load(response)
        assert len(state["layers"]) == 4
        with urlopen(
            service.data_url + "/sources/sweep-000000/0.0.0", timeout=5
        ) as response:
            assert response.read()
        assert len(service._viewer.state.layers) == 4
    finally:
        service.close()
    assert not client.server.is_server_running()
    with open_saved_slab(root):
        pass


def test_installed_local_cli_sigterm_releases_both_servers(tmp_path):
    """The default GUI launcher subprocess releases its read lease on Stop."""
    import os
    import select
    import subprocess
    import sys

    if os.name != "posix":
        pytest.skip("POSIX SIGTERM behavior")
    pytest.importorskip("neuroglancer")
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
        assert select.select([process.stdout], [], [], 20)[0]
        url = process.stdout.readline().strip()
        assert url.startswith("http://127.0.0.1:")
        with urlopen(url, timeout=10) as response:
            assert response.status == 200
        assert (root / ".slab-owner").exists()
        process.terminate()
        _, error = process.communicate(timeout=10)
        assert process.returncode == 0, error
        with open_saved_slab(root):
            pass
        from urllib.error import URLError

        with pytest.raises(URLError):
            urlopen(url, timeout=1)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
