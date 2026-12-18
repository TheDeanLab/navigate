"""Zero-copy BigStitcher descriptions preserve indexed pixels and geometry."""

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_bdv_project import (
    _local_reference_path,
    _normalized_xml_reference,
    export_bigstitcher_project,
    normalize_saved_xml,
)
from navigate.model.slab_reader import open_saved_slab, SavedSweep
from navigate.model.slab_export import synthetic_reconstruction_profile
from navigate.tools.slab_calibration import SlabCalibration
from navigate.tools.slab_optical_geometry import (
    default_optical_geometry,
    OpticalGeometryDocument,
)
from navigate.tools.slab_derived_optics import DerivedOpticalGeometry
from navigate.tools.slab_reconstruction import SweepTransform
from test.model.test_slab_acquisition import settings_for, frozen


def acquire(path: Path, direction: int = 1, *, crop: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    settings = settings_for(path, multi=True)
    settings["save_neuroglancer"] = False
    settings["create_bigstitcher_project"] = False
    settings["request"].update(
        direction=direction,
        spacing_mode="mechanical",
        channels=["channel_0", "channel_1"],
    )
    settings["request"]["focus_positions_um"] = []
    settings["request"]["bounds"] = {"lower": [0, -5, -2], "upper": [3, 5, 2]}
    if crop:
        settings["calibration"]["views"][0]["crop_pixels"] = [1, 1]
        settings["request"]["padding_frames"] = 1
    optics = default_optical_geometry(
        SlabCalibration.from_dict(settings["calibration"])
    )
    optics["views"][0].update(mode="angle_xz", angle_xz_deg=135)
    optics["views"][0]["qualification"]["status"] = "nominal"
    settings["optical_geometry"] = optics
    service = SlabAcquisitionService()
    service.start(frozen(service, settings))
    assert service.join(20), service.status()
    assert service.status()["status"] == "complete", service.status()
    return path / "slab"


def hashes(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("crop", [False, True])
def test_metadata_only_project_preserves_every_source_byte_and_transform(
    tmp_path, monkeypatch, direction, crop
):
    source = acquire(tmp_path, direction, crop=crop)
    before = hashes(source)
    monkeypatch.setattr(
        SavedSweep,
        "read_region",
        lambda *a: pytest.fail("Metadata export must not read image pixels"),
    )
    project = export_bigstitcher_project(source)
    assert project == source / "visualization/bigstitcher"
    after = hashes(source)
    assert all(after[name] == digest for name, digest in before.items())
    assert set(after) - set(before) == {".zgroup"} | {
        p.relative_to(source).as_posix() for p in project.rglob("*") if p.is_file()
    }
    assert not (source / ".slab-owner").exists()
    assert json.loads((source / ".zgroup").read_text()) == {"zarr_format": 2}
    document = json.loads((project / "project.json").read_text())
    assert document["image_data_copied"] is document["image_data_resampled"] is False
    assert any("nominal" in w for w in document["warnings"])
    assert len(document["setups"]) >= 8
    tree = ET.parse(project / "dataset.xml")
    loader = tree.find("./SequenceDescription/ImageLoader/ImageLoader")
    assert loader.get("version") == "3.0"
    assert loader.find("zarr").text == "../.."
    with open_saved_slab(source) as saved:
        profile = synthetic_reconstruction_profile(saved)
        for desc, sweep in zip(document["setups"], saved.sweeps):
            transform = SweepTransform(
                sweep.sweep, profile.calibration_for(sweep.sweep)
            )
            offset = np.eye(4)
            offset[:3, 3] = transform.valid_start_zyx
            np.testing.assert_allclose(
                desc["affine_xyz_from_zyx"],
                np.asarray(transform.affine_xyz_from_zyx) @ offset,
            )
            assert desc["higher_dimension_indices_ctp"] == [
                sweep.channel,
                0,
                sweep.position,
            ]
            group = source / loader.find(
                f"zgroups/zgroup[@setup='{desc['setup_id']}']"
            ).get("path")
            metadata = json.loads((group / ".zattrs").read_text())
            pixels = (
                group / metadata["multiscales"][0]["datasets"][0]["path"]
            ).resolve()
            assert pixels == sweep.path / "pixels"
    with pytest.raises(FileExistsError):
        export_bigstitcher_project(source)


def test_sparse_subset_retains_original_indices_and_can_relocate(tmp_path):
    source = acquire(tmp_path / "original")
    project = export_bigstitcher_project(source, sweep_indices=[1, 3])
    document = json.loads((project / "project.json").read_text())
    assert document["selected_sweep_indices"] == [1, 3]
    assert [s["setup_id"] for s in document["setups"]] == [1, 3]
    moved = tmp_path / "moved with spaces" / "slab"
    shutil.copytree(source, moved)
    tree = ET.parse(moved / "visualization/bigstitcher/dataset.xml")
    reference = tree.find('.//ImageLoader[@format="bdv.multimg.zarr"]/zarr')
    assert reference.get("type") == "relative"
    assert (moved / "visualization/bigstitcher" / reference.text).resolve() == moved
    for desc in document["setups"]:
        assert (moved / desc["raw_array"] / ".zarray").is_file()


def test_incomplete_is_opt_in_and_only_completed_attempts_are_selected(tmp_path):
    from navigate.model.sweep_coordinator import SweepCoordinator
    from navigate.model.synthetic_sweep import SyntheticSweepBackend
    from test.model.test_synthetic_slab_acquisition import make_slab

    source = tmp_path / "raw"
    stopped = False

    def progress(value):
        nonlocal stopped
        if value.status == "complete":
            stopped = True

    backend = SyntheticSweepBackend()
    result = SweepCoordinator(backend).run_slab(
        make_slab(multi=True),
        source,
        "partial",
        cancelled=lambda: stopped,
        progress=progress,
        confirmed_context={
            "simulation": True,
            "synthetic_config": asdict(backend.config),
        },
    )
    assert result.cancelled
    with pytest.raises(ValueError, match="incomplete"):
        export_bigstitcher_project(source)
    assert not (source / ".zgroup").exists()
    with open_saved_slab(source, incomplete_policy="skip") as saved:
        profile = synthetic_reconstruction_profile(saved)
    project = export_bigstitcher_project(source, profile, incomplete_policy="skip")
    doc = json.loads((project / "project.json").read_text())
    assert doc["source_complete"] is False
    assert doc["selected_sweep_indices"] == [0]
    assert doc["skipped_sweep_indices"] == [1, 2, 3]


def test_retry_project_selects_successful_attempt_without_rewriting_failed_pixels(
    tmp_path,
):
    from navigate.model.sweep_contract import CoordinatorOptions
    from navigate.model.sweep_coordinator import SweepCoordinator
    from navigate.model.synthetic_sweep import (
        SyntheticSweepBackend,
        SyntheticSweepConfig,
    )
    from test.model.test_synthetic_slab_acquisition import make_slab

    source = tmp_path / "raw"
    backend = SyntheticSweepBackend(
        SyntheticSweepConfig(drop_launches=(1,), fault_attempt_ids=(0,))
    )
    result = SweepCoordinator(backend, CoordinatorOptions(max_attempts=2)).run_slab(
        make_slab(),
        source,
        "retry",
        confirmed_context={
            "simulation": True,
            "synthetic_config": asdict(backend.config),
        },
    )
    assert result.complete
    before = hashes(source)
    with open_saved_slab(source) as saved:
        profile = synthetic_reconstruction_profile(saved)
    project = export_bigstitcher_project(source, profile)
    doc = json.loads((project / "project.json").read_text())
    assert doc["setups"][0]["attempt_id"] == 1
    assert "/attempt-001/pixels" in doc["setups"][0]["raw_array"]
    after = hashes(source)
    assert all(after[name] == digest for name, digest in before.items())


@pytest.mark.parametrize("selection", [[], [0, 0], [-1], [999], [True]])
def test_invalid_selection_does_not_publish(tmp_path, selection):
    source = acquire(tmp_path)
    with pytest.raises(ValueError):
        export_bigstitcher_project(source, sweep_indices=selection)
    assert not (source / "visualization").exists()
    assert not (source / ".zgroup").exists()


def test_lease_wrong_profile_and_unsafe_destinations(tmp_path):
    source = acquire(tmp_path / "a")
    other = acquire(tmp_path / "b")
    with open_saved_slab(other) as saved:
        profile = synthetic_reconstruction_profile(saved)
    with pytest.raises(ValueError, match="another acquisition"):
        export_bigstitcher_project(source, profile)
    with open_saved_slab(source):
        with pytest.raises(FileExistsError):
            export_bigstitcher_project(source)
    with pytest.raises(ValueError):
        export_bigstitcher_project(source, output_directory=tmp_path / "outside")
    with pytest.raises(ValueError):
        export_bigstitcher_project(
            source, output_directory=source / "sub/../../outside"
        )


def test_symlink_project_destination_is_rejected(tmp_path):
    source = acquire(tmp_path)
    try:
        (source / "link").symlink_to(tmp_path, target_is_directory=True)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows account lacks symbolic-link creation privilege")
        raise
    with pytest.raises(ValueError):
        export_bigstitcher_project(source, output_directory=source / "link/project")


def test_group_conflict_and_failed_publication_preserve_source(tmp_path, monkeypatch):
    source = acquire(tmp_path)
    marker = source / ".zgroup"
    marker.write_text('{"zarr_format":3}')
    with pytest.raises(ValueError, match="incompatible"):
        export_bigstitcher_project(source)
    assert marker.read_text() == '{"zarr_format":3}'
    marker.unlink()
    before = hashes(source)

    def fail(*a):
        raise OSError("disk full")

    monkeypatch.setattr("navigate.model.slab_bdv_project._atomic_bytes", fail)
    with pytest.raises(OSError, match="disk full"):
        export_bigstitcher_project(source)
    assert hashes(source) == before
    assert not (source / "visualization/bigstitcher/dataset.xml").exists()
    assert not (source / ".slab-owner").exists()


@pytest.mark.skipif(os.name == "nt", reason="Directory fsync is POSIX-only")
@pytest.mark.parametrize("rollback_fails", [False, True])
def test_publication_fsync_failure_keeps_container_consistent(
    tmp_path, monkeypatch, rollback_fails
):
    source = acquire(tmp_path)
    destination = source / "visualization/bigstitcher"
    fsync = os.fsync
    rmtree = shutil.rmtree

    def fail_after_publication(descriptor):
        if destination.exists():
            raise OSError("publication fsync failed")
        fsync(descriptor)

    def fail_rollback(path, *args, **kwargs):
        if rollback_fails and Path(path) == destination:
            return
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(
        "navigate.model.slab_bdv_project.os.fsync", fail_after_publication
    )
    monkeypatch.setattr("navigate.model.slab_bdv_project.shutil.rmtree", fail_rollback)
    with pytest.raises(OSError, match="publication fsync failed"):
        export_bigstitcher_project(source)
    assert destination.exists() is rollback_fails
    assert (source / ".zgroup").exists() is rollback_fails
    assert not (source / ".slab-owner").exists()


def test_derived_optics_separate_project_keeps_original_positions(tmp_path):
    source = acquire(tmp_path)
    with open_saved_slab(source) as saved:
        optics = default_optical_geometry(saved.manifest.plan.calibration)
        optics["views"][0].update(mode="angle_xz", angle_xz_deg=45)
        derived = DerivedOpticalGeometry(
            saved.manifest.identity_hash, OpticalGeometryDocument.from_dict(optics)
        )
    before = hashes(source)
    project = export_bigstitcher_project(source, derived_optics=derived)
    doc = json.loads((project / "project.json").read_text())
    assert doc["derived_optics"] == derived.to_dict()
    assert any("Re-evaluate overlap" in w for w in doc["warnings"])
    after = hashes(source)
    assert all(after[k] == v for k, v in before.items())


@pytest.mark.parametrize("uri_paths", [False, True])
def test_normalization_preserves_transforms_and_rebases_paths(tmp_path, uri_paths):
    source = acquire(tmp_path / "sample #100%20")
    project = export_bigstitcher_project(source)
    tree = ET.parse(project / "dataset.xml")
    tree.find("BasePath").set("type", "absolute")
    tree.find("BasePath").text = project.as_uri() if uri_paths else str(project)
    inner = tree.find('.//ImageLoader[@format="bdv.multimg.zarr"]')
    inner.set("version", "3.1")
    inner.find("zarr").set("type", "absolute")
    inner.find("zarr").text = source.as_uri() if uri_paths else str(source)
    original = project / "registered.xml"
    tree.write(original)
    before = original.read_bytes()
    normalized = normalize_saved_xml(original)
    assert original.read_bytes() == before
    result = ET.parse(normalized)
    assert result.find("BasePath").text == "."
    assert (
        result.find('.//ImageLoader[@format="bdv.multimg.zarr"]').get("version")
        == "3.0"
    )
    assert (
        result.find('.//ImageLoader[@format="bdv.multimg.zarr"]/zarr').text == "../.."
    )
    assert [e.text for e in result.findall(".//affine")] == [
        e.text for e in tree.findall(".//affine")
    ]
    with pytest.raises(ValueError):
        normalize_saved_xml(original)
    with pytest.raises(ValueError):
        normalize_saved_xml(original, tmp_path / "elsewhere.xml")


@pytest.mark.parametrize("replacement", [None, "-1 0 0", "oops", " "])
def test_normalization_rejects_missing_or_bad_selection(tmp_path, replacement):
    source = acquire(tmp_path)
    project = export_bigstitcher_project(source)
    tree = ET.parse(project / "dataset.xml")
    entry = tree.find(".//zgroups/zgroup")
    if replacement is None:
        entry.attrib.pop("indicies")
    else:
        entry.set("indicies", replacement)
    path = project / "bad.xml"
    tree.write(path)
    with pytest.raises(ValueError):
        normalize_saved_xml(path)
    assert not (project / "bad-compatible.xml").exists()


def test_normalization_preserves_relative_sidecar_base_after_save_as(tmp_path):
    source = acquire(tmp_path / "source")
    project = export_bigstitcher_project(source)
    tree = ET.parse(project / "dataset.xml")
    tree.find("BasePath").set("type", "absolute")
    tree.find("BasePath").text = project.as_uri()
    ET.SubElement(tree.getroot(), "InterestPointReference").text = (
        "interestpoints/a.ip.txt"
    )
    saved_dir = tmp_path / "saved elsewhere"
    saved_dir.mkdir()
    original = saved_dir / "saved.xml"
    tree.write(original)
    result = ET.parse(normalize_saved_xml(original))
    from urllib.parse import unquote

    resolved_base = (saved_dir / unquote(result.find("BasePath").text)).resolve()
    assert resolved_base == project
    assert result.find("InterestPointReference").text == "interestpoints/a.ip.txt"
    zarr = result.find('.//ImageLoader[@format="bdv.multimg.zarr"]/zarr')
    assert (resolved_base / unquote(zarr.text)).resolve() == source


@pytest.mark.parametrize(
    "text,reference_type,windows,expected",
    [
        ("/data/sample #100%20", "absolute", False, "/data/sample #100%20"),
        (
            "file:///data/sample%20%23100%2520",
            "absolute",
            False,
            "/data/sample #100%20",
        ),
        ("file://localhost/data/sample", "absolute", False, "/data/sample"),
        ("../sample%20%23100%2520", "relative", False, "../sample #100%20"),
        (r"C:\data\sample #100%20", "absolute", True, r"C:\data\sample #100%20"),
        ("D:/data/sample #100%20", "absolute", True, "D:/data/sample #100%20"),
        (
            "file:///C:/data/sample%20%23100%2520",
            "absolute",
            True,
            r"C:\data\sample #100%20",
        ),
        ("file:/D:/data/sample", "absolute", True, r"D:\data\sample"),
        ("file://LOCALHOST/C:/data/sample", "absolute", True, r"C:\data\sample"),
        (
            r"\\server\share\data #100%20",
            "absolute",
            True,
            r"\\server\share\data #100%20",
        ),
        (
            "file://server/share/data%20%23100%2520",
            "absolute",
            True,
            r"\\server\share\data #100%20",
        ),
        ("file:////server/share/data", "absolute", True, r"\\server\share\data"),
        ("../sample%20%23100%2520", "relative", True, "../sample #100%20"),
    ],
)
def test_reference_decoder_preserves_platform_targets(
    text, reference_type, windows, expected
):
    """Exercise Windows rules on every CI host without touching foreign paths."""
    assert _local_reference_path(text, reference_type, windows=windows) == expected


@pytest.mark.parametrize(
    "text,reference_type,windows",
    [
        ("", "relative", False),
        ("/data/sample", "relative", False),
        ("../data/sample", "absolute", False),
        ("file:relative/path", "absolute", False),
        ("https://example.test/data", "absolute", False),
        ("file:///data?query", "absolute", False),
        ("file:///data#fragment", "absolute", False),
        ("file://server/share/data", "absolute", False),
        ("file:///data/%00", "absolute", False),
        ("data/%00", "relative", False),
        (r"C:relative\data", "absolute", True),
        (r"C:\data", "relative", True),
        (r"\data", "absolute", True),
        (r"\data", "relative", True),
        ("file:C:relative", "absolute", True),
        ("file:///C:relative", "absolute", True),
        ("file:///data", "absolute", True),
        ("file://server", "absolute", True),
        ("file://user@server/share/data", "absolute", True),
        ("file://server:999/share/data", "absolute", True),
        ("file:///C:/data?query", "absolute", True),
        ("file:///C:/data#fragment", "absolute", True),
        ("file:///C:/data/%00", "absolute", True),
        ("/C:/data", "absolute", True),
        ("../C:/data", "relative", True),
    ],
)
def test_reference_decoder_rejects_ambiguous_or_nonfilesystem_paths(
    text, reference_type, windows
):
    with pytest.raises(ValueError):
        _local_reference_path(text, reference_type, windows=windows)


@pytest.mark.parametrize(
    "target,anchor,windows,expected_type,expected_text",
    [
        (
            "/data/run #100%20",
            "/data/project",
            False,
            "relative",
            "../run%20%23100%2520",
        ),
        ("/data/project", "/data/project", False, "relative", "."),
        (
            r"C:\data\run #100%20",
            r"C:\data\project",
            True,
            "relative",
            "../run%20%23100%2520",
        ),
        (r"C:\data\project", r"C:\data\project", True, "relative", "."),
        (
            r"D:\data\run #100%20",
            r"C:\data\project",
            True,
            "absolute",
            "file:///D:/data/run%20%23100%2520",
        ),
        (
            r"\\server\share\run #100%20",
            r"\\server\share\project",
            True,
            "relative",
            "../run%20%23100%2520",
        ),
        (
            r"\\server\share\run #100%20",
            r"C:\data\project",
            True,
            "absolute",
            "file://server/share/run%20%23100%2520",
        ),
        (
            r"\\server\share\run",
            r"\\other\share\project",
            True,
            "absolute",
            "file://server/share/run",
        ),
    ],
)
def test_reference_serialization_preserves_cross_drive_and_unc_targets(
    target, anchor, windows, expected_type, expected_text
):
    path_type = PureWindowsPath if windows else PurePosixPath
    assert _normalized_xml_reference(
        path_type(target), path_type(anchor), windows=windows
    ) == (expected_type, expected_text)
    decoded = _local_reference_path(expected_text, expected_type, windows=windows)
    resolved = path_type(decoded)
    if expected_type == "absolute":
        assert resolved == path_type(target)


@pytest.mark.skipif(os.name == "nt", reason="POSIX umask permission semantics")
@pytest.mark.parametrize("mask,expected", [(0o022, 0o755), (0o027, 0o750)])
def test_project_publication_preserves_umask_for_shared_analysis(
    tmp_path, mask, expected
):
    source = acquire(tmp_path)
    previous = os.umask(mask)
    try:
        project = export_bigstitcher_project(source)
    finally:
        os.umask(previous)
    assert project.stat().st_mode & 0o777 == expected
    assert (project / "sources").stat().st_mode & 0o777 == expected
    assert (project / "dataset.xml").stat().st_mode & 0o777 == expected & 0o666


@pytest.mark.skipif(os.name == "nt", reason="Foreign Windows paths on POSIX")
@pytest.mark.parametrize(
    "foreign", ["file:/D:/acq", "file:///D%3A/acq", "file:////server/share/acq"]
)
def test_normalization_rejects_windows_uris_without_publishing_copy(tmp_path, foreign):
    source = acquire(tmp_path)
    project = export_bigstitcher_project(source)
    original = project / "registered.xml"
    tree = ET.parse(project / "dataset.xml")
    tree.find("BasePath").text = foreign
    tree.find("BasePath").set("type", "absolute")
    tree.write(original)
    before = original.read_bytes()
    with pytest.raises(ValueError, match="Windows file URI"):
        normalize_saved_xml(original)
    assert original.read_bytes() == before
    assert not original.with_name("registered-compatible.xml").exists()
