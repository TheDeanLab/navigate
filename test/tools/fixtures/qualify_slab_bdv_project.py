"""Read original pixels through Fiji's real Zarr/crop loaders and verify XML.

Run in an environment with JPype, NumPy and the Navigate checkout importable.
This never writes image data. Fiji's Save As and normalized compatibility XML
are saved only in the project directory. Pass --relocate only for small synthetic
acquisitions: it copies that entire acquisition into a temporary test location.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any

import numpy as np


def main() -> None:
    """Qualify exact loader values, affine placement, save/reload and relocation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--fiji", required=True)
    parser.add_argument("--java-home", type=Path)
    parser.add_argument("--report", required=True)
    parser.add_argument("--relocate", action="store_true")
    args = parser.parse_args()
    import jpype
    from navigate.model.slab_bdv_project import normalize_saved_xml
    from navigate.tools.slab_bigstitcher import fiji_runtime

    fiji = Path(args.fiji).resolve()
    jvm, jars = fiji_runtime(fiji, args.java_home)
    jpype.startJVM(
        str(jvm),
        "-Djava.awt.headless=true",
        "-Xmx2g",
        classpath=[str(p) for p in jars],
    )
    J = jpype.JClass
    project = Path(args.project).resolve()
    document = json.loads((project / "project.json").read_text())
    source = (project / document["source_root"]).resolve()
    xml_before = hashlib.sha256((project / "dataset.xml").read_bytes()).hexdigest()
    result: dict[str, Any] = {
        "schema": "navigate.slab.bdv-project-qualification",
        "fiji": str(fiji),
        "project": str(project),
        "checks": [],
    }

    def verify(xml: Path, root: Path) -> tuple[dict[str, Any], Any, Any]:
        data = J("net.preibisch.mvrecon.fiji.spimdata.XmlIoSpimData2")().load(str(xml))
        loader = data.getSequenceDescription().getImgLoader()
        count = 0
        error = 0.0
        for description in document["setups"]:
            sid = description["setup_id"]
            image = loader.getSetupImgLoader(sid).getImage(0)
            shape = tuple(description["shape_zyx"])
            assert tuple(image.dimensionsAsLongArray()) == shape[::-1]
            random = image.randomAccess()
            pixels = root / description["raw_array"]
            array = json.loads((pixels / ".zarray").read_text())
            assert array["compressor"] is None
            assert array["chunks"] == [1, 1, 1, 1, *array["shape"][-2:]]
            dtype = np.dtype(array["dtype"])
            columns = array["shape"][-1]
            channel, timepoint, position = description["higher_dimension_indices_ctp"]
            rng = np.random.default_rng(51 + sid)
            points = [(0, 0, 0), tuple(n - 1 for n in shape)]
            points += [tuple(int(rng.integers(n)) for n in shape) for _ in range(14)]
            for point in points:
                frame, row, column = [
                    a + b for a, b in zip(point, description["retained_start_zyx"])
                ]
                with (pixels / f"{position}.{timepoint}.{channel}.{frame}.0.0").open(
                    "rb"
                ) as stream:
                    stream.seek((row * columns + column) * dtype.itemsize)
                    expected = np.frombuffer(stream.read(dtype.itemsize), dtype=dtype)[
                        0
                    ]
                random.setPosition(jpype.JArray(jpype.JLong)(point[::-1]))
                actual = random.get().getRealDouble()
                assert actual == float(expected), (sid, point, expected, actual)
                count += 1
            registration = data.getViewRegistrations().getViewRegistration(0, sid)
            registration.updateModel()
            actual_matrix = np.asarray(
                registration.getModel().getRowPackedCopy()
            ).reshape(3, 4)
            expected_matrix = np.asarray(description["affine_xyz_from_zyx"])[
                :3, [2, 1, 0, 3]
            ]
            error = max(error, float(np.max(np.abs(actual_matrix - expected_matrix))))
            np.testing.assert_allclose(
                actual_matrix, expected_matrix, rtol=0, atol=1e-10
            )
        return (
            {
                "xml": str(xml),
                "setups": len(document["setups"]),
                "sampled_pixels": count,
                "max_affine_element_error_um": error,
            },
            data,
            loader,
        )

    def close(loader: Any) -> None:
        field = loader.getClass().getDeclaredField("underlyingImgLoader")
        field.setAccessible(True)
        field.get(loader).close()

    temporary = None
    try:
        check, data, loader = verify(project / "dataset.xml", source)
        result["checks"].append(check)
        saved = project / "fiji-saved.xml"
        if saved.exists():
            raise FileExistsError(saved)
        J("net.preibisch.mvrecon.fiji.spimdata.XmlIoSpimData2")().save(data, str(saved))
        close(loader)
        compatible = normalize_saved_xml(saved)
        check, _, loader = verify(compatible, source)
        result["checks"].append(check)
        close(loader)
        if args.relocate:
            if (
                sum(p.stat().st_size for p in source.rglob("*") if p.is_file())
                > 100 * 1024 * 1024
            ):
                raise ValueError(
                    "Relocation qualification is bounded to 100 MiB synthetic sources"
                )
            temporary = Path(tempfile.mkdtemp(prefix="bdv relocation with spaces "))
            relocated = temporary / "acquisition"
            shutil.copytree(source, relocated)
            relocated_project = relocated / project.relative_to(source)
            for name in ("dataset.xml", compatible.name):
                check, _, loader = verify(relocated_project / name, relocated)
                result["checks"].append(check)
                close(loader)
        assert (
            hashlib.sha256((project / "dataset.xml").read_bytes()).hexdigest()
            == xml_before
        )
        result["original_xml_unchanged"] = True
        result["status"] = "passed"
        Path(args.report).write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result, indent=2))
    finally:
        jpype.shutdownJVM()
        if temporary is not None:
            shutil.rmtree(temporary)


if __name__ == "__main__":
    main()
