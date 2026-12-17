.. _slab_optical_geometry_neuroglancer:

Optical geometry and Neuroglancer
========================================

The Continuous Slab popup separates the specimen reference from the optical
geometry. The reference locates the specimen relative to the stage. Optical
geometry describes where camera pixels sample that specimen. Neither the
geometry editor nor the viewer moves a stage or enables illumination.

For live sampling feedback, minimum-overlap interpretation, and the optional
BigStitcher project over the same acquired Zarr pixels, see
:ref:`slab_project_and_sampling`.

Set the geometry
----------------

#. Load the specimen calibration in :guilabel:`Calibration` and select the
   fast, slow, height, and optional focus axes.
#. Open :guilabel:`Optical geometry` and select the camera view to edit.
#. Keep imported vectors to preserve an existing calibration, or choose the
   angle editor to describe an oblique camera plane. Angles are measured in
   specimen coordinates from +X toward +Z in the XZ plane. Positive specimen Z
   is not automatically the physical upward direction or the Tiger Z sign.
#. Enter the specimen pixel sizes and explicitly choose the directions of
   increasing native camera row and column indices. A beam parallel to the
   camera's short axis does not establish whether increasing pixel rows point
   along or against its propagation.
#. Record the illumination and detection arm identities. Each detection view
   has its own geometry; editing one view does not silently change another.
#. Apply the geometry and regenerate :guilabel:`Preview`. Oblique geometry can
   change the required strip lengths, row count, height coverage, and overlap.

The angle editor describes a row vector in the XZ plane and a column vector
initially along +Y, with explicit signs and camera roll. The advanced vector
editor supports general three-dimensional orientations. Pixel scale is contained
in the vector magnitudes; it must not also be applied as an extra deskew factor.

A nominal angle is an authoring aid, not a measurement. Establish
camera orientation and scale using identifiable landmarks or beads and known
stage displacements. Verify forward and reverse scans against the same specimen
coordinates. Imported or nominal values must not be described as measured.

The compiled geometry retains the existing stage-axis mapping, specimen
reference, and limits. Physical previews still obtain applicable absolute stage
limits from the instrument configuration. No second editable travel policy is
introduced by the optical editor.

Acquire around the current stage position
--------------------------------------------

#. Stop acquisition and position the specimen at the intended volume center.
#. In :guilabel:`Calibration`, load the specimen calibration if necessary, check
   the fast, slow, height and optional focus axes, then click
   :guilabel:`Use current stage position`.
#. Check the reference coordinates shown below the axis selectors. The button
   reads fresh stage coordinates without moving the stage, updates the selected
   axes' specimen references, and preserves the optical geometry and axis mapping.
   It selects automatic height placement and clears explicit height and focus
   lists so the previous specimen's targets are not reused. Blank focus targets
   use the newly captured focus reference, when a focus axis is selected.
#. Set the specimen bounds for the desired volume. For a 2 × 2 × 2 mm volume
   centered at specimen zero, enter −1000 and +1000 µm for each coordinate's
   minimum and maximum. This centers the volume at the current imaging location
   when the calibrated view center is (0, 0, 0).
#. Generate :guilabel:`Preview` and review the absolute motor targets before
   acquiring. The previous preview cannot be reused after reference capture.

The captured reference is retained with the experiment settings; save the
experiment to reuse it in a later session. The source calibration JSON is not
overwritten. Reloading that JSON restores its original reference. Camera centers
and relative view offsets are preserved, so nonzero view centers still apply.

Keep optics when changing specimens
---------------------------------------

Save the instrument's optical document separately from each specimen reference.
The microscope configuration accepts a :code:`slab_optical_geometry` mapping
beside :code:`continuous_slab` under
:code:`configuration.microscopes.<microscope name>`. In
:file:`configuration.yaml`, the root is :code:`microscopes`, so the path starts
there. The value is the complete versioned document produced by
:guilabel:`Save optical JSON…`, including its views and qualification records;
it is not a filename and does not belong inside the hardware profile.

