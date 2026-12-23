.. _continuous_slab_reconstruction:

Continuous Slab: reconstruction and export
==========================================

**navigate** can reconstruct completed Continuous Slab sweeps after acquisition,
or export their original values with calibrated BigDataViewer (BDV) placement.
Each exported volume retains its view, channel, slow-axis row, physical height,
sweep, and attempt identity. The exporter keeps overlapping volumes separate.
The optional :ref:`slab_bdv_bigstitcher_workflow` adds offline image registration,
diagnostic fusion, and a return path to the original pixels in Neuroglancer.

This is an offline developer workflow. Run it in the **navigate** Python
environment, outside the acquisition worker and the Tk interface thread. The
desktop acquisition path still saves native raw attempts; it does not invoke
reconstruction automatically. Start with the synthetic acquisition described in
:doc:`Continuous Slab software commissioning <continuous_slab_acquisition>`.

Choose an output
----------------

* **Reconstructed Zarr:** one Cartesian image group per accepted sweep, with
  OME Next-Generation File Format (NGFF) 0.4 scale and translation metadata.
* **Reconstructed BDV:** the same Cartesian sampling, with one BDV setup per
  accepted sweep and a shared XML/HDF5 dataset.
* **Raw BDV:** the retained raw pixels, cropped to the declared valid region,
  with a complete affine placement. Pixel values and dtype are preserved; no
  resampling or intensity conversion is applied.
* **BDV N5:** either raw affine-placed pixels or reconstructed Cartesian pixels,
  with one N5 setup per accepted sweep and a shared ``dataset.xml`` entry point.
  Use ``--format n5`` with either mode. N5 and HDF5 exports use lossless gzip
  compression; the raw acquisition remains unchanged.

For a segmented scan, reconstruction and paired fusion read adjacent
segments of the same row, height, channel and view as one continuous
strip. This allows interpolation across segment boundaries. A missing
or excluded segment breaks the strip. Paired fusion requires the same
registration correction across each joined strip. Reconstructed volume
metadata lists the contributing ``segment_sweep_indices``. Raw exports
keep the original segments separate.

Outputs default to one resolution level. BDV HDF5 and N5 can include pyramids
using ``--resolutions-xyz``; OME-Zarr remains single-resolution. The exporter
itself does not fuse images. BDV supports native ``uint8``, ``uint16`` and
``float32`` in its typed HDF5 profile; unsupported source dtypes are rejected.
Reconstructed linear
interpolation produces ``float32``. Nearest-neighbor interpolation preserves
the input dtype, subject to the chosen output format's supported types.

Prepare a source and a profile
------------------------------

1. Finish acquisition and release its output directory. The reader takes the
   same exclusive ``.slab-owner`` lease used by acquisition and resume. An
   existing owner, interrupted attempt, unresolved cleanup, inconsistent
   checkpoint, damaged metadata, or ambiguous complete attempts blocks export.
2. Choose a new output directory, separate from the source and its parents or
   children. Existing output directories are never overwritten or resumed.
3. Keep the source manifest, journal, attempt directories, and raw frame records
   together. Export verifies metadata hashes, identities, validity, and chunk
   layout. **navigate** verifies each decoded compressed frame against its
   recorded CRC-32 checksum on use. Uncompressed acquisitions have no pixel
   checksums.
4. Supply a reconstruction profile for the exact source. Its
   ``source_manifest_identity`` is ``payload.identity_hash`` in
   ``slab_manifest.json``, not the outer document's ``sha256``. Provide exactly
   one binding for every planned view/channel pair, including pairs omitted by
   an explicit partial-source export.
5. Select an output spacing in specimen X/Y/Z micrometers for reconstructed
   output. This is independent of the stage-axis names and raw array order.

A confirmed synthetic acquisition can omit the profile: its recorded simulator
exposure and row interval supply explicit synthetic timing. Physical camera
timing is never inferred from the model name or a nominal frame rate. Manifests
without that confirmed simulator context also require a profile.

