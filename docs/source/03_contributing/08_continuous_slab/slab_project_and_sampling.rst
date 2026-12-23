.. _slab_project_and_sampling:

Slab sampling, overlap, and BigStitcher projects
================================================

Continuous Slab keeps acquired pixels separate from their visualization and
registration descriptions. A BigStitcher project can reference the original
indexed Zarr arrays with relative paths. Creating that project does not copy,
compress, downsample, deskew, or fuse the images.

Understand the sampling feedback
---------------------------------

The popup reports camera row and column sampling, requested and realized scan
pitch, and spacing perpendicular to each selected detection plane. Realized
pitch includes encoder-divider rounding. A native oblique image stack is a
sheared sampling grid, so these values are not three orthogonal output voxel
sizes.

For the current nominal +135-degree example, camera sampling of 0.2337 µm/pixel
and mechanical scan pitch of 1.4 µm give approximately 0.98995 µm between
detection planes. These values describe the selected geometry; they do not
measure the optical angle or qualify camera timing.

Geometry-only feedback does not access the devices. Regenerate
:guilabel:`Preview` after editing optics, sampling, roles, or volume settings.
Preview freezes the geometry used for acquisition. Changing a reconstruction
output voxel size afterward does not change the physical overlap acquired.

Interpret minimum overlap
--------------------------

:guilabel:`Minimum row overlap (%)` and
:guilabel:`Minimum height overlap (%)` specify lower bounds on the guaranteed
usable projected field. Automatic placement may achieve more overlap to cover
the requested volume with an integer number of rows or heights.

The planner intersects the selected views' usable projected fields and uses a
conservative common rectangle. It does not infer true coverage from intersecting
axis-aligned bounding boxes. Coverage uses retained camera pixel-cell edges;
padding frames are not counted as retained scan coverage.

* In automatic height mode, Preview chooses enough heights to satisfy coverage
  and minimum overlap while enforcing the applicable travel limits.
* In list mode, the entered absolute coordinates remain unchanged. Preview
  rejects a list with inadequate coverage or overlap.
* In range mode, the entered start, end, and step produce an explicit list.
  Each spatial interval is checked, including a possibly shorter final interval.
* With only one row or height, there is no adjacent pair to evaluate.

Feedback reports the projected usable extent, maximum allowed separation,
actual planned separation, and resulting overlap in micrometers and percent.
These are planned values, not stage-readback measurements or image-registration
quality scores. Multiple views may individually have more coverage than the
reported common guaranteed field.

Why the December 11 overlap changed
-------------------------------------

The December 11 acquisition froze an earlier axis-aligned optical geometry.
Applying +135 degrees later was a separate reconstruction: it intentionally
preserved acquired pixels and stage positions. For a 374 µm height separation:

.. list-table:: Geometry changes the predicted coverage of preserved positions
   :header-rows: 1
   :widths: 40 30 30

   * - Optical geometry
     - Projected usable height
     - Predicted overlap
   * - Original axis-aligned geometry
     - 538.445 µm
     - 164.445 µm (30.54%)
   * - Nominal +135 degrees
     - 380.738 µm
     - 6.738 µm (1.77%)

With the latter geometry, 10% overlap requires a separation no greater than
342.664 µm. The existing planner rejects the old 374/375 µm height steps when
the +135-degree optical document is compiled before planning. The detailed
diagnostic now explains that rejection. These retrospective numbers are not
instructions to move the stage to any historical coordinate.

The slightly different 6.57 µm overlap reported in earlier reconstruction
analysis used outer pixel centers rather than pixel-cell edges. Do not mix
these conventions when comparing percentages. Neither measure establishes
registration accuracy; image-based qualification remains separate.

Create a project after acquisition
------------------------------------

#. In the popup's :guilabel:`Data` tab, select
   :guilabel:`Create BigStitcher project` if desired. The default is off.
#. The checkbox is retained when the popup closes, including when another
   acquisition field is temporarily invalid. It is included in saved experiments
   and normal application-exit settings. It does not require Preview or Acquire
   merely to save the preference.
#. Preview and acquire normally. The frozen acquisition settings determine
   whether that run creates a project; later popup edits cannot change an active
   run's snapshot.
#. After all frames are saved and hardware cleanup succeeds, **navigate** writes
   the project metadata on its existing worker. The final acquisition status
   reports the project location or an independent project-creation error.
#. Open the generated :file:`dataset.xml` in BigStitcher. Keep the complete raw
   acquisition and the project together: the XML references those original Zarr
   pixels rather than containing an independent image copy.

The default project is :file:`visualization/bigstitcher/dataset.xml` inside
the acquisition. It contains small compatibility groups referring to the
original six-dimensional arrays. If absent, a Zarr-v2 :file:`.zgroup` marker is
also added at the acquisition root. Existing image chunks, array metadata,
frame records, and the source manifest are not rewritten. These groups are a
tested Fiji loader bridge, not a claim that the original six-dimensional
storage has become a standards-compliant OME-Zarr image.

Project publication is optional. A metadata-creation failure does not invalidate
a successful acquisition or require NI hardware recovery. Failed, cancelled,
or cleanup-incomplete acquisitions do not automatically publish a project.

The acquisition remains a single-resolution source. Building viewing pyramids,
rechunking, registration, and fusion can be performed later on another machine
or a cluster. The existing offline N5/HDF5 exporter remains available for an
explicitly requested independent image copy; see
:ref:`slab_bdv_bigstitcher_workflow`.