Without a microscope preset, the popup initially imports the loaded specimen's
camera vectors and center unchanged. These unedited imported optics follow any
later specimen calibration, including corrected vectors, view names, or image
shapes. Editing a view, loading optical JSON, or applying a microscope preset
makes that optical document independent of subsequent specimen changes. This
choice persists when the popup closes and reopens. Incompatible explicit optics
are reported rather than silently replaced.

To install a microscope preset:

#. Set and apply the intended optical geometry, then save its optical JSON.
#. Close **navigate** and make a dated backup of :file:`configuration.yaml`.
#. Copy the complete JSON document as the value of the microscope's
   :code:`slab_optical_geometry` key. JSON mappings are also valid YAML values.
#. Reopen **navigate**. A new slab setup uses that microscope's preset.
   Experiments with a snapshot associated with this microscope retain that
   explicit geometry. Older snapshots with no microscope association use the
   configured preset when one is available, preventing an old angle from
   silently replacing the instrument default. Choose
   :guilabel:`Load microscope preset` to restore the configured geometry for
   the selected view, then regenerate :guilabel:`Preview`.

The preset button uses the selected microscope's configuration, including its
angle, pixel signs, camera identity, and qualification. It does not impose
−45 degrees or infer camera polarity from the arm names. If no microscope
preset is configured, load optical JSON or enter the geometry explicitly.
Saving optical JSON exports a document; it does not silently rewrite the
microscope configuration.

Loading another specimen reference retains the current optical document while
using the new specimen's stage references, limits, and axis roles. A mismatched
view identity or camera shape blocks preview until corrected. Optical snapshots
are associated with their microscope so that changing instruments cannot silently
reuse another microscope's geometry. A saved acquisition remains frozen even if
the microscope preset changes later.

For the current left-illumination/right-detection microscope, visual comparison
selected a nominal +135-degree camera row, zero roll, and row/column signs of
+1. At 0.2337 µm per camera pixel this gives::

   camera row:    (-0.165250854763, 0, +0.165250854763) µm/pixel
   camera column: (0, +0.2337, 0) µm/pixel

Keep this selection marked :code:`nominal` until physical calibration supplies
measured orientation, scale, and evidence. It is a microscope-specific preset,
not a default for other microscopes. Recompute coverage and height overlap after
changing optics; old height lists may no longer cover the requested volume.

Trajectory and timing
---------------------

Each completed strip has a separate transform from saved
``(frame, camera row, camera column)`` coordinates to specimen XYZ micrometers.
The transform includes its signed encoder direction, first-frame origin, row and
height placement, optical pixel vectors, crop, and any supplied registration.
Native row-SYNC boundaries determine which frames belong to each strip.
Flyback and inter-height moves are not image planes. A whole snake raster must
not be interpreted as one affine stack.

The reconstruction model can also include trigger latency, exposure midpoint,
and linear rolling-row timing. An exact grouped-row timing correction cannot
be represented by one affine matrix. The viewer exporter rejects non-affine
profiles instead of silently substituting an affine. Synthetic timing comes
from the saved simulator configuration. Physical data without an explicit
reconstruction profile uses an explicitly labelled assumed-global timing model;
this is not an optical or camera-timing qualification.

.. _slab_neuroglancer_launch:

Save and open a viewer
----------------------

The :guilabel:`Save Neuroglancer visualization` option is enabled by default for
setups that have no saved preference. An explicit saved opt-out remains disabled.
After a successful acquisition and verified cleanup, the model worker writes
a package under :file:`visualization/neuroglancer/` when the option is enabled.
Cancelled, failed, or recovery-required acquisitions are not exported
automatically. Viewer export
failure does not invalidate successfully saved image data; it is reported
separately and can be retried offline.

Install the optional local viewer in the same Python environment as
**navigate**, using Python 3.10 or newer for the local client. From an installed
distribution, use::

   python -m pip install "navigate-micro[neuroglancer]"

From the source checkout, use::

   python -m pip install -e ".[neuroglancer]"

The extra selects a compatible viewer for the active Python version: the
Neuroglancer 2.40 series on Python 3.9, and 2.41.2 or later on Python 3.10 and
newer. Both supported paths are tested with the real local viewer client.