Simultaneous-camera acquisitions additionally record ``synthetic_view_configs``
with exposure and row timing for every selected view. Automatic reconstruction
uses those per-view settings; it rejects missing or incomplete grouped timing
rather than applying one camera's timing to another. Each group's camera sweeps
remain separate exported volumes, with their common motion and separate optical
geometry preserved. Reverse serpentine passes use their saved signed trajectory.

The following JSON shows the complete profile structure. The all-zero identity,
``left``/``green`` labels, timing values, and identity registration are examples;
replace them using the source and calibration evidence. They are not measured
Quest settings. Save the edited result as ``profile.json``.

.. code-block:: json

   {
     "schema_version": 1,
     "profile_id": "example-calibration-v1",
     "source_manifest_identity": "0000000000000000000000000000000000000000000000000000000000000000",
     "bindings": [
       {
         "view_id": "left",
         "channel_id": "green",
         "calibration": {
           "schema_version": 1,
           "timing": {
             "schema_version": 1,
             "exposure_ns": 800000,
             "trigger_latency_ns": 0,
             "row_interval_ns": 1000,
             "row_model": "linear",
             "row_group_size": 1,
             "row_direction": 1,
             "illumination_start_ns": null,
             "illumination_duration_ns": null,
             "illumination_reference": "row_exposure_start",
             "provenance": "assumed",
             "evidence_reference": null
           },
           "flip_rows": false,
           "flip_columns": false,
           "registration_xyz": [
             [1, 0, 0, 0],
             [0, 1, 0, 0],
             [0, 0, 1, 0],
             [0, 0, 0, 1]
           ],
           "registration_id": null,
           "motion_quality": "planned_constant_velocity"
         }
       }
     ]
   }

Use ``provenance: "measured"`` only with an ``evidence_reference`` identifying
the timing measurement. That label describes timing provenance; it does not
turn commanded constant velocity into measured specimen motion. Sweeps marked
``motion_quality: "non_affine"`` are rejected by this implementation and require
a separate measured-trajectory reconstruction.

Define timing and image orientation
-----------------------------------

Timing values are integer nanoseconds. ``trigger_latency_ns`` measures delay
from the planned frame-trigger position to the first read-out row's exposure
start. The effective sampling time adds the row delay and the exposure midpoint.
``row_direction: 1`` starts at native sensor row zero; ``-1`` starts at the last
native row. Either direction has zero row delay at its first read-out row.

``row_model`` selects the row-delay convention:

* ``global`` uses no row delay and requires ``row_interval_ns: 0``.
* ``linear`` advances each sensor row by ``row_interval_ns``. With constant
  velocity, optical geometry and rolling-shutter correction form one affine.
* ``grouped`` assigns one start time to each group of rows. For paired rows,
  use ``row_group_size: 2`` and specify the interval between successive pairs.
  The model is exact at integer row centers and linearly interpolates timing
  between adjacent row centers. It is not one global affine.

Exact grouped timing requires reconstructed Zarr or reconstructed BDV. Raw BDV
rejects it; it does not silently substitute an average row interval. Preserve
the grouped model when that is what the camera measurements establish.

Optional ``illumination_start_ns`` and ``illumination_duration_ns`` must be
provided together and fit inside every row's exposure. They describe the same
uniform illumination interval relative to **each row's own exposure start**;
the effective sampling point then uses that interval's midpoint. They do not
describe one global laser pulse intersecting rolling exposures differently, nor
the integrated effect of repeated pulses. Those cases need a different timing
model and must not be entered as if they were uniform row-relative windows.

