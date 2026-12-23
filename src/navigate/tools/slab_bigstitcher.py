# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Run optional Fiji BigStitcher registration and bounded fusion on a BDV export.

This developer command requires JPype and an existing Fiji installation with
BigStitcher. It never acquires images or modifies input XML/pixels. Correlation
and fusion are performed by Fiji's Java implementation, not a Python substitute.
Use ``python -m navigate.tools.slab_bigstitcher --help`` for the command line.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
from pathlib import Path
import sys
import time
from typing import Any
import xml.etree.ElementTree as ET

import numpy as np


def write_fusion_viewer(destination: Path, fusion: dict[str, Any]) -> None:
    """Write a portable N5 viewer state and a read-only localhost launcher."""
    voxel = np.asarray(fusion["voxel_size_um"], dtype=float)
    origin = np.asarray(fusion["origin_um"], dtype=float)
    matrix = np.zeros((3, 4))
    matrix[:3, :3] = np.diag(voxel)
    matrix[:, 3] = origin - 0.5 * voxel
    dimensions = {axis: [1e-6, "m"] for axis in "xyz"}
    state = {
        "dimensions": dimensions,
        "position": (
            origin + voxel * (np.asarray(fusion["shape_xyz"]) - 1) / 2
        ).tolist(),
        "crossSectionScale": float(max(voxel)),
        "layout": "4panel",
        "layers": [
            {
                "type": "image",
                "name": "BigStitcher weighted fusion",
                "source": [
                    {
                        "url": "n5://__DATA_ROOT__/fusion.n5/fused",
                        "transform": {
                            "inputDimensions": dimensions,
                            "outputDimensions": dimensions,
                            "matrix": matrix.tolist(),
                        },
                    }
                ],
                "shader": "#uicontrol invlerp normalized\nvoid main() { emitGrayscale(normalized()); }",
                "shaderControls": {"normalized": {"range": [0, 1000]}},
            }
        ],
    }
    (destination / "fusion-viewer-state.json").write_text(
        json.dumps(state, indent=2) + "\n"
    )
    launcher = '''"""Read-only local viewer; requires neuroglancer, zarr<3, numpy."""
from pathlib import Path
import json
import signal
import numpy as np
import neuroglancer
import zarr

root = Path(__file__).resolve().parent
report = json.loads((root / "bigstitcher-report.json").read_text())
fusion = report["fusion"]
pixels = zarr.open(zarr.N5Store(str(root / "fusion.n5")), mode="r")["fused"]
# N5 dimensions are XYZ; Python's N5Store presents the array in ZYX.
dimensions = neuroglancer.CoordinateSpace(names=["z", "y", "x"], units=["um"] * 3, scales=[1] * 3)
volume = neuroglancer.LocalVolume(pixels, dimensions=dimensions)
state = json.loads((root / "fusion-viewer-state.json").read_text())
transform = state["layers"][0]["source"][0]["transform"]
transform["inputDimensions"] = {axis: [1e-6, "m"] for axis in "zyx"}
transform["matrix"] = np.asarray(transform["matrix"])[:, [2, 1, 0, 3]].tolist()
source = neuroglancer.LayerDataSource(url=volume, transform=neuroglancer.CoordinateSpaceTransform(transform))
state["layers"][0]["source"] = []
sample = np.asarray(pixels[::max(1,pixels.shape[0]//32), ::max(1,pixels.shape[1]//64), ::max(1,pixels.shape[2]//64)])
positive = sample[np.isfinite(sample) & (sample > 0)]
if positive.size:
    state["layers"][0]["shaderControls"] = {"normalized": {"range": [float(np.percentile(positive, 1)), float(np.percentile(positive, 99.8))]}}
neuroglancer.set_server_bind_address(bind_address="127.0.0.1")
viewer = neuroglancer.Viewer()
viewer.set_state(neuroglancer.ViewerState(state))
with viewer.txn() as current:
    current.layers[0].source = [source]
url = viewer.get_viewer_url()
(root / "fusion-viewer-url.txt").write_text(url + "\\n")
print(url, flush=True)
signal.pause()
'''
    (destination / "launch_fusion.py").write_text(launcher)


