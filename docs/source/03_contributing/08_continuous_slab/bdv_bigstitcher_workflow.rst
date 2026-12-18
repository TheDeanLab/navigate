.. _slab_bdv_bigstitcher_workflow:

BDV/BigStitcher registration and fusion
=======================================

**navigate** can export separate Continuous Slab strips for image-based alignment
in BigStitcher, import the resulting corrections, and show the corrected
full-resolution strips in Neuroglancer. Registration estimates how the strips
should move relative to their initial placement. Fusion samples and blends the
aligned strips into a new image. Neither operation changes the acquired pixels,
stage coordinates, or specimen reference.

For the optional metadata-only project referring directly to an acquisition's
existing Zarr pixels, see :ref:`slab_project_and_sampling`. The explicit N5/HDF5
exports below create separate image copies and remain useful for offline
rechunking, registration proxies, or pyramids on another machine.

This is an offline workflow. Close acquisition and any viewer holding the raw
source lease before exporting. The commands do not initialize microscope devices.
Use the **navigate** Python environment; from a source checkout, run them with
that checkout's ``src`` directory on ``PYTHONPATH``.

.. warning::

   **Unresolved: height overlap is too thin to treat registration as qualified.**
   Under the nominal +135-degree geometry, the December 11 dataset has about
   6.57 µm overlap between the first pair of heights and 5.57 µm between later
   heights when measured between voxel centers, approximately 1.5–1.7% of the
   projected height footprint. The row
   overlap is approximately 114 µm, or 12%. A successful export, a visually
   smooth fusion, or a connected registration graph does not resolve this
   acquisition limitation. Row matches were also weak in the specimen test;
   thin height overlap is not established as the sole cause of failed alignment.
   See :ref:`slab_bdv_height_overlap_todo`.

Keep the inputs and outputs separate
------------------------------------

Prepare these files before running the examples:

* ``/data/slab-raw``: the original acquisition directory, containing
  ``slab_manifest.json``, the journal, and all attempt directories.
* ``/data/slab-analysis/profile.json``: the source-bound timing and saved-image
  orientation profile described in :ref:`continuous_slab_reconstruction`.
* ``/data/slab-analysis/optics-plus135-nominal.json``: the complete optical JSON
  saved from the popup's :guilabel:`Optical geometry` tab. Keep its qualification
  marked ``nominal`` and its original camera identity, shape, and center.

Replace every ``/data/...`` and ``/opt/Fiji.app`` example path with a real absolute
path. Create the analysis parent directory first. Each command creates a new
output directory or file; existing results are not overwritten.

For the current microscope, the nominal +135-degree convention means a camera
row vector of ``(-0.165250854763, 0, +0.165250854763)`` µm/pixel and a column
vector of ``(0, +0.2337, 0)`` µm/pixel. This describes increasing native sensor
indices with the chosen signs. It does not change the sign of the stage's
vertical axis. See :ref:`slab_optical_geometry_neuroglancer` for the editor and
the separation between optical geometry and specimen positioning.

The derived export replaces only the camera sampling vectors. It preserves the
frozen first-frame origin, scan direction, row and height positions, padding,
crop, and frame identities. Use identity ``registration_xyz`` matrices in the
initial reconstruction profile; residual per-strip registration is added later.
The profile still needs explicit camera timing. Nominal optics and assumed
timing remain labeled as such after image registration.

Export a two-row, two-height subset
-----------------------------------

First identify the sweep indices. They are acquisition indices, not a fresh
zero-based numbering within the selected subset. This read-only example lists
planned sweeps; the exporter additionally verifies their completed attempts:

.. code-block:: python

   from navigate.model.slab_manifest import load_slab_manifest

   manifest = load_slab_manifest("/data/slab-raw")
   for index, sweep in enumerate(manifest.plan.sweeps):
       print(index, sweep.height_index, sweep.row_index,
             sweep.view.view_id, sweep.channel, sweep.frame_count)

Choose one channel and one view at two adjacent rows and two adjacent heights.
The following example assumes those four indices are ``0 1 2 3``; substitute
the indices from the actual source. Export a registration proxy to reduce disk
space and processing time:

.. code-block:: bash

   python -m navigate.model.slab_export \
       /data/slab-raw /data/slab-analysis/bdv-plus135-proxy \
       --profile /data/slab-analysis/profile.json \
       --derive-optics /data/slab-analysis/optics-plus135-nominal.json \
       --format n5 --mode raw --sweeps 0 1 2 3 \
       --raw-downsample-zyx 2 4 4 \
       --resolutions-xyz 1,1,1 2,2,2 4,4,4 \
       --memory-mib 128 --max-output-gib 10

The source defaults to requiring complete acquisition coverage. If the source
contains an intentionally unfinished acquisition, explicitly add
``--incomplete skip`` to export verified completed strips. Missing coverage
remains recorded separately from the strips deliberately excluded by
``--sweeps``. An unknown or incomplete selected sweep is rejected.

The two downsampling options have different coordinate orders:

* ``--raw-downsample-zyx 2 4 4`` averages blocks of two acquired frames, four
  camera rows, and four camera columns. Integer intensities are rounded to the
  nearest integer, with halfway values rounded to even. This is an explicitly
  lossy **registration proxy**.
  Incomplete edge blocks are excluded and their retained bounds are recorded.
  Its affine places each proxy voxel at the original block's center.
* ``--resolutions-xyz`` creates additional BDV browsing levels relative to the
  exported proxy base level, ordered camera column, camera row, acquired frame.
  The first level must be ``1,1,1``; subsequent factors must increase by integer
  multiples. Valid samples are averaged, with validity masks retained separately.

To export all retained original pixel values instead, omit
``--raw-downsample-zyx`` or set it to ``1 1 1``. Additional pyramid levels may
still be requested. The base level then preserves raw dtype and intensities.
The exporter never pre-deskews raw strips into Cartesian tiles before writing
their affine. ``--max-output-gib`` includes base pixels, pyramid pixels, and
validity masks, but does not guarantee enough free filesystem space.

Keep ``dataset.xml``, ``data.n5``, and ``export_manifest.json`` together. The
manifest binds the export to its acquisition, profile, derived optics, selected
attempts, transforms, and proxy factors. Preserve the initial ``dataset.xml``
**unchanged**. The later importer checks that it still matches the original export.

Register and fuse with Fiji
---------------------------

Use an existing Fiji installation with BigStitcher. Installation and interactive
processing are described in the official `BigStitcher documentation`_. Its
`pairwise shift guide`_ explains alignment of overlapping tiles, and its
`image fusion guide`_ describes producing a single image from aligned views.

For interactive work, open the exported ``dataset.xml`` in BigStitcher, inspect
the initial placement, and begin with translational corrections. Save the
registered project to a **different XML filename** while retaining references
to the same exported N5 image data. Do not re-import each array as an axis-aligned
tile: doing so discards the existing shear and physical placement.

An optional developer runner invokes Fiji's Java implementation from Python.
It requires ``JPype1`` in the active environment and a Linux Fiji installation
with a bundled ``libjvm.so``; these are not needed for normal acquisition. See
the `JPype installation instructions`_ if that optional bridge is missing. Run
the command in a fresh Python process, with no Java virtual machine already
started:

.. code-block:: bash

   python -m navigate.tools.slab_bigstitcher \
       --fiji /opt/Fiji.app \
       --input-xml /data/slab-analysis/bdv-plus135-proxy/dataset.xml \
       --output-dir /data/slab-analysis/bigstitcher-plus135 \
       --downsample 2 2 2 --threads 8 --heap-gb 8 \
       --min-correlation 0.3 --max-pair-shift-um 20 \
       --fusion-voxel-um 4 --max-fusion-voxels 100000000

The runner loads only installed JAR files under Fiji's ``jars`` and ``plugins``
folders, excluding pending updater files and Java runtime libraries. If Fiji
contains more than one bundled Java runtime, add
``--java-home /opt/Fiji.app/java/linux64/<runtime>`` to select one explicitly.
The loader qualification script accepts the same option.