Use :guilabel:`Open Neuroglancer` to launch the saved acquisition in a browser.
Both the client application and image data are served locally. No external
Neuroglancer website or microscope hardware connection is needed. Automatic
export does not open a browser; open the viewer when ready to inspect the run.
Use :guilabel:`Stop viewer` to release the dataset when finished; closing only
the browser tab leaves the local service running. Exiting **navigate** also
stops the viewer it launched.
After installing this checkout, the equivalent standalone command is::

   navigate-slab-view /path/to/acquisition

From a source checkout, use::

   PYTHONPATH=src python -m navigate.model.slab_neuroglancer /path/to/acquisition

For an acquisition saved without the viewer option, add ``--export`` once.
Supply ``--profile /path/to/reconstruction-profile.json`` with ``--export`` to
use an acquisition-bound timing and registration profile. Existing viewer
packages are not silently overwritten. Stop a standalone launcher with
:kbd:`Ctrl+C`.

Large acquisitions may take time to verify before the browser opens. On systems
with SIGTERM, stopping the launcher during this preparation also releases its
dataset lease, just as stopping an active viewer does. Wait for
:guilabel:`Stop viewer` to confirm shutdown before resuming acquisition. Closing
the browser tab alone does not cancel preparation or release that lease.

The launcher serves verified completed strips through a read-only localhost
service. It does not initialize microscope devices. Keep that process running
while browsing. A missing optional viewer dependency produces an installation
message instead of silently opening an external website. Use
:code:`--viewer-url https://your-client.example` only when intentionally choosing
an already hosted client. Browser policy may then require local-network access
permission; image data still come from the local read-only service.

The package stores a portable source manifest and a viewer-state template.
The launcher resolves local paths into actual HTTP source URLs. An old browser
link can expire when the local service stops; reopening the acquisition creates
a fresh link. Moving the entire acquisition folder preserves its relative
source relationships. A state JSON file alone does not start a file server.
The package retains the optical document frozen at acquisition time, including
its qualification status. Later GUI edits do not change the saved transforms.
The launcher rejects mismatched source identities, altered transforms, and
qualification warnings that no longer match the acquisition.

Data integrity and performance
------------------------------

Acquisition uses indexed six-dimensional raw Zarr arrays. The viewer presents
one verified three-dimensional source per accepted strip through bounded reads,
without duplicating the full-resolution raw image data or changing raw metadata.
It preserves camera dtype and excludes padding and coverage crop from the
exposed source.

Strips from the same camera view and channel share one initial display contrast
range. The range combines bounded pixel samples across their rows and heights,
so identical stored intensities display identically in neighboring strips.
Different views and channels retain separate ranges. This prevents independent
automatic contrast from creating artificial brightness seams; it does not
normalize the data or fuse overlapping strips. To compare an overlap, toggle
the individual strip layers or use the same manual contrast range for each.

The exporter rejects incomplete acquisitions by default. Explicit completed-strip
subset viewing records omissions; missing regions must not silently appear as
valid black tissue. Conflicting attempts and unverified cleanup are not silently
accepted. Opening a viewer holds a source lease, so close it before resuming or
modifying that acquisition through another cooperating process.

Arbitrary oblique browsing can be slower than acquisition-order reads. The
ordinary viewer provides bounded on-demand chunks; it does not automatically
create a persistent multiscale pyramid or fused overlap volume. Full-resolution
raw data and its transforms remain available for offline reconstruction work.
For offline multiscale BDV/N5 export, BigStitcher registration and diagnostic
fusion, and imported per-strip corrections over these original pixels, use
:ref:`slab_bdv_bigstitcher_workflow`.

The Neuroglancer matrix adapter explicitly handles source axis order, units,
crop translation, and voxel-center conventions. N5 and OME-Zarr conventions must
not be interchanged or have their half-voxel corrections applied twice. BDV XML
is not needed for the ordinary viewer workflow. The optional registration
importer reads a separately saved BigStitcher XML and writes a bound correction
sidecar; the viewer validates that sidecar rather than directly loading the XML.