The saved raw array is ordered ``(frame, saved_row, saved_column)``. A frame
index follows the fast sweep; it is not automatically physical vertical Z.
``flip_rows`` and ``flip_columns`` describe flips already applied before saving.
The transform recovers native sensor coordinates for timing and optics, includes
the signed fast direction, slow row and height, then applies
``registration_xyz`` last in specimen micrometers. Supply that 4 by 4 matrix
from an existing calibration; the exporter does not solve for it.

Raw BDV crop offsets are composed once after this saved-coordinate model.
The XML addresses voxels as column/row/plane, while HDF5 cells are stored as
plane/row/column. Only the affine's input columns change order. Specimen X/Y/Z
is not swapped, and descriptive voxel sizes do not add another scale transform.
Reconstructed arrays instead use physical specimen Z/Y/X storage order, with
all coordinates referring to voxel centers.

Run an export
-------------

Open a terminal with the **navigate** environment active. From a source checkout,
ensure that checkout's ``src`` directory is on ``PYTHONPATH``. Each command below
is a single line; replace the example folders and profile filename.

Inspect available options:

.. code-block:: text

   python -m navigate.model.slab_export --help

Reconstruct a confirmed synthetic source on a one-micrometer Cartesian grid:

.. code-block:: text

   python -m navigate.model.slab_export "synthetic-slab" "synthetic-corrected" --format zarr --mode reconstructed --spacing-xyz 1 1 1

Reconstruct using an explicit source-bound profile:

.. code-block:: text

   python -m navigate.model.slab_export "raw-slab" "corrected-zarr" --profile "profile.json" --format zarr --mode reconstructed --spacing-xyz 1 1 1 --memory-mib 128 --max-output-gib 1024

Create a BDV dataset containing corrected Cartesian images:

.. code-block:: text

   python -m navigate.model.slab_export "raw-slab" "corrected-bdv" --profile "profile.json" --format bdv --mode reconstructed --spacing-xyz 1 1 1

Create the equivalent corrected N5 dataset for BigDataViewer or BigStitcher:

.. code-block:: text

   python -m navigate.model.slab_export "raw-slab" "corrected-n5" --profile "profile.json" --format n5 --mode reconstructed --spacing-xyz 1 1 1

Open ``corrected-n5/dataset.xml`` in BigStitcher. Keep it beside ``data.n5``
and ``export_manifest.json``. The XML contains each setup's complete spatial
transform, channel, view, row and height identity. N5 chunks use XYZ dimensions
on disk; Python arrays use ZYX. The exporter handles that conversion once.
Incomplete exports retain ``data.n5.partial`` and a failure/cancellation state
without publishing an XML entry point.

Neuroglancer reads N5 and OME-Zarr data directly; it does not use the BDV XML
registrations. For OME-Zarr, load each exported ``sweep-*.zarr`` image group,
whose NGFF metadata carries its Cartesian scale and translation. For N5, load
each ``data.n5/setupN/timepoint0/s0`` array and use its complete
``neuroglancer_source_transform`` object from ``export_manifest.json`` as the
layer source's ``transform``. It explicitly sets both input and output X/Y/Z
dimension scales to one micrometer; otherwise Neuroglancer's default N5
nanometer units can silently shrink the data by a factor of 1,000. The
matrix includes the half-voxel shift between BDV's integer voxel centers and
Neuroglancer's direct N5 voxel-corner convention, including reverse axes and
shear. Do not apply that shift again to OME-Zarr: its loader handles it.
Loading N5 pixels alone does not apply the XML's placement, shear
or reverse-scan direction. Serve the data through a compatible HTTP server
when using a browser viewer. See the official
`Neuroglancer Zarr <https://neuroglancer-docs.web.app/datasource/zarr/>`_ and
`N5 <https://neuroglancer-docs.web.app/datasource/n5/>`_ format documentation.

Neither viewer automatically applies Navigate's separate validity arrays.
Keep those masks and the export provenance for quantitative analysis. Large
full-resolution volumes may be slow to browse at a single level. See
:ref:`slab_bdv_bigstitcher_workflow` for multiscale N5 export, explicit optical
reinterpretation, selected sweeps, and bounded registration proxies.