These are bounded starting parameters, not universal acceptance criteria. The
runner uses BigStitcher phase correlation and translation-only global
optimization for a single timepoint and channel. Its ``--downsample`` factors
are relative to the exported base volume. It records candidate and rejected
pairwise shifts, correlations, connected components, fitted corrections, and
residuals in ``bigstitcher-report.json``. It writes a separate ``registered.xml``
and checks that its input XML remained unchanged. When the input XML already
contains stitching results, its registered transforms remain the starting
placement, but its old pairwise links are cleared before this run evaluates
new links. The report records the number discarded, so rejected or unevaluated
old links cannot silently influence the new optimization.

Disconnected groups are anchored separately. Their relative placement remains
dependent on the initial geometry and is reported as
``complete_with_unregistered_components``; they are not joined by invented image
evidence. Check individual links, residuals, recognizable landmarks, and the
direction of corrections before accepting the result. Correlation alone is
not a registration-accuracy measurement.

Unless ``--skip-fusion`` is supplied, the runner also writes ``fusion.n5`` using
BigStitcher weighted averaging with linear interpolation on the requested
isotropic grid. Fusion uses the exported source, so a proxy input produces a
**proxy-resolution diagnostic fusion**, not a full-resolution fused acquisition.
The voxel-count guard limits its grid before allocation. The Java heap setting
does not bound all process or filesystem-cache memory.

Import the corrections and inspect the original pixels
------------------------------------------------------

After evaluating the registration report, import the separately saved XML:

.. code-block:: bash

   python -m navigate.model.slab_registration \
       /data/slab-analysis/bdv-plus135-proxy \
       /data/slab-analysis/bigstitcher-plus135/registered.xml \
       /data/slab-analysis/tile-registration-plus135.json \
       --evidence /data/slab-analysis/bigstitcher-plus135/bigstitcher-report.json

The importer checks setup identities, dimensions, image-data references, and the
unchanged baseline transforms. It composes each residual correction in specimen
micrometers as ``registered_affine @ inverse(exported_affine)``. This cancels
proxy scaling and cropping before applying the correction to full-resolution
strips. The new sidecar is bound to the original acquisition, profile, optics,
and exact sweep attempts. It does not change any raw metadata or claim that the
correction has passed scientific review. Fiji's local ``file:`` URI base paths
are accepted after resolving them to the same exported image-data location;
remote hosts or different image references remain rejected.

Create a separate Neuroglancer reconstruction using the same profile and
optical JSON, plus the registration sidecar:

.. code-block:: bash

   python -m navigate.model.slab_neuroglancer /data/slab-raw \
       --export \
       --profile /data/slab-analysis/profile.json \
       --derive-optics /data/slab-analysis/optics-plus135-nominal.json \
       --reconstruction-name plus135-registered-2row-2height \
       --registration /data/slab-analysis/tile-registration-plus135.json

For an intentionally incomplete source, add ``--skip-incomplete`` here as well.
The new package includes only the explicitly registered strips and reads their
original full-resolution pixels without resampling. It retains the nominal
optical qualification and assumed/measured timing provenance. Existing
reconstruction packages remain available for comparison. Keep the launcher
running while browsing and stop it with :kbd:`Ctrl+C` to release its source
lease. Compare corresponding landmarks in XY, XZ, and YZ with a common contrast
range; inspect both row seams and the much thinner height seams.

To inspect the separate fused diagnostic image, use its generated launcher:

.. code-block:: bash

   python /data/slab-analysis/bigstitcher-plus135/launch_fusion.py

It prints a local viewer link and requires the optional Neuroglancer Python
dependencies. ``fusion-viewer-state.json`` records physical units and the N5
voxel-center convention; it is not a substitute for hosting the image data.
Neither a visually blended seam nor the absence of an apparent gap proves that
unobserved specimen content was acquired. The BDV reader also does not apply
**navigate**'s separate validity arrays automatically.

.. _slab_bigstitcher_synthetic_qualification:

Synthetic Java qualification: December 12, 2026
-----------------------------------------------

The installed Fiji Java implementation was exercised with BigStitcher 3.0.8 and
multiview-reconstruction 9.0.11. This was offline synthetic image processing,
not a physical acquisition or a mock of the registration algorithm. The fixture
contained four overlapping +135-degree strips in a two-row, two-height layout,
each with 64 acquired planes and 80 by 80 camera pixels. Frame spacing was
1.4 µm, and camera-row and camera-column sampling were 1 µm. One run used
forward frame order for all strips; the other reversed the frame order of
setups 2 and 3, exercising the unequal-affine registration path.