Software validation uses synthetic forward/reverse, multi-row, multi-height
acquisitions and checks saved pixels, per-strip transforms, server responses,
source identity, and failure handling. These tests do not qualify the optical
geometry of a physical microscope.

.. _slab_neuroglancer_synthetic_validation:

Reproduce the synthetic geometry check
------------------------------------------

The analytic test specimen contains a spatial intensity ramp, four bright beads,
and bars crossing strip boundaries. It is sampled in specimen XYZ coordinates
before passing through the simulated camera, normal acquisition coordinator,
and disk writer. No physical devices are opened or moved.

From the repository root, with the development environment active, run::

   PYTHONPATH=src python -m pytest -p no:cov -o addopts= \
       test/model/test_slab_neuroglancer_landmarks.py

To retain a fresh pair of acquisitions for browsing, run::

   PYTHONPATH=src python - <<'PY'
   from pathlib import Path
   from tempfile import mkdtemp
   from test.model.test_slab_neuroglancer_landmarks import create_landmark_run

   root = Path(mkdtemp(prefix="navigate-viewer-landmarks-"))
   for name, direction in (("forward", 1), ("reverse", -1)):
       acquisition = root / name
       create_landmark_run(acquisition, direction)
       print(acquisition)
   PY

Each printed directory has two spatial rows and two heights: four strips of
23 frames, with 32 camera rows and 48 columns per frame. Open each printed
directory with :command:`navigate-slab-view` or the source-checkout command
in :ref:`slab_neuroglancer_launch`. Stop one viewer before opening
the other through the Continuous Slab popup.

Set the Neuroglancer specimen coordinates to these slice positions. The listed
points are the bead centers in micrometers; coarse sampling can place a brightest
voxel slightly away from the mathematical center.

.. list-table:: Expected bead positions in orthogonal slices
   :header-rows: 1
   :widths: 20 25 55

   * - Slice
     - Fixed coordinate (µm)
     - Bead centers in the displayed plane (µm)
   * - XY
     - Z = −7
     - (X, Y) = (−4, −16), (+4, +16)
   * - XY
     - Z = +7
     - (X, Y) = (+4, −16), (−4, +16)
   * - XZ
     - Y = −16
     - (X, Z) = (−4, −7), (+4, +7)
   * - XZ
     - Y = +16
     - (X, Z) = (+4, −7), (−4, +7)

All four beads have the same specimen coordinates in forward and reverse scans.
No single ordinary XY or XZ slice contains all four non-coplanar centers. At
Y = 0 the row fields overlap; the crossing bars, rather than the beads, reveal
whether that overlap is positioned consistently.

The expected geometry is deliberately asymmetric:

* One camera-row increment adds approximately (+0.707107, 0, −0.707107) µm
  to specimen XYZ. Therefore the oblique strip edges in XZ have slope
  ``ΔX/ΔZ = −1`` in both scan directions.
* One frame increment adds (+2, 0, 0) µm in the forward acquisition and
  (−2, 0, 0) µm in reverse. Reversing the scan must not reverse the camera-row
  shear or exchange the spatial rows and heights.
* Adjacent row origins differ by (0, 32, 0) µm. Adjacent height origins differ
  by approximately (0, 0, 13.372583) µm.

The tests compare every saved pixel and every exported voxel-center coordinate
against an independent analytic formula. They also locate bead peaks in the
saved pixels and require both the absolute position error and the forward/reverse
peak difference to remain below 1.5 µm, appropriate to the 2 µm frame pitch and
1 µm camera pixels. Numeric agreement is separate from a browser rendering check.

On 2026-12-11, both fixtures were also rendered in the official Neuroglancer
2.41.2 client served locally. Forward inspection included XZ at Y = −16 and
XY at Z = −7; reverse inspection included XZ at Y = −16 and Y = +16. The
beads occupied the expected specimen positions, and the oblique strip edges
retained the same shear direction. Across the saved arrays, bead localization
errors were at most 0.902 µm and the forward/reverse peak difference was
0.985 µm. These observations do not establish the optical calibration of a
real instrument.