Creation verifies the saved manifest, frame records, checkpoints, and chunk
structure before publishing the project. It does not read image values for
conversion, but this verification still scales with the number of acquired
frames. Raw Neuroglancer publication and BigStitcher publication currently
verify the source separately. A raw viewer holding the source lease must close
before a separate project-creation command can run.

The existing correction-import command described in the N5/HDF5 workflow does
not yet accept this split-Zarr project's :file:`project.json` schema. Fiji can
save its project transforms, but importing those corrections back into a
Neuroglancer reconstruction is separate integration work. Creating the project
does not establish successful image-based alignment.

Keep metadata portable
-----------------------

Project descriptions retain source identities, selected completed attempts,
camera dimensions, optical vectors, stage placement, frame direction, and timing
provenance. Nominal optics and assumed timing remain labeled as such. The project
uses the saved acquisition geometry, never a mutable current microscope preset.

Move or copy the complete acquisition tree so relative references remain valid.
The native writer also retains validity and per-frame records; uncommitted or
failed attempts must not be imported as if they were acquired image tiles.

The installed Fiji loader must support the project's indexed Zarr mapping.
For compressed acquisitions, Fiji also needs the N5 Blosc plugin and native
Blosc library. The Python launcher looks in the platform library directory
under :file:`Fiji/lib`. If a loader reports a Blosc error, confirm that both
components are installed before attempting registration. Fiji reads the
original compressed pixels directly. Its loader does not use the separate
**navigate** frame checksums.
The tested stack uses BigStitcher 3.0.8 and multiview-reconstruction 9.0.11.
A format name alone does not guarantee that an arbitrary multidimensional Zarr
layout is interpreted correctly.

Create a project from an existing acquisition
----------------------------------------------

Close any raw-source Neuroglancer viewer first so its exclusive read lease is
released. The commands below do not initialize microscope devices. Run them
in the **navigate** Python environment, with :code:`PYTHONPATH=src` when using
a source checkout:

.. code-block:: bash

   python -m navigate.model.slab_bdv_project /data/slab-run

The default uses the frozen acquired geometry. For a historical reconstruction
with an explicit optical replacement and timing profile:

.. code-block:: bash

   python -m navigate.model.slab_bdv_project /data/slab-run \
       --output /data/slab-run/visualization/bigstitcher-derived \
       --profile /data/analysis/profile.json \
       --derive-optics /data/analysis/optics-plus135.json \
       --sweeps 0 1 2 3

The output must be a new directory within the acquisition. Add
:code:`--skip-incomplete` only when intentionally selecting verified completed
strips from an incomplete acquisition. Missing and excluded strips remain
identified separately. Derived optics retain the original stage positions and
must be evaluated for changed physical overlap.

Fiji saved-project compatibility
----------------------------------

The tested multiview-reconstruction 9.0.11 loader has a save/reload mismatch:
it saves Zarr loader version 3.1 but only reads the extra dimension selections
for version 3.0. **navigate** creates version 3.0 projects, which load correctly.
After saving an edited project in that Fiji version, create a compatible copy:

.. code-block:: bash

   python -m navigate.model.slab_bdv_project \
       --normalize-xml /data/slab-run/visualization/bigstitcher/registered.xml

Open the resulting :file:`registered-compatible.xml`. The helper preserves
registration transforms and crop selections, retains the resolved image
references, and does not overwrite the input XML. Use it before sharing a
project saved with the affected Fiji version. The corrected upstream loader
accepts the selections without this workaround. Installed Fiji files are not
patched by project creation.

The helper accepts native Windows paths and file URIs, including UNC network
shares. It retains relative references where possible. If Fiji saved the XML
on a different drive or share from its original project, those references must
remain absolute file URIs. This preserves their targets but does not make that
cross-drive arrangement portable; keep the complete acquisition and its
original relative project together when sharing it.

Qualification performed December 12, 2026
------------------------------------------

The metadata-only path was checked using the installed Fiji loaders, in addition
to Python unit tests:

* Forward and reverse nominal +135-degree synthetic acquisitions, each with
  three rows, three heights, and two channels: 18 tile setups per acquisition.
  The inputs included nonzero position/channel indices, frame padding, and
  unusable camera borders.
* Each synthetic project was loaded directly, saved through Fiji, normalized,
  reloaded, then moved with its acquisition to a directory containing spaces.
  Original and saved/normalized XMLs were both checked after relocation.
  All 2,304 sampled pixel comparisons were exact; loaded affine matrices
  matched the project matrices with zero numerical difference.
* Four completed strips from the December 11 acquisition were checked with
  the separately specified nominal +135-degree optics and saved timing profile.
  Direct and saved/normalized projects passed all 128 sampled pixel comparisons
  and affine checks. This is loader/placement verification, not successful
  image-based registration or a full pixel-integrity hash.
* Real Tk Preview and Acquire controls completed forward and reverse synthetic
  two-row, two-height disk acquisitions through one popup/service instance.
  Both projects contained four tile setups, and the second scan required no
  application restart.

The four-strip project took 1.564 seconds to create with a warm filesystem cache
and contained 45,746 bytes in 16 metadata files, before Fiji round-trip files.
All 28,954 pre-existing source files retained their size, modification time, and
inode. All 19,344 pre-existing files smaller than 2 MiB also retained their
SHA256 hashes. Large pixel chunks were not fully hashed in this check.

The reproducible Fiji loader check is
:file:`test/tools/fixtures/qualify_slab_bdv_project.py`. It requires JPype and an
installed Fiji containing the relevant loaders. Use ``--relocate`` only for
small synthetic acquisitions; it intentionally copies that test fixture and
enforces a 100 MiB bound. Normal project creation never copies source pixels.