The initial tile translations deliberately differed from truth. The expected
correction for setup ``i`` was ``i * (-1.0, +0.8, -0.6)`` µm, with setup 0 fixed
as the reference. Both runs used correlation downsampling ``1 1 1``, minimum
correlation 0.3, maximum permitted pair shift 20 µm, four Java worker threads,
and a 2 µm isotropic fusion grid.

.. list-table:: Measured synthetic registration results
   :header-rows: 1
   :widths: 28 24 24 24

   * - Frame directions
     - Maximum translation error against truth
     - Maximum pair-fit residual
     - Correlation after registration
   * - All forward
     - 0.521 µm
     - 0.744 µm
     - 0.959–0.990
   * - Mixed forward/reverse
     - 0.911 µm
     - 0.554 µm
     - 0.926–0.987

All four setups formed one connected component in both runs. All six pairwise
normalized cross-correlations (NCCs) improved. These independent before/after
comparisons used 4,096 shared specimen-coordinate samples per pair, trilinear
source interpolation, and a one-voxel excluded border. The range before
registration was approximately −0.002–0.664 for all-forward data and
0.020–0.664 for mixed-direction data. A pair-fit residual measures agreement
within the registration graph; the translation error compares directly with
the independently known fixture displacement.

Each fused image was audited at 4,096 positions: all samples were finite and
none had nonzero signal outside the geometric source support. At 1,361 interior
positions per run, no fused value fell outside the range allowed by a weighted
average of the contributing source values, allowing 0.05 intensity units for
floating-point interpolation error. These sampled checks do not replace a
saved blend-weight or coverage map. Both original input XML files remained
unchanged.

The :download:`machine-readable qualification record
<../../../../test/tools/fixtures/bigstitcher_qualification_20261212.json>`
contains exact per-pair values and audit counts. To regenerate the two N5
fixtures from the repository root:

.. code-block:: bash

   python test/tools/fixtures/make_bigstitcher_phantom.py \
       /data/slab-analysis/synthetic-forward
   python test/tools/fixtures/make_bigstitcher_phantom.py \
       /data/slab-analysis/synthetic-mixed --reverse-last

Run the Fiji command for each fixture with the parameters above and a new output
directory. These synthetic results do not qualify the physical specimen's
much thinner height overlap, nominal optics, or camera timing. The separate
specimen-data results follow.

.. _slab_bigstitcher_specimen_qualification:

Specimen dataset 20261211: December 12, 2026
--------------------------------------------

**Data export, diagnostic fusion, and the viewer round trip passed their checks;
image-based registration did not produce an accepted alignment.** Two Fiji runs
rejected all six candidate pairs. Each result retained four separate single-tile
components and applied zero corrections. The resulting ``registered.xml`` files
therefore preserve the initial nominal placement; their filenames do not imply
that the specimen strips were successfully aligned.

The test used completed sweeps 0–3: two rows at each of two adjacent heights,
−35499 and −35125 µm in the recorded stage coordinates. Each original strip was
``1201 × 2304 × 4096`` in frame/row/column order. The ``2 × 4 × 4`` registration
proxy retained the first 1,200 frames to form complete averaging blocks and
produced ``600 × 576 × 1024`` base arrays, with 2× and 4× pyramid levels. The
full-resolution Neuroglancer round trip retained all 1,201 original frames per
strip. Source sweeps 8 and 9 were incomplete and stayed explicitly omitted;
the four selected complete strips did not supply that missing coverage.

.. list-table:: Specimen registration attempts on the saved proxy
   :header-rows: 1
   :widths: 20 20 22 18 20

   * - Attempt
     - Correlation downsampling XYZ
     - Candidate correlation range
     - Accepted pairs
     - Registration stage time
   * - Coarse
     - 2, 2, 2
     - 0.036–0.174
     - 0 of 6
     - 5.786 s
   * - Fine
     - 1, 1, 1
     - 0.015–0.351
     - 0 of 6
     - 9.981 s