A separate read-only check of the 2026-12-11 physical acquisition rendered
recorded tissue from its eight completed strips (two rows at four heights,
9,608 frames). The two strips at the last planned height were empty after an
``Unconfirmed X busy response: ':A'`` failure and were explicitly omitted.
The package retained its incomplete-coverage and assumed-timing warnings.
Its frozen camera basis was orthogonal and unqualified; this check verified
image delivery and faithful placement under that saved basis, not a physical
45-degree reconstruction. No raw images or acquisition metadata were changed.

Full-resolution overview browsing of that acquisition approached the client's
default 1 GB GPU cache limit. If an overview remains partially drawn, choose a
single slice layout, hide unneeded strip layers, or zoom in. In
:guilabel:`Settings`, :guilabel:`Show chunk statistics` distinguishes pending
or failed requests from loaded chunks. A loaded dark region is different from
an unloaded region. Overlaps are not fused: the opaque foreground strip may
cover signal in another strip. Multiscale overview generation and overlap
fusion remain separate work. The separate derived-optics workflow below can
change the camera geometry used to view an older acquisition.

.. _slab_neuroglancer_missing_optics:

Viewing older data without the correct optical geometry
------------------------------------------------------------

A successful image display does not establish a correct shear. Check the saved
calibration vectors and optical qualification status before interpreting a
physical acquisition. An acquisition made with an aligned or otherwise
unqualified camera basis retains that basis in its frozen plan, even if the
microscope actually used oblique detection. Entering 45 degrees in the GUI
afterward changes future plans; it does not rewrite the saved acquisition.

A single global registration is not a general repair for this error across
multiple heights. It would transform the camera vectors and the stage's row and
height displacements together, even though only the camera sampling basis was
wrong. Use a separate derived-optics reconstruction to replace the camera row
and column vectors independently within each recorded strip.

.. _slab_neuroglancer_derived_optics:

Create a separate optical reconstruction
--------------------------------------------

This workflow writes a named package under
:file:`reconstructions/<reconstruction-name>/` inside the acquisition folder.
It leaves the original :file:`visualization/neuroglancer/` package and frozen
acquisition metadata intact. The new package records its source acquisition
identity, separate optical assumptions, timing profile, and omitted strips.
Existing output names are not overwritten.

The reconstruction is an affine view of the raw pixels: Neuroglancer applies
the transform while drawing. It does not create a resampled Cartesian image
volume, copy the full pixel array, or fuse overlaps. Keep the reconstruction
inside its acquisition folder when moving the dataset; it still reads those raw
images. Neither export nor viewing initializes microscope devices.

For each strip, the reconstruction retains the recorded origin, fast direction,
encoder spacing, frame count, stage row and height positions, speed, valid-frame
interval, and image crop. It replaces only the camera pixel vectors. Camera
centers and image dimensions must match the source. The launcher recomputes the
derived transforms from the verified acquisition and separate optical document,
instead of trusting edited matrices in a viewer-state file. The ordinary viewer
export continues to reject changes to the frozen optical geometry.

Prepare a separate versioned optical JSON document for the acquisition's views.
Use measured geometry when available. For a nominal geometry, keep its
qualification status :code:`nominal` and state which angle and camera signs are
assumptions. The earlier 2026-12-11 left-illumination/right-detection example used a camera
row at −45 degrees from specimen +X toward +Z, zero camera roll, and explicit
row and column signs of +1. This choice does not establish the physical camera
polarity from the arm labels. At 0.2337 µm pixels, the nominal vectors are::

   camera row:    (+0.165250854763, 0, -0.165250854763) µm/pixel
   camera column: (0, +0.2337, 0) µm/pixel

After saving the optical document, create and launch a named reconstruction::

   PYTHONPATH=src python -m navigate.model.slab_neuroglancer \
       /path/to/acquisition --export \
       --derive-optics /path/to/nominal45-optics.json \
       --reconstruction-name nominal45-20261211 --skip-incomplete

