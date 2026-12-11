.. _slab_optical_geometry_neuroglancer:

Optical geometry and Neuroglancer
========================================

The Continuous Slab popup separates the specimen reference from the optical
geometry. The reference locates the specimen relative to the stage. Optical
geometry describes where camera pixels sample that specimen. Neither the
geometry editor nor the viewer moves a stage or enables illumination.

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

A nominal 45-degree preset is an authoring aid, not a measurement. Establish
camera orientation and scale using identifiable landmarks or beads and known
stage displacements. Verify forward and reverse scans against the same specimen
coordinates. Imported or nominal values must not be described as measured.

The compiled geometry retains the existing stage-axis mapping, specimen
reference, and limits. Physical previews still obtain applicable absolute stage
limits from the instrument configuration. No second editable travel policy is
introduced by the optical editor.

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

Save and open a viewer
----------------------

Select :guilabel:`Save Neuroglancer visualization` before previewing the scan.
After a successful acquisition and verified cleanup, the model worker writes
an optional package under :file:`visualization/neuroglancer/`. Viewer export
failure does not invalidate successfully saved image data; it is reported
separately and can be retried offline.

Use :guilabel:`Open Neuroglancer` to launch the saved acquisition in a browser.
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

The launcher serves verified completed strips through a read-only localhost
service. It does not initialize microscope devices. Keep that process running
while browsing. The initial implementation loads the public Neuroglancer client
and therefore needs network access to that client; image data are served locally.
Browser policy may require local-network access permission. A self-hosted client
can be used through the launcher options shown by ``--help``.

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

The exporter rejects incomplete acquisitions by default. Explicit completed-strip
subset viewing records omissions; missing regions must not silently appear as
valid black tissue. Conflicting attempts and unverified cleanup are not silently
accepted. Opening a viewer holds a source lease, so close it before resuming or
modifying that acquisition through another cooperating process.

Arbitrary oblique browsing can be slower than acquisition-order reads. The first
implementation provides bounded on-demand chunks, not a persistent multiscale
pyramid or registered/fused overlap volume. Full-resolution raw data and its
transforms remain available for later multiscale or reconstruction work.

The Neuroglancer matrix adapter explicitly handles source axis order, units,
crop translation, and voxel-center conventions. N5 and OME-Zarr conventions must
not be interchanged or have their half-voxel corrections applied twice. BDV XML
is not involved in this viewer workflow.

Software validation uses synthetic forward/reverse, multi-row, multi-height
acquisitions and checks saved pixels, per-strip transforms, server responses,
source identity, and failure handling. These tests do not qualify the optical
geometry of a physical microscope.