def connected_components(
    ids: list[int], pairs: list[tuple[int, int]]
) -> list[list[int]]:
    """Return deterministic components of accepted registration links."""
    remaining = set(ids)
    neighbors = {i: set() for i in ids}
    for a, b in pairs:
        neighbors[a].add(b)
        neighbors[b].add(a)
    components = []
    while remaining:
        pending = [min(remaining)]
        found = set()
        while pending:
            item = pending.pop()
            if item not in found:
                found.add(item)
                pending.extend(neighbors[item] - found)
        remaining -= found
        components.append(sorted(found))
    return components


def fusion_grid(
    matrices: list[np.ndarray],
    shapes_xyz: list[list[int]],
    voxel_um: float,
    maximum_voxels: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Bound a common isotropic grid without allocating image pixels."""
    if not math.isfinite(voxel_um) or voxel_um <= 0 or maximum_voxels < 1:
        raise ValueError("Fusion spacing and maximum voxel count must be positive")
    if not matrices or len(matrices) != len(shapes_xyz):
        raise ValueError("One shape is required for each transform")
    corners = []
    for matrix, shape in zip(matrices, shapes_xyz):
        points = np.array(list(itertools.product(*[(0, n - 1) for n in shape])))
        corners.append(points @ matrix[:, :3].T + matrix[:, 3])
    points = np.concatenate(corners)
    lower = np.floor(points.min(axis=0) / voxel_um).astype(np.int64)
    upper = np.ceil(points.max(axis=0) / voxel_um).astype(np.int64)
    count = math.prod(int(n) for n in upper - lower + 1)
    if count > maximum_voxels:
        raise ValueError(
            f"Fusion grid needs {count:,} voxels; allowance is {maximum_voxels:,}. "
            "Increase --fusion-voxel-um or export a smaller subset."
        )
    return lower, upper


def parallelepiped_overlap(
    first: np.ndarray,
    second: np.ndarray,
    first_shape_xyz: list[int],
    second_shape_xyz: list[int],
) -> dict[str, Any]:
    """Measure exact voxel-cell overlap for equal affine linear components."""
    if not np.allclose(first[:, :3], second[:, :3], atol=1e-10, rtol=1e-10):
        return {"available": False, "reason": "Linear transforms differ"}
    basis = first[:, :3]
    inverse = np.linalg.inv(basis)
    shift = inverse @ (second[:, 3] - first[:, 3])
    lower = np.maximum(-0.5, shift - 0.5)
    upper = np.minimum(
        np.asarray(first_shape_xyz) - 0.5, shift + np.asarray(second_shape_xyz) - 0.5
    )
    lengths = np.maximum(0, upper - lower)
    return {
        "available": True,
        "convention": "Voxel-cell support [-0.5, size-0.5], XYZ input order; face widths are perpendicular distances, not oblique edge lengths",
        "second_origin_in_first_voxels": shift.tolist(),
        "local_axis_lengths_voxels": lengths.tolist(),
        "fractions_of_first_axis_lengths": (lengths / first_shape_xyz).tolist(),
        "fractions_of_second_axis_lengths": (lengths / second_shape_xyz).tolist(),
        "face_normal_widths_um": (lengths / np.linalg.norm(inverse, axis=1)).tolist(),
        "overlap_volume_um3": float(abs(np.linalg.det(basis)) * np.prod(lengths)),
    }


def overlap_sample_points(
    matrices: list[np.ndarray], shapes_xyz: list[list[int]], maximum: int = 4096
) -> np.ndarray:
    """Sample fixed world points supported before and after a registration."""
    if not matrices or len(matrices) != len(shapes_xyz):
        raise ValueError("One shape is required for each transform")
    boxes = []
    for matrix, shape in zip(matrices, shapes_xyz):
        corners = np.array(list(itertools.product(*[(1, n - 2) for n in shape])))
        world = corners @ matrix[:, :3].T + matrix[:, 3]
        boxes.append((world.min(0), world.max(0)))
    lower = np.max([v[0] for v in boxes], axis=0)
    upper = np.min([v[1] for v in boxes], axis=0)
    if np.any(upper <= lower):
        return np.empty((0, 3))
    points = np.stack(
        np.meshgrid(
            *[np.linspace(a, b, 48) for a, b in zip(lower, upper)], indexing="ij"
        ),
        axis=-1,
    ).reshape(-1, 3)
    valid = np.ones(len(points), bool)
    for matrix, shape in zip(matrices, shapes_xyz):
        local = (points - matrix[:, 3]) @ np.linalg.inv(matrix[:, :3]).T
        valid &= np.all((local >= 1) & (local <= np.asarray(shape) - 2), axis=1)
    points = points[valid]
    if len(points) > maximum:
        points = points[np.linspace(0, len(points) - 1, maximum).astype(int)]
    return points


def fusion_sample_indices(
    lower: np.ndarray,
    upper: np.ndarray,
    voxel_um: float,
    matrices: list[np.ndarray],
    shapes_xyz: list[list[int]],
) -> np.ndarray:
    """Include narrow pair overlaps that a regular world grid can miss."""
    axes = [
        np.unique(np.linspace(0, int(n) - 1, min(16, int(n))).astype(int))
        for n in upper - lower + 1
    ]
    samples = [np.array(list(itertools.product(*axes)))]
    for first, second in itertools.combinations(range(len(matrices)), 2):
        points = overlap_sample_points(
            [matrices[first], matrices[second]],
            [shapes_xyz[first], shapes_xyz[second]],
            maximum=128,
        )
        indices = np.rint(points / voxel_um).astype(int) - lower
        valid = np.all((indices >= 0) & (indices <= upper - lower), axis=1)
        samples.append(indices[valid])
    return np.unique(np.concatenate(samples), axis=0)


def fiji_runtime(
    fiji: Path, java_home: Path | None = None
) -> tuple[Path, tuple[Path, ...]]:
    """Select an installed Fiji JVM and classpath without updater staging files.

    Parameters
    ----------
    fiji : pathlib.Path
        Installed Fiji application directory containing ``jars`` and ``plugins``.
    java_home : pathlib.Path, optional
        Explicit Java home when more than one bundled runtime is installed.

    Returns
    -------
    pathlib.Path
        Platform-specific JVM library. Ambiguous installations require an
        explicit Java home rather than choosing a filesystem-order candidate.
    tuple of pathlib.Path
        Sorted, nonempty installed JAR files under ``jars`` and ``plugins``.
    """
    library = {"win32": "jvm.dll", "darwin": "libjvm.dylib"}.get(
        sys.platform, "libjvm.so"
    )
    runtime_root = fiji / "java" if java_home is None else java_home
    jvms = sorted(p for p in runtime_root.rglob(library) if p.is_file())
    if not jvms:
        raise ValueError(f"Fiji Java home must contain {library}")
    if len(jvms) != 1:
        raise ValueError("Multiple JVMs found; select one with --java-home")
    jars = tuple(
        sorted(
            p
            for directory in (fiji / "jars", fiji / "plugins")
            for p in directory.rglob("*.jar")
            if p.is_file() and p.stat().st_size > 0
        )
    )
    if not jars:
        raise ValueError("Fiji must contain installed jars or plugins")
    return jvms[0], jars


def fiji_native_options(fiji: Path) -> tuple[str, ...]:
    """Supply Fiji's bundled Blosc library path when starting Java via JPype."""
    folder = {"linux": "linux64", "win32": "win64", "darwin": "macosx"}.get(
        sys.platform
    )
    if folder is None:
        return ()
    native = fiji / "lib" / folder
    if not native.is_dir():
        return ()
    return (f"-Djna.library.path={native}",)


def clear_pairwise_results(data: Any) -> int:
    """Discard saved pair links before evaluating a new registration run.

    Previously registered transforms remain the starting placement, but stale
    links must not enter this run's optimization or connectivity report.
    """
    results = data.getStitchingResults().getPairwiseResults()
    discarded = int(results.size())
    results.clear()
    return discarded


def replace_saved_pairwise_results(path: Path, current_results_xml: str) -> None:
    """Replace only saved pair links with the current in-memory results.

    Fiji 9.0.11 retains loaded PairwiseResult elements as unknown XML, even
    after its in-memory map is cleared. A fresh stitching-results serializer
    supplies only current links; preserve all other saved project metadata.
    """
    current = ET.fromstring(current_results_xml)
    if current.tag != "StitchingResults":
        raise ValueError("Expected serialized StitchingResults")
    tree = ET.parse(path)
    root = tree.getroot()
    stored = root.find("StitchingResults")
    if stored is None:
        stored = ET.SubElement(root, "StitchingResults")
    for child in list(stored):
        if child.tag == "PairwiseResult":
            stored.remove(child)
    stored.extend(current.findall("PairwiseResult"))
    tree.write(path, encoding="utf-8", xml_declaration=True)


def run(args: argparse.Namespace) -> dict[str, Any]:
    """Register one-timepoint BDV strips and save a separate diagnostic fusion."""
    import jpype

    source = args.input_xml.resolve(strict=True)
    destination = args.output_dir.resolve()
    if destination.exists():
        raise ValueError("Output directory must be new; previous results are preserved")
    fiji = args.fiji.resolve(strict=True)
    jvm, jars = fiji_runtime(fiji, getattr(args, "java_home", None))
    if jpype.isJVMStarted():
        raise RuntimeError("Run this command in its own process, before starting a JVM")
    jpype.startJVM(
        str(jvm),
        "-Djava.awt.headless=true",
        *fiji_native_options(fiji),
        f"-Xmx{args.heap_gb}g",
        f"-XX:ActiveProcessorCount={args.threads}",
        classpath=[str(p) for p in jars],
    )
    J = jpype.JClass
    ArrayList = J("java.util.ArrayList")
    HashMap = J("java.util.HashMap")
    Affine = J("net.imglib2.realtransform.AffineTransform3D")
    Group = J(
        "net.preibisch.mvrecon.process.interestpointregistration.pairwise.constellation.grouping.Group"
    )
    Pair = J("net.imglib2.util.ValuePair")
    Result = J(
        "net.preibisch.mvrecon.fiji.spimdata.stitchingresults.PairwiseStitchingResult"
    )
    io = J("net.preibisch.mvrecon.fiji.spimdata.XmlIoSpimData2")()
    data = io.load(str(source))
    seq = data.getSequenceDescription()
    views = sorted(
        list(seq.getViewDescriptions().values()), key=lambda v: int(v.getViewSetupId())
    )
    if len({int(v.getTimePointId()) for v in views}) != 1:
        raise ValueError("This runner requires a one-timepoint subset")
    if any(not v.isPresent() for v in views):
        raise ValueError("This runner requires all selected views to be present")
    if any(str(v.getViewSetup().getVoxelSize().unit()) != "um" for v in views):
        raise ValueError("Input XML must declare voxel units in micrometers (um)")
    if len({int(v.getViewSetup().getChannel().getId()) for v in views}) != 1:
        raise ValueError(
            "Register one channel at a time; do not correlate different labels"
        )
    ids = [int(v.getViewSetupId()) for v in views]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate setup IDs")
    discarded_links = clear_pairwise_results(data)
    destination.mkdir(parents=True)
    report: dict[str, Any] = {
        "input_xml": str(source),
        "input_xml_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "fiji": str(fiji),
        "java_library": str(jvm),
        "discarded_previous_pairwise_results": discarded_links,
        "software_jars": [
            p.name
            for p in jars
            if p.name.startswith(
                ("BigStitcher-", "multiview-reconstruction-", "spim_data-")
            )
        ],
        "method": "Fiji BigStitcher phase correlation, translation global optimization; AVG_BLEND fusion",
        "units": "micrometers; input XML world transforms must be in micrometers",
        "parameters": {
            key: str(value) if isinstance(value, Path) else value
            for key, value in vars(args).items()
        },
        "pairs": [],
    }
    report_path = destination / "bigstitcher-report.json"

    def save_report() -> None:
        report_path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")

    def matrix(view: Any) -> np.ndarray:
        reg = data.getViewRegistrations().getViewRegistration(view)
        reg.updateModel()
        return np.array(
            [[reg.getModel().get(r, c) for c in range(4)] for r in range(3)]
        )

    initial = {i: matrix(v) for i, v in zip(ids, views)}
    view_shapes = {
        int(v.getViewSetupId()): [
            int(v.getViewSetup().getSize().dimension(d)) for d in range(3)
        ]
        for v in views
    }
    report["initial_transforms"] = {str(i): m.tolist() for i, m in initial.items()}
    params = J("net.preibisch.stitcher.algorithm.PairwiseStitchingParameters")()
    params.minOverlap = 0.0
    params.peaksToCheck = 5
    params.doSubpixel = True
    params.interpolateCrossCorrelation = False
    params.useWholeImage = False
    params.manualNumTasks = True
    params.numTasks = 1
    algorithm = J("net.preibisch.stitcher.algorithm.globalopt.TransformationTools")
    aggregator = J("net.preibisch.stitcher.algorithm.GroupedViewAggregator")()
    service = J("java.util.concurrent.Executors").newFixedThreadPool(args.threads)
    accepted = []
    started = time.monotonic()
    save_report()
    try:
        for view_a, view_b in itertools.combinations(views, 2):
            a, b = int(view_a.getViewSetupId()), int(view_b.getViewSetupId())
            group_a, group_b = Group(view_a), Group(view_b)
            pair_report = {
                "setup_a": a,
                "setup_b": b,
                "accepted": False,
                "initial_support_overlap": parallelepiped_overlap(
                    initial[a], initial[b], view_shapes[a], view_shapes[b]
                ),
            }
            start = time.monotonic()
            # The production wrapper conjugates a local shift by the full affine.
            # Different linear parts are first virtually fused in a world overlap.
            equal = np.allclose(
                initial[a][:, :3], initial[b][:, :3], atol=1e-10, rtol=1e-10
            )
            method = (
                algorithm.computeStitching
                if equal
                else algorithm.computeStitchingNonEqualTransformations
            )
            candidate = method(
                group_a,
                group_b,
                data.getViewRegistrations(),
                params,
                seq,
                aggregator,
                jpype.JArray(jpype.JLong)(args.downsample),
                service,
            )
            pair_report["elapsed_seconds"] = time.monotonic() - start
            if candidate is None:
                pair_report["rejection"] = "No overlapping correlation result"
            else:
                affine, correlation = candidate.getA().getA(), float(
                    candidate.getA().getB()
                )
                shift = [float(affine.get(d, 3)) for d in range(3)]
                norm = float(np.linalg.norm(shift))
                pair_report.update(
                    correlation=correlation if math.isfinite(correlation) else None,
                    shift_um=shift if all(math.isfinite(v) for v in shift) else None,
                    shift_norm_um=norm if math.isfinite(norm) else None,
                )
                if not math.isfinite(correlation) or correlation < args.min_correlation:
                    pair_report["rejection"] = "Correlation below acceptance threshold"
                elif not math.isfinite(norm) or norm > args.max_pair_shift_um:
                    pair_report["rejection"] = (
                        "Correction exceeds maximum permitted translation"
                    )
                else:
                    pair = Pair(group_a, group_b)
                    result = Result(
                        pair,
                        candidate.getB(),
                        affine,
                        correlation,
                        Result.calculateHash(
                            data.getViewRegistrations().getViewRegistration(view_a),
                            data.getViewRegistrations().getViewRegistration(view_b),
                        ),
                    )
                    data.getStitchingResults().getPairwiseResults().put(pair, result)
                    accepted.append((a, b))
                    pair_report["accepted"] = True
            report["pairs"].append(pair_report)
            save_report()
        components = connected_components(ids, accepted)
        report["connected_components"] = components
        report["all_tiles_connected"] = len(components) == 1
        # Do not invent weak metadata links across unregistered components.
        # Anchor each component separately; disconnected components retain their
        # initial relative placement and must be reported as unqualified.
        GlobalParameters = J(
            "net.preibisch.mvrecon.fiji.plugin.interestpointregistration.global.GlobalOptimizationParameters"
        )
        Method = J(
            "net.preibisch.mvrecon.fiji.plugin.interestpointregistration.global.GlobalOptimizationParameters$GlobalOptType"
        )
        global_params = GlobalParameters()
        global_params.method = Method.ONE_ROUND_SIMPLE
        global_params.showExpertGrouping = False
        global_params.preAlign = True
        global_params.maxError = 1.0
        global_params.maxIterations = 1000
        global_params.maxPlateauWidth = 100
        Tile = J("mpicbg.spim.data.sequence.Tile")
        for component in components:
            if len(component) == 1:
                continue
            filtering = J(
                "net.preibisch.stitcher.algorithm.SpimDataFilteringAndGrouping"
            )(data)
            tiles = ArrayList()
            for v in views:
                if int(v.getViewSetupId()) in component:
                    tiles.add(v.getViewSetup().getAttribute(Tile.class_))
            filtering.addFilter(Tile.class_, tiles)
            filtering.requestExpertSettingsForGlobalOpt = False
            removed = ArrayList()
            ok = J(
                "net.preibisch.stitcher.algorithm.globalopt.GlobalOptStitcher"
            ).processGlobalOptimization(data, filtering, global_params, removed, True)
            if not ok:
                raise RuntimeError("BigStitcher global optimization did not finish")
            # BigStitcher's HashSet chooses its fixed group nondeterministically.
            # A shared world translation leaves all fitted pair offsets intact
            # and puts the lowest setup ID back at its input position.
            anchor = min(component)
            anchor_view = next(v for v in views if int(v.getViewSetupId()) == anchor)
            translation = initial[anchor][:, 3] - matrix(anchor_view)[:, 3]
            fix = Affine()
            fix.translate(jpype.JArray(jpype.JDouble)(translation.tolist()))
            for v in views:
                if int(v.getViewSetupId()) in component:
                    reg = data.getViewRegistrations().getViewRegistration(v)
                    reg.preconcatenateTransform(
                        J("mpicbg.spim.data.registration.ViewTransformAffine")(
                            "Anchor registration component to its lowest setup ID", fix
                        )
                    )
                    reg.updateModel()
        report["anchored_setup_ids"] = [min(c) for c in components]
        registered = {i: matrix(v) for i, v in zip(ids, views)}
        report["registered_transforms"] = {
            str(i): m.tolist() for i, m in registered.items()
        }
        shifts = {i: registered[i][:, 3] - initial[i][:, 3] for i in ids}
        report["global_corrections_um"] = {
            str(i): value.tolist() for i, value in shifts.items()
        }
        residuals = []
        for pair_report in report["pairs"]:
            if pair_report["accepted"]:
                residual = (
                    shifts[pair_report["setup_b"]]
                    - shifts[pair_report["setup_a"]]
                    - np.asarray(pair_report["shift_um"])
                )
                pair_report["global_fit_residual_um"] = residual.tolist()
                pair_report["global_fit_residual_norm_um"] = float(
                    np.linalg.norm(residual)
                )
                residuals.append(pair_report["global_fit_residual_norm_um"])
        report["maximum_global_fit_residual_um"] = max(residuals, default=None)
        # Independent fixed-world samples evaluate the resulting alignment;
        # this is a diagnostic metric, not another registration algorithm.
        Views = J("net.imglib2.view.Views")
        interpolator = J(
            "net.imglib2.interpolation.randomaccess.NLinearInterpolatorFactory"
        )()
        for pair_report in report["pairs"]:
            a, b = pair_report["setup_a"], pair_report["setup_b"]
            pair_report["registered_support_overlap"] = parallelepiped_overlap(
                registered[a], registered[b], view_shapes[a], view_shapes[b]
            )
            pair_views = [
                next(v for v in views if int(v.getViewSetupId()) == i) for i in (a, b)
            ]
            pair_shapes = [
                [int(v.getViewSetup().getSize().dimension(d)) for d in range(3)]
                for v in pair_views
            ]
            matrices = [initial[a], initial[b], registered[a], registered[b]]
            points = overlap_sample_points(matrices, pair_shapes * 2)
            audit = {
                "shared_world_samples": len(points),
                "sampling": "fixed world XYZ grid; trilinear source interpolation; one-voxel border excluded",
            }
            if len(points) >= 32:
                values = []
                for view, transform in zip(pair_views * 2, matrices):
                    image = (
                        seq.getImgLoader()
                        .getSetupImgLoader(view.getViewSetupId())
                        .getImage(view.getTimePointId())
                    )
                    access = Views.interpolate(
                        Views.extendBorder(
                            J(
                                "net.preibisch.mvrecon.process.fusion.FusionTools"
                            ).convertInput(image)
                        ),
                        interpolator,
                    ).realRandomAccess()
                    coordinates = (points - transform[:, 3]) @ np.linalg.inv(
                        transform[:, :3]
                    ).T
                    sample = []
                    for coordinate in coordinates:
                        access.setPosition(
                            jpype.JArray(jpype.JDouble)(coordinate.tolist())
                        )
                        sample.append(float(access.get().getRealDouble()))
                    values.append(np.asarray(sample))
                for label, first in (("before_ncc", 0), ("after_ncc", 2)):
                    coefficient = float(
                        np.corrcoef(values[first], values[first + 1])[0, 1]
                    )
                    audit[label] = coefficient if math.isfinite(coefficient) else None
            else:
                audit["limitation"] = (
                    "Insufficient shared support for before/after comparison"
                )
            pair_report["independent_overlap_audit"] = audit
        report["qualification"] = (
            "Candidate image-based translations; inspect overlaps before accepting. "
            "Connected components and correlation alone do not establish accuracy."
        )
        registered_xml = destination / "registered.xml"
        io.save(data, str(registered_xml))
        # A fresh serializer avoids the old writer's preserved unknown XML.
        results_xml = J(
            "net.preibisch.mvrecon.fiji.spimdata.stitchingresults.XmlIoStitchingResults"
        )().toXml(data.getStitchingResults())
        replace_saved_pairwise_results(
            registered_xml,
            str(J("org.jdom2.output.XMLOutputter")().outputString(results_xml)),
        )
        report["registered_xml"] = str(registered_xml)
        report["registration_seconds"] = time.monotonic() - started
        save_report()
        if not args.skip_fusion:
            shapes = [
                [int(v.getViewSetup().getSize().dimension(d)) for d in range(3)]
                for v in views
            ]
            lower, upper = fusion_grid(
                list(registered.values()),
                shapes,
                args.fusion_voxel_um,
                args.max_fusion_voxels,
            )
            maps = HashMap()
            selected = ArrayList()
            for view, m in zip(views, registered.values()):
                affine = Affine()
                affine.set(
                    jpype.JArray(jpype.JDouble)(
                        (m / args.fusion_voxel_um).ravel().tolist()
                    )
                )
                maps.put(view, affine)
                selected.add(view)
            interval = J("net.imglib2.FinalInterval")(
                jpype.JArray(jpype.JLong)(lower.tolist()),
                jpype.JArray(jpype.JLong)(upper.tolist()),
            )
            fusion = J("net.preibisch.mvrecon.process.fusion.FusionTools").fuseVirtual(
                seq.getImgLoader(),
                maps,
                seq.getViewDescriptions(),
                selected,
                J(
                    "net.preibisch.mvrecon.fiji.plugin.fusion.FusionGUI$FusionType"
                ).AVG_BLEND,
                interval,
            )
            fusion_path = destination / "fusion.n5"
            writer = J("org.janelia.saalfeldlab.n5.N5FSWriter")(str(fusion_path))
            fusion_start = time.monotonic()
            J("org.janelia.saalfeldlab.n5.imglib2.N5Utils").save(
                fusion,
                writer,
                "fused",
                jpype.JArray(jpype.JInt)([64, 64, 64]),
                J("org.janelia.saalfeldlab.n5.GzipCompression")(),
                service,
            )
            writer.close()
            # Check the virtual fusion on a bounded grid, retaining geometric
            # support separately from intensity (zero intensity is valid data).
            sample_indices = fusion_sample_indices(
                lower, upper, args.fusion_voxel_um, list(registered.values()), shapes
            )
            world_samples = (sample_indices + lower) * args.fusion_voxel_um
            fusion_access = fusion.randomAccess()
            fused_values = []
            for index in sample_indices:
                fusion_access.setPosition(jpype.JArray(jpype.JLong)(index.tolist()))
                fused_values.append(float(fusion_access.get().getRealDouble()))
            fused_values = np.asarray(fused_values)
            supports = np.zeros(len(sample_indices), int)
            supported_min = np.full(len(sample_indices), np.inf)
            supported_max = np.full(len(sample_indices), -np.inf)
            near_border = np.zeros(len(sample_indices), bool)
            used_mipmaps = {}
            for view in views:
                # Match FusionTools' selected pyramid level and its voxel-center
                # transform; comparing a reduced fusion to base-level pixels
                # would confuse anti-alias filtering with incorrect blending.
                selected_model = maps.get(view).copy()
                factors = jpype.JArray(jpype.JDouble)([0.0, 0.0, 0.0])
                image = J(
                    "net.preibisch.mvrecon.process.downsampling.DownsampleTools"
                ).openDownsampled(seq.getImgLoader(), view, selected_model, factors)
                used_mipmaps[str(view.getViewSetupId())] = list(factors)
                transform = (
                    np.array(
                        [[selected_model.get(r, c) for c in range(4)] for r in range(3)]
                    )
                    * args.fusion_voxel_um
                )
                shape = [int(image.dimension(d)) for d in range(3)]
                local = (world_samples - transform[:, 3]) @ np.linalg.inv(
                    transform[:, :3]
                ).T
                inside = np.all((local >= 0) & (local <= np.asarray(shape) - 1), axis=1)
                interior = np.all(
                    (local >= 1) & (local <= np.asarray(shape) - 2), axis=1
                )
                near_border |= inside & ~interior
                supports += inside.astype(int)
                access = Views.interpolate(
                    Views.extendBorder(
                        J(
                            "net.preibisch.mvrecon.process.fusion.FusionTools"
                        ).convertInput(image)
                    ),
                    interpolator,
                ).realRandomAccess()
                for i in np.flatnonzero(inside):
                    access.setPosition(jpype.JArray(jpype.JDouble)(local[i].tolist()))
                    value = float(access.get().getRealDouble())
                    supported_min[i] = min(supported_min[i], value)
                    supported_max[i] = max(supported_max[i], value)
            tested = (supports > 0) & ~near_border
            # Float interpolation avoids intermediate integer rounding.
            bounded = (fused_values >= supported_min - 0.05) & (
                fused_values <= supported_max + 0.05
            )
            support_audit = {
                "sample_count": len(supports),
                "sample_strategy": "Regular 16^3 grid plus up to128 fixed-world overlap samples per tile pair, rounded to fusion voxel centers",
                "selected_source_downsample_xyz": used_mipmaps,
                "geometric_source_count_histogram": {
                    str(n): int(np.count_nonzero(supports == n))
                    for n in np.unique(supports)
                },
                "unsupported_nonzero_samples": int(
                    np.count_nonzero((supports == 0) & (fused_values != 0))
                ),
                "finite_samples": int(np.count_nonzero(np.isfinite(fused_values))),
                "interior_convex_combination_tested": int(np.count_nonzero(tested)),
                "interior_convex_combination_violations": int(
                    np.count_nonzero(tested & ~bounded)
                ),
                "convex_violation_examples": [
                    {
                        "world_um": world_samples[i].tolist(),
                        "fused": float(fused_values[i]),
                        "source_min": float(supported_min[i]),
                        "source_max": float(supported_max[i]),
                    }
                    for i in np.flatnonzero(tested & ~bounded)[:5]
                ],
                "description": "Geometric support count is not a saved blend-weight map; convex check excludes one-pixel borders and allows 0.05 intensity units for floating-point interpolation roundoff.",
            }
            report["fusion"] = {
                "path": str(fusion_path),
                "dataset": "fused",
                "shape_xyz": (upper - lower + 1).tolist(),
                "voxel_size_um": [args.fusion_voxel_um] * 3,
                "origin_um": (lower * args.fusion_voxel_um).tolist(),
                "method": "BigStitcher AVG_BLEND, linear interpolation, no intensity adjustment",
                "elapsed_seconds": time.monotonic() - fusion_start,
                "support_audit": support_audit,
            }
            write_fusion_viewer(destination, report["fusion"])
        report["input_xml_unchanged"] = (
            hashlib.sha256(source.read_bytes()).hexdigest()
            == report["input_xml_sha256"]
        )
        report["status"] = (
            "complete"
            if report["all_tiles_connected"]
            else "complete_with_unregistered_components"
        )
        save_report()
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = str(exc)
        save_report()
        raise
    finally:
        service.shutdown()
        if hasattr(seq.getImgLoader(), "close"):
            seq.getImgLoader().close()
    return report


def main() -> None:
    """Parse options for the optional offline BigStitcher command."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fiji", type=Path, required=True)
    parser.add_argument(
        "--java-home",
        type=Path,
        help="Select a Java home if Fiji contains multiple bundled runtimes",
    )
    parser.add_argument("--input-xml", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--downsample", type=int, nargs=3, default=[2, 2, 2], metavar=("X", "Y", "Z")
    )
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--heap-gb", type=int, default=8)
    parser.add_argument("--min-correlation", type=float, default=0.3)
    parser.add_argument("--max-pair-shift-um", type=float, default=20.0)
    parser.add_argument("--fusion-voxel-um", type=float, default=4.0)
    parser.add_argument("--max-fusion-voxels", type=int, default=100_000_000)
    parser.add_argument("--skip-fusion", action="store_true")
    args = parser.parse_args()
    if min(args.downsample) < 1 or args.threads < 1 or args.heap_gb < 1:
        parser.error("Downsampling, threads and heap must be positive")
    if not math.isfinite(args.min_correlation) or not 0 <= args.min_correlation <= 1:
        parser.error("Minimum correlation must be between zero and one")
    if not math.isfinite(args.max_pair_shift_um) or args.max_pair_shift_um <= 0:
        parser.error("Maximum translation must be finite and positive")
    if (
        not math.isfinite(args.fusion_voxel_um)
        or args.fusion_voxel_um <= 0
        or args.max_fusion_voxels < 1
    ):
        parser.error("Fusion spacing and voxel allowance must be finite and positive")
    print(json.dumps(run(args), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