The correlation threshold was 0.3 and the maximum permitted translation was
20 µm. The fine run's 0.351 candidate proposed approximately 1,230 µm of motion
and was rejected by the translation bound. No threshold was relaxed to force
a solution. These are warm-cache processing times for a saved, downsampled
proxy, **not acquisition or camera-throughput benchmarks**.

The transformed voxel-cell support gave a first height overlap of 6.738 µm
(1.77%) and a row overlap of 114.470 µm (11.96%). Measuring height extent between
outer voxel centers instead gives approximately 6.573 µm; the difference is
the explicit support convention, not a change to the recorded stage positions.
Row pair correlations were weak despite their larger nominal overlap. The test
therefore does not establish insufficient height overlap as the only problem.
A separate camera-column-sign comparison also gave weak aggregate correlations
for both hypotheses, at most about 0.031, with high-pass correlations below
0.005. It did not justify a column flip. The +135-degree geometry and original
column sign remain unchanged and nominal.

The coarse run wrote a 4 µm isotropic diagnostic fusion of
``516 × 451 × 191`` voxels in specimen X/Y/Z order. An independent targeted
audit compared the persisted Java fusion with Python trilinear samples of its
base N5 sources at 4,727 locations, including overlap regions. All samples were
finite; there were zero nonzero samples outside geometric source support and
zero violations of the allowed weighted-average intensity range. Of the 2,971
interior samples checked, 567 had multiple contributing sources. Geometric
support is not a measured blend-weight map, and this is a fusion of the
unregistered proxy placement, not a full-resolution registered result.

Additional integrity and coordinate checks passed:

* Before/after snapshots agreed for 28,918 original source files. Sizes and
  modification times were checked throughout; 19,334 metadata and selected
  pixel-chunk files also had matching hashes. This was not a full pixel hash.
* An independent N5 gzip/header/big-endian decoder matched 3,504 sampled proxy
  voxel values and 144 pyramid values. Maximum sampled world-coordinate error
  was ``2.27e-13`` µm. The original manifest remained unchanged.
* The imported correction sidecar and full-resolution Neuroglancer package
  had zero sampled coordinate discrepancy, preserved the raw files, and kept
  nominal optical and assumed timing qualifications. Here the imported
  corrections are zero because no registration links were accepted.
* The full-resolution strip viewer and the diagnostic fusion were visually
  inspected in XY, XZ, and YZ. This verified rendering; it did not establish
  accurate row or height registration.

The :download:`compact specimen qualification record
<../../../../test/tools/fixtures/bigstitcher_specimen_qualification_20261212.json>`
contains exact numbers, evidence hashes, and artifact paths relative to
``20261211-bdv-plus135-qualification-20261212``. It contains no image pixels.
The source raw acquisition remains in the sibling ``20261211`` directory.
The result supports the software's source-preserving export and display path;
physical optical calibration, reliable image correspondences, and improved
height overlap remain outstanding.

.. _slab_bdv_height_overlap_todo:

Outstanding acquisition overlap work
------------------------------------

The +135-degree geometry gives the current camera an approximately 380 µm
projected height footprint. The existing roughly 374–375 µm height steps leave
only about 5.57–6.57 µm of common content. This is substantially less evidence
for alignment than the approximately 114 µm row overlap.

Under this nominal geometry, projected height steps no larger than about
342 µm would provide 10% overlap, and steps no larger than about 304 µm would
provide 20%. These are planning estimates in specimen coordinates, not new
stage commands or permission to exceed the configured travel limits.

The remaining work is to physically calibrate the usable camera footprint and
orientation, compute the overlap of the complete transformed strip supports,
and expose gaps or thin overlap in the planner before acquisition. Include
cropping, padding, actual height positions, direction, and timing when checking
coverage. Until that is done, retain this limitation in registration reports;
do not describe the overlap issue or optical resolution as resolved by this
software workflow.

.. _BigStitcher documentation: https://imagej.net/plugins/bigstitcher/
.. _pairwise shift guide: https://imagej.net/plugins/bigstitcher/pairwise-shift
.. _image fusion guide: https://imagej.net/plugins/bigstitcher/fuse
.. _JPype installation instructions: https://jpype.readthedocs.io/en/latest/install.html
