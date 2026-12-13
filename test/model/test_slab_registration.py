"""BDV residual transforms round-trip to full raw strips without moving metadata."""

from copy import deepcopy
import json
from pathlib import Path
from urllib.request import urlopen
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from navigate.model.slab_export import export_slab
from navigate.model.slab_neuroglancer import export_optical_reconstruction, start_viewer
from navigate.model.slab_reader import open_saved_slab
from navigate.model.slab_registration import (
    TileRegistration,
    bdv_registration_matrices,
    import_bdv_registration,
)
from navigate.tools.slab_derived_optics import DerivedOpticalGeometry
from navigate.tools.slab_optical_geometry import OpticalGeometryDocument
from test.model.test_slab_derived_neuroglancer import nominal_geometry
from test.model.test_slab_export import acquire, profile_for
from test.model.test_slab_reader import snapshot
from test.model.test_synthetic_slab_acquisition import make_slab


def project(tmp_path: Path, direction: int = 1, subset=(1, 3)):
    root, plan = acquire(tmp_path, plan=make_slab(multi=True, direction=direction))
    profile = profile_for(root)
    geometry = nominal_geometry(plan)
    for view in geometry["views"]:
        view["angle_xz_deg"] = 135.0
    derived = DerivedOpticalGeometry(
        profile.source_manifest_identity, OpticalGeometryDocument.from_dict(geometry)
    )
    output = tmp_path / "bdv"
    export_slab(
        root,
        output,
        profile=profile,
        derived_optics=derived,
        sweep_indices=subset,
        format="n5",
        mode="raw",
        raw_downsample_zyx=(2, 2, 2),
    )
    tree = ET.parse(output / "dataset.xml")
    corrections = {}
    for node in tree.findall("./ViewRegistrations/ViewRegistration"):
        index = int(node.attrib["setup"])
        # Noncommuting residual shear + translation catches wrong composition.
        correction = np.eye(4)
        correction[0, 2] = 0.05
        correction[:3, 3] = [index * 0.1, 2.5, -0.75]
        corrections[index] = correction
        transform = ET.Element("ViewTransform", {"type": "affine"})
        ET.SubElement(transform, "Name").text = "Image registration"
        ET.SubElement(transform, "affine").text = " ".join(
            map(str, correction[:3].ravel())
        )
        node.insert(0, transform)
    registered = output / "registered.xml"
    tree.write(registered)
    registration = import_bdv_registration(output, registered)
    return root, profile, derived, output, registered, registration, corrections


@pytest.mark.parametrize("direction", (1, -1))
def test_proxy_residual_applies_to_full_raw_selected_strips(tmp_path, direction):
    root, profile, derived, output, registered, registration, corrections = project(
        tmp_path, direction
    )
    before = snapshot(root)
    with open_saved_slab(root) as source:
        registration.validate_binding(source, profile, derived)
        expected_pixels, _ = source.sweeps[1].read_region(
            tuple(slice(0, n) for n in source.sweeps[1].shape_zyx)
        )
    for index, correction in registration.corrections().items():
        np.testing.assert_allclose(correction, corrections[index], atol=1e-12)
    initial = export_optical_reconstruction(
        root, "initial", derived.geometry.to_dict(), profile
    )
    final = export_optical_reconstruction(
        root,
        "registered",
        derived.geometry.to_dict(),
        profile,
        tile_registration=registration,
    )
    a = {
        s["sweep_index"]: s
        for s in json.loads((initial / "sources.json").read_text())["sources"]
    }
    b = json.loads((final / "sources.json").read_text())["sources"]
    assert [s["sweep_index"] for s in b] == [1, 3]
    for description in b:
        matrix = np.eye(4)
        matrix[:3] = a[description["sweep_index"]]["matrix"]
        np.testing.assert_allclose(
            description["matrix"],
            (corrections[description["sweep_index"]] @ matrix)[:3],
            atol=1e-12,
        )
        assert description["shape"] == a[description["sweep_index"]]["shape"]
    # Verify HTTP maps a non-first selected setup to its original raw strip.
    service = start_viewer(final, False)
    try:
        with urlopen(service.data_url + "/state.json", timeout=5) as response:
            state = json.load(response)
        address = state["layers"][0]["source"]["url"].removeprefix("zarr://")
        with urlopen(address + "/.zarray", timeout=5) as response:
            metadata = json.load(response)
        with urlopen(address + "/0.0.0", timeout=5) as response:
            pixels = np.frombuffer(response.read(), dtype=metadata["dtype"]).reshape(
                metadata["chunks"]
            )
        start = b[0]["crop_start"]
        selection = tuple(slice(n, n + size) for n, size in zip(start, b[0]["shape"]))
        np.testing.assert_array_equal(pixels, expected_pixels[selection])
    finally:
        service.close()
    after = snapshot(root)
    assert all(after[name] == value for name, value in before.items())
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize(
    "field",
    (
        "source_manifest_identity",
        "profile_sha256",
        "derived_optics_fingerprint",
        "attempt_id",
    ),
)
def test_registration_rejects_stale_source_or_assumptions(tmp_path, field):
    root, profile, derived, _, _, registration, _ = project(tmp_path)
    document = registration.to_dict()
    if field == "attempt_id":
        document["entries"][0][field] += 1
    else:
        document[field] = "a" * 64
    with open_saved_slab(root) as source, pytest.raises(ValueError):
        TileRegistration.from_dict(document).validate_binding(source, profile, derived)