Omit :code:`--skip-incomplete` to require a complete acquisition. Include it only
when intentionally viewing the verified completed subset; missing strips remain
explicitly listed. Add :code:`--profile /path/to/reconstruction-profile.json`
for an acquisition-bound timing and saved-image orientation profile. Its
registration matrix must be identity: this camera-basis-only workflow rejects
an additional global registration that would move the recorded stage placement.
Without a physical timing profile, the geometric preview retains the assumed
global exposure timing and zero-latency warnings described in
:ref:`slab_neuroglancer_launch`.

To create the package without starting a viewer, use the Python interface::

   PYTHONPATH=src python - <<'PY'
   import json
   from pathlib import Path
   from navigate.model.slab_neuroglancer import export_optical_reconstruction

   source = Path("/path/to/acquisition")
   optics = json.loads(Path("/path/to/nominal45-optics.json").read_text())
   package = export_optical_reconstruction(
       source,
       "nominal45-20261211",
       optics,
       incomplete_policy="skip",
   )
   print(package)
   PY

Reopen that package by passing its directory, rather than the acquisition root::

   PYTHONPATH=src python -m navigate.model.slab_neuroglancer \
       /path/to/acquisition/reconstructions/nominal45-20261211

The launcher normally serves the Neuroglancer client locally. Use
:code:`--no-browser` to print the viewer link without opening a browser, or
:code:`--viewer-url http://localhost:PORT` for an already running, self-hosted
client. The source service remains read-only and local. Stop it with
:kbd:`Ctrl+C` when finished to release the acquisition lease.

Interpret changed coverage carefully
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Replacing the camera geometry changes the reconstructed footprint, not the
physical trajectory that was acquired. It cannot recover missing planes or
make a previously chosen height spacing appropriate for the new geometry.

For the 2026-12-11 acquisition, the eight completed strips contain 9,608 frames
at two rows and four heights. Their absolute height targets remain −35499,
−35125, −34750, and −34375 µm, with increments of 374, 375, and 375 µm.
The two empty strips at the last planned height are omitted. With the nominal
45-degree row vector, 2304 camera rows span approximately 380.573 µm between
their outer pixel centers in specimen Z. Adjacent heights therefore overlap by
only about 5.6–6.6 µm under these assumptions. The wider overlap implied by the
old orthogonal camera basis must not be retained as a coverage claim.

Check identifiable structures in individual strips and their overlaps before
using a nominal reconstruction for measurements. Successful rendering verifies
the software's application of the chosen geometry; it does not turn assumed
camera orientation, timing, or registration into measured calibration.

.. _slab_neuroglancer_nominal45_qualification:

2026-12-11 nominal reconstruction check
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The physical acquisition received a separate
:file:`20261211/reconstructions/nominal45-20261211/` package using the nominal
vectors above. It contains eight completed strips and explicitly omits the two
empty strips at the last planned height. Its approximately 100 KB of derived
metadata references the original pixels; no image resampling or overlap fusion
was performed.

In the official Neuroglancer 2.41.2 client served locally, an XZ view at
specimen Y = −421 µm and Z = −691 µm rendered the first strip with the expected
45-degree shear. The second row also rendered tissue at Y = +421 µm and
Z = −691 µm. The last acquired strip rendered its near-background signal at
Y = +421 µm and Z = +433 µm. No browser errors were observed during these checks.
The four acquired heights' oblique bounding boxes retained their recorded height
offsets. An independent transform check found image-center
positions differed from the original viewer by at most 2.84 × 10⁻¹⁴ µm,
consistent with floating-point rounding rather than a translated trajectory.

Before/after checks preserved all 28,925 existing file-stat records and 100
metadata SHA256 hashes. This is not a full checksum of the 169 GiB raw image
payload. The derived view remains labelled nominal: increasing camera row is
assumed to point toward +specimen X and −specimen Z, and increasing camera column
is assumed to point toward +specimen Y. This rendering check does not measure
those polarities or correct unmeasured rolling-row timing.

The package's :file:`verification/` directory retains the browser screenshots,
pre-reconstruction source baseline, and comparison results separately from the
viewer metadata. This audit evidence does not contain another raw image volume.
