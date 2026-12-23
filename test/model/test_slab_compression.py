"""Check lossless pixels through the coordinator, reader, resume and viewers."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from urllib.request import urlopen

import numpy as np
import pytest
import zarr

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_compression import FrameIntegrity, pixel_codec
from navigate.model.slab_manifest import SlabProgress, load_slab_manifest
from navigate.model.slab_neuroglancer import start_viewer
from navigate.model.slab_reader import open_saved_slab
from navigate.model.sweep_contract import CoordinatorOptions
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_sweep import SyntheticSweepBackend
from navigate.tools.simulate_dual_slab import example_settings
from navigate.tools.slab_mirror import SlabMirror
from test.model.test_slab_reader import acquire
from test.model.test_synthetic_slab_acquisition import make_slab


@pytest.mark.parametrize("direction", [-1, 1])
def test_compressed_pair_roundtrip_and_portable_projects(
    tmp_path: Path, direction: int
) -> None:
    """Enable the setting through Preview and serve exact pixels after moving."""
    root = tmp_path / "source"
    settings = example_settings(root, direction=direction)
    settings["compress_pixels"] = True
    service = SlabAcquisitionService()
    frozen = service.preview(settings)["preview"]["normalized_settings"]
    assert frozen["compress_pixels"] is True
    with pytest.raises(ValueError, match="preview"):
        service.start(dict(frozen, compress_pixels=False))
    service.start(frozen)
    assert service.join(30)
    status = service.status()
    assert (
        status["status"]
        == status["visualization_status"]
        == status["bigstitcher_status"]
        == "complete"
    )
    moved = root.rename(tmp_path / "moved")
    manifest = load_slab_manifest(moved)
    assert (
        manifest.options.compress_pixels and manifest.pixel_integrity == "decoded_crc32"
    )
    project = json.loads(
        (moved / "visualization/bigstitcher/project.json").read_bytes()
    )
    assert project["pixel_integrity"] == "decoded_crc32"
    assert not project["image_data_copied"]
    assert len(project["setups"]) == len(manifest.attempts) == 8
    for item in project["setups"]:
        pixels = zarr.open_array(str(moved / item["raw_array"]), mode="r")
        assert pixels.compressor.get_config() == pixel_codec().get_config()
        assert pixels.chunks == (1, 1, 1, 1, *pixels.shape[-2:])
    with open_saved_slab(moved) as source:
        first = source.sweeps[0]
        expected, _ = first.read_region(
            tuple(slice(0, min(n, c)) for n, c in zip(first.shape_zyx, (8, 128, 128)))
        )
    viewer = start_viewer(moved, open_browser=False)
    try:
        with urlopen(viewer.data_url + "/state.json", timeout=5) as response:
            state = json.load(response)
        url = state["layers"][0]["source"]["url"].removeprefix("zarr://")
        with urlopen(url + "/0.0.0", timeout=5) as response:
            actual = np.frombuffer(response.read(), dtype=expected.dtype).reshape(
                expected.shape
            )
        np.testing.assert_array_equal(actual, expected)
    finally:
        viewer.close()
    with pytest.raises(ValueError, match="original Zarr compression"):
        service.preview(
            dict(
                settings,
                output_directory=str(moved),
                resume=True,
                compress_pixels=False,
            )
        )


def test_cache_is_shared_bounded_and_returns_owned_pixels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, plan = acquire(
        tmp_path, multi=True, options=CoordinatorOptions(compress_pixels=True)
    )
    nbytes = int(np.prod(plan.sweeps[0].view.shape)) * 2
    calls = []
    original = FrameIntegrity.decode

    def track(
        self: FrameIntegrity, path: Path, shape: tuple[int, int], dtype: np.dtype
    ) -> np.ndarray:
        calls.append(path)
        return original(self, path, shape, dtype)

    monkeypatch.setattr(FrameIntegrity, "decode", track)
    region = (slice(1, 2), slice(1, 2), slice(2, 3))
    with open_saved_slab(root, cache_bytes=nbytes, max_read_bytes=3) as source:
        a, b = source.sweeps[:2]
        assert not calls
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(a.read_region, [region] * 8))
        assert len(calls) == 1
        for data, mask in results:
            assert data.item() == 22 and mask.item()
            data[:] = 0
        b.read_region(region)
        a.read_region(region)
        assert len(calls) == 3
    with pytest.raises(RuntimeError, match="closed"):
        a.read_region(region)
    with open_saved_slab(root, cache_bytes=nbytes - 1) as source:
        for _ in range(2):
            source.sweeps[0].read_region(region)
        assert len(calls) == 5


@pytest.mark.parametrize("damage", ["missing", "short", "crc", "header"])
def test_corruption_fails_even_after_cache_hit_and_before_resume(
    tmp_path: Path, damage: str
) -> None:
    options = CoordinatorOptions(compress_pixels=True)
    root, plan = acquire(tmp_path, options=options)
    with open_saved_slab(root, cache_bytes=1 << 20) as source:
        sweep = source.sweeps[0]
        chunk = sweep.path / "pixels/0.0.0.0.0.0"
        region = (slice(0, 1),) * 3
        sweep.read_region(region)
        if damage == "missing":
            chunk.unlink()
        elif damage == "short":
            chunk.write_bytes(b"bad")
        elif damage == "header":
            data = bytearray(chunk.read_bytes())
            data[4:8] = b"\xff" * 4
            chunk.write_bytes(data)
        else:
            group = zarr.open_group(str(sweep.path), mode="r+")
            pixels = group["pixels"]
            data = pixels[0, 0, 0, 0]
            before = chunk.stat().st_size
            pixels[0, 0, 0, 0] = data + 1
            assert chunk.stat().st_size == before
        with pytest.raises((ValueError, FileNotFoundError)):
            sweep.read_region(region)
    backend = SyntheticSweepBackend()
    with pytest.raises(ValueError):
        SweepCoordinator(backend, options).run_slab(plan, root, "reader", resume=True)
    assert not backend.sessions and not (root / ".slab-owner").exists()


def test_compressed_cancel_resume_and_mirror(tmp_path: Path) -> None:
    root = tmp_path / "source"
    plan = make_slab(multi=True)
    options = CoordinatorOptions(compress_pixels=True)
    done = []

    def progress(update: SlabProgress) -> None:
        if update.status == "complete":
            done.append(update)

    result = SweepCoordinator(SyntheticSweepBackend(), options).run_slab(
        plan, root, "resume", cancelled=lambda: bool(done), progress=progress
    )
    assert result.cancelled
    with pytest.raises(ValueError, match="identity changed"):
        SweepCoordinator(SyntheticSweepBackend()).run_slab(
            plan, root, "resume", resume=True
        )
    assert (
        SweepCoordinator(SyntheticSweepBackend(), options)
        .run_slab(plan, root, "resume", resume=True)
        .complete
    )
    dest = tmp_path / "mirror"
    assert SlabMirror(root, dest).step()
    with open_saved_slab(dest) as saved:
        assert saved.source_complete
        for sweep in saved.sweeps:
            assert sweep.read_region((slice(0, 1),) * 3)[0].item() == 0


@pytest.mark.parametrize("value", ["no", "yes", 1, None, [], {}])
def test_invalid_compression_fails_before_capture(
    tmp_path: Path, value: object
) -> None:
    settings = example_settings(tmp_path / "raw")
    with pytest.raises(TypeError, match="compression"):
        SlabAcquisitionService().preview(dict(settings, compress_pixels=value))
    assert not (tmp_path / "raw").exists()


def test_uncompressed_legacy_identity_and_sweep_metadata(tmp_path: Path) -> None:
    """Open an attempt that predates compression without changing its identity."""
    from test.model.test_slab_manifest import rewrite_manifest
    from navigate.model.slab_manifest import _metadata_hashes

    root, plan = acquire(tmp_path)
    assert (
        "compress_pixels"
        not in json.loads((root / "slab_manifest.json").read_bytes())["payload"][
            "options"
        ]
    )
    for sweep in root.glob("sweep-*/attempt-*/sweep.json"):
        metadata = json.loads(sweep.read_bytes())
        metadata["options"].pop("compress_pixels", None)
        sweep.write_text(json.dumps(metadata))

    def rehash(doc: dict) -> None:
        for attempt in doc["attempts"]:
            attempt["metadata_hashes"] = _metadata_hashes(
                root / attempt["relative_path"]
            )

    rewrite_manifest(root, rehash, journal=True)
    with open_saved_slab(root) as slab:
        assert not slab.manifest.options.compress_pixels
        assert slab.manifest.pixel_integrity == "not_hashed"
    assert (
        SweepCoordinator(SyntheticSweepBackend())
        .run_slab(plan, root, "reader", resume=True)
        .complete
    )