@pytest.mark.parametrize("change", ("setup", "dimensions", "pixels", "baseline"))
def test_import_rejects_changed_export_identity(tmp_path, change):
    _, _, _, output, registered, _, _ = project(tmp_path)
    path = output / "dataset.xml" if change == "baseline" else registered
    tree = ET.parse(path)
    if change == "setup":
        tree.find("./ViewRegistrations/ViewRegistration").set("setup", "99")
    elif change == "dimensions":
        tree.find("./SequenceDescription/ViewSetups/ViewSetup/size").text = "99 99 99"
    elif change == "pixels":
        tree.find("./SequenceDescription/ImageLoader/n5").text = "different.n5"
    else:
        node = tree.find("./ViewRegistrations/ViewRegistration/ViewTransform/affine")
        values = node.text.split()
        values[3] = "123"
        node.text = " ".join(values)
    tree.write(path)
    with pytest.raises(ValueError):
        import_bdv_registration(output, registered)


def test_xml_matrix_order_is_spim_data_concatenation(tmp_path):
    _, _, _, output, registered, _, corrections = project(tmp_path)
    initial = bdv_registration_matrices(output / "dataset.xml")
    final = bdv_registration_matrices(registered)
    for index in initial:
        np.testing.assert_allclose(final[index], corrections[index] @ initial[index])


@pytest.mark.parametrize("authority", ["", "localhost"])
@pytest.mark.parametrize("uri_target", ["base", "pixels"])
def test_import_accepts_java_file_uri_base_path_and_preserves_binding(
    tmp_path, authority, uri_target
):
    directory = tmp_path / "path with spaces"
    directory.mkdir()
    _, _, _, output, registered, original, _ = project(directory)
    tree = ET.parse(registered)
    base = tree.find("BasePath")
    uri = output.as_uri().replace("file://", f"file://{authority}")
    base.text = uri + "/"
    base.set("type", "absolute")
    if uri_target == "pixels":
        pixels = tree.find("./SequenceDescription/ImageLoader/n5")
        pixels.text = uri + "/" + pixels.text
        pixels.set("type", "absolute")
    destination = tmp_path / "registered.xml"
    tree.write(destination)
    imported = import_bdv_registration(output, destination)
    assert imported.to_dict()["entries"] == original.to_dict()["entries"]
    base.text = "file://other-host" + str(output)
    tree.write(destination)
    with pytest.raises(ValueError, match="local files"):
        import_bdv_registration(output, destination)


def test_viewer_rejects_modified_registration_and_releases_source(tmp_path):
    root, profile, derived, _, _, registration, _ = project(tmp_path)
    package = export_optical_reconstruction(
        root,
        "registered",
        derived.geometry.to_dict(),
        profile,
        tile_registration=registration,
    )
    assert "registration applied" in (package / "README.txt").read_text()
    path = package / "tile-registration.json"
    value = json.loads(path.read_text())
    value["entries"][0]["correction_xyz"][0][3] += 1
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="fingerprint"):
        start_viewer(package, False)
    assert not (root / ".slab-owner").exists()


@pytest.mark.parametrize(
    "bad", (np.zeros((4, 4)), np.diag([1, 1, 1, 2]), np.full((4, 4), np.nan))
)
def test_registration_rejects_bad_affines(tmp_path, bad):
    *_, registration, _ = project(tmp_path)
    document = deepcopy(registration.to_dict())
    document["entries"][0]["correction_xyz"] = bad.tolist()
    with pytest.raises(ValueError):
        TileRegistration.from_dict(document)


@pytest.mark.parametrize("relative_target", ["base", "pixels"])
def test_import_decodes_relative_uri_paths_and_preserves_image_binding(
    tmp_path, relative_target
):
    from urllib.parse import quote
    import os

    directory = tmp_path / "path with spaces #100%"
    directory.mkdir()
    _, _, _, output, registered, original, _ = project(directory)
    tree = ET.parse(registered)
    destination = tmp_path / "relocated.xml"
    base = tree.find("BasePath")
    base.text = quote(
        os.path.relpath(output, destination.parent).replace(os.sep, "/"), safe="/"
    )
    base.set("type", "relative")
    if relative_target == "pixels":
        base.text = "."
        pixels = tree.find("./SequenceDescription/ImageLoader/n5")
        pixels.text = quote(
            os.path.relpath(output / pixels.text, destination.parent).replace(
                os.sep, "/"
            ),
            safe="/",
        )
        pixels.set("type", "relative")
    tree.write(destination)
    imported = import_bdv_registration(output, destination)
    assert imported.to_dict()["entries"] == original.to_dict()["entries"]


@pytest.mark.parametrize("target", ["base", "pixels"])
def test_import_rejects_mismatched_xml_path_type(tmp_path, target):
    _, _, _, output, registered, _, _ = project(tmp_path)
    tree = ET.parse(registered)
    node = tree.find(
        "BasePath" if target == "base" else "./SequenceDescription/ImageLoader/n5"
    )
    node.set("type", "absolute")
    node.text = "." if target == "base" else "dataset.n5"
    tree.write(registered)
    with pytest.raises(ValueError, match="valid path types"):
        import_bdv_registration(output, registered)