Preserve raw values in a calibrated BDV dataset, using a profile whose exact
timing model is affine:

.. code-block:: text

   python -m navigate.model.slab_export "raw-slab" "raw-bdv" --profile "affine-profile.json" --format bdv --mode raw

The default is to reject incomplete source coverage. Add ``--incomplete skip``
only when a collection of complete sweeps is useful. Missing, failed, or
incomplete sweeps are omitted, never filled in as observed data; skipped sweep
identities and original attempts remain in provenance. Corrupt metadata and
unresolved cleanup still block this option.

Read completion and validity
----------------------------

The command prints a JSON result. ``status: "complete"`` means the requested
output and all planned source coverage completed. ``partial`` means the chosen
complete sweeps exported, but source coverage is missing. ``cancelled`` and
``failed`` retain partial output for inspection. The command exits with zero
for complete or intentionally partial exports, 130 for cancellation, and one
for failure; inspect the JSON when full slab coverage is required.

Zarr outputs contain a separate ``sweep-NNNNNN.zarr`` for each accepted sweep.
Inside each group, ``0`` contains pixels and ``valid`` contains their boolean
validity mask. ``multiscales`` describes the Cartesian image in NGFF 0.4, and
the ``navigate`` attributes retain its source transform and completion flag.
``reconstruction_plan.json`` and ``reconstruction_result.json`` record the
processing plan and output status for the export directory. Individual group
completion flags do not supersede that overall result. A missing result after
a checkpoint failure does not establish successful completion.

BDV outputs contain ``data.h5``, ``dataset.xml`` and ``export_manifest.json``.
The manifest contains the source-bound reconstruction plan, original identities,
full transforms, data paths, and per-setup completion. The XML is published only
after all selected image data and required metadata complete. An interrupted
export retains its sidecar and partial HDF5 file, or an unpublished final HDF5
file if cancellation occurred late. Do not infer completion from a large HDF5
file alone. The BDV ``export_manifest.json`` is the authoritative output-status
record; its source context separately records whether slab coverage is complete.

The BDV validity arrays are stored at ``navigate/validity/sXX``. They are an
explicit **navigate** extension; the standard BDV image loader does not apply
these masks automatically. Likewise, the Zarr ``valid`` array is not an NGFF
segmentation label or an automatically applied display mask.

Reconstructed voxels outside the retained source region, or lacking valid
interpolation support, remain invalid. Linear interpolation fills them with
NaN; nearest-neighbor interpolation fills them with zero. Always use the mask
for measurement: a valid zero intensity is not missing data. Only neighbors
with a nonzero interpolation weight are required for a valid linear sample.

Cancellation is checked between bounded work units and before publication. A
native file operation cannot be interrupted safely in the middle of its call.
Partial exports are not resumable; preserve them for diagnosis and choose a new
directory when retrying. Source attempts remain unchanged. File synchronization
and atomic metadata replacement are used; directory synchronization is also
performed where supported by the platform.

Memory limits and the Python interface
--------------------------------------

The workflow reads bounded source regions and reconstructs one output block at
a time. It never assembles a complete sweep or slab in memory. The raw reader
memory-maps uncompressed frames and copies only the requested region. For
lossless Blosc LZ4 data it decodes and checks one whole frame before copying
the region. Allow additional memory for an encoded and a decoded frame, up to
128 MiB each plus codec overhead. These buffers are separate from the returned
region budget. The Neuroglancer server can additionally cache up to 256 MiB
of decoded pixels across all views. Closing the viewer releases the cache.
Other raw chunk layouts are rejected.

``--memory-mib`` controls the owned image/coordinate workspace budget, with one
quarter reserved for export buffers and three quarters for sampling. It is not
a limit on process resident memory: Python objects, metadata, library
bookkeeping, and operating system page caches add overhead. Chunk subdivision
limits source reads and interpolation allocations; a budget too small for one valid work unit fails
explicitly. ``--max-output-gib`` limits total estimated uncompressed image and
mask bytes across the requested resolution levels, not filesystem metadata
overhead or guaranteed available disk space.

The default per-volume limit is one billion reconstructed voxels. Set
``--max-volume-voxels`` explicitly when larger sweeps are intended; for example,
``--max-volume-voxels 10000000000`` permits up to ten billion voxels per volume.
In Python, use ``ResamplingOptions.max_output_voxels``. Raising the total byte
limit alone does not change that voxel limit.
``chunk_shape_zyx`` is a maximum block shape, not a request to allocate the
entire image. Choose output sampling and disk limits before increasing bounds.

.. code-block:: python

   import json
   from pathlib import Path

   from navigate.model.slab_export import ReconstructionProfile, export_slab
   from navigate.model.slab_resampling import ResamplingOptions

   profile = ReconstructionProfile.from_dict(
       json.loads(Path("profile.json").read_text())
   )
   result = export_slab(
       "raw-slab",
       "corrected-from-python",
       profile=profile,
       format="zarr",
       mode="reconstructed",
       spacing_xyz_um=(1.0, 1.0, 1.0),
       options=ResamplingOptions(
           interpolation="linear",
           chunk_shape_zyx=(16, 128, 128),
           max_working_bytes=128 * 1024**2,
           max_output_voxels=1_000_000_000,
       ),
   )
   print(result.to_dict())

Call this API on a worker when integrating it into another application.
Optional ``cancelled`` and ``progress`` callbacks provide a cancellation probe
and advisory status. Progress callbacks must not access Tk widgets from that
worker. The low-level ``SavedSlab`` reader is a context manager and must remain
open until all reads finish; closing it releases the source directory lease.

What still needs instrument and viewer validation
-------------------------------------------------

Composed reconstruction can correct deterministic displacement and shear. It
cannot recover detail integrated over a moving exposure. At 120 micrometers per
second, 8 milliseconds integrates 0.96 micrometers of travel; 800 microseconds
integrates 0.096 micrometers along the motion direction. Those distances do not
establish an acceptable exposure, photon budget, or camera frame rate.

Synthetic landmarks and independently reopened XML/HDF5/Zarr data test axis
order, calibration, intensities, identities, masks, and failure handling. The
format profile was checked against the `BDV 10.6.4 HDF5 writer`_ and
`BDV 10.6.4 HDF5 reader`_; Zarr metadata follows `OME-NGFF 0.4`_. The subsequent :doc:`physical multiformat qualification <continuous_slab_multiformat_qualification>` exercised Fiji/BigStitcher Java
readers and direct N5 viewing in Neuroglancer, including unsigned intensities
and the different voxel-center conventions.

Scope-only physical acquisition and format checks have completed, but optical
qualification remains. Use measured timing and registration, then compare moving bead images with a
stationary reference across both directions, views, slow rows, and heights.
Record landmark residuals, overlap alignment, and point-spread-function (PSF)
broadening. Confirm the display reader preserves unsigned intensities above
32767 and interprets physical coordinates correctly. Keep these results separate
from software tests and the electrical/camera checks in
:doc:`Quest slab qualification <quest_slab_qualification>`.

.. _BDV 10.6.4 HDF5 writer: https://raw.githubusercontent.com/bigdataviewer/bigdataviewer-core/bigdataviewer-core-10.6.4/src/main/java/bdv/export/HDF5Access.java
.. _BDV 10.6.4 HDF5 reader: https://raw.githubusercontent.com/bigdataviewer/bigdataviewer-core/bigdataviewer-core-10.6.4/src/main/java/bdv/img/hdf5/Hdf5ImageLoader.java
.. _OME-NGFF 0.4: https://ngff.openmicroscopy.org/0.4/
