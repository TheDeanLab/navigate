.. _continuous_slab_multiformat_qualification:

Continuous Slab: repeated GUI scans and format qualification
============================================================

On December 2, 2026, **navigate** completed four physical GUI slabs on
protofactory02, totaling 4,000 full-frame Quest images across 16 sweeps.
The encoder, camera-trigger, exposure-active, camera-delivery and saved-frame
counts matched for every sweep. No host-issued stop was needed and the USB
image-delivery failure did not recur in this matrix. This is an engineering
acquisition and file-format check with scope-only illumination, not an optical
calibration or evidence of indefinite reliability.

Acquisition conditions and results
----------------------------------

The test harness operated the actual Continuous Slab Tk controls, controller,
model subprocess and physical devices in one application session. Acquisition
code was commit ``f556750f1fc7c32d384757f81b41b87e237ab91e``; the local N5 and
viewer-metadata changes were used for subsequent offline exports. No synthetic
hardware was substituted. Each slab had two rows and two heights; reverse runs
also visited heights in descending order.

.. list-table:: Completed GUI matrix
   :header-rows: 1
   :widths: 28 16 20 18 18

   * - Run
     - Direction
     - Sweeps
     - Frames per sweep
     - Total frames
   * - forward-long-01
     - Forward
     - 4
     - 300
     - 1,200
   * - reverse-long-01
     - Reverse
     - 4
     - 300
     - 1,200
   * - forward-long-02
     - Forward
     - 4
     - 200
     - 800
   * - reverse-long-02
     - Reverse
     - 4
     - 200
     - 800

* Nominal interval: 100 ms. The realizable configured interval was
  101.818182 ms, from 1.4 micrometer encoder spacing at 13.75 micrometers/second.
  Saved metadata retains the actual interval rather than claiming exactly 10 Hz.
* Quest serial 000473: 4096 by 2304, unsigned 16-bit pixels. SDK exposure
  readback was 10.0008 ms and readout time was 56.5056 ms.
* Navigate scan Z, row Y and height Z2 mapped to Tiger X, Y and Z respectively.
  Row spacing was 800 micrometers and height spacing was 500 micrometers.
* Fifteen camera reinitializations succeeded between the sixteen sweeps in the
  same application session. All four GUI outcomes were ``Slab complete.``
* Physical Tiger Z samples ranged from 5975.5 to 6475.7 micrometers, an excursion
  of 500.2 micrometers, below the requested 2 mm limit. The largest recorded
  return-position correction excursion and final return error were each
  0.1 micrometer. These are sampled stage-position observations, not continuous
  independent position metrology.
* The 6612 independently counted encoder, trigger and exposure-active signals
  with the configured 5.12 microsecond input filter. Equality refers to those
  filtered counts; this run did not capture every electrical edge on the scope.
* Illumination went only to the oscilloscope. No optical illumination, galvo or
  focus qualification was performed; an independent hardware inhibit was not
  qualified.

Every saved raw frame was reopened and its SHA-256 compared with the test
harness's hash taken before writing. All 4,000 matched. This extra test evidence
is separate from the production manifest's truthful ``pixel_integrity:
not_hashed`` declaration. Row, height, stream, sequence, destination and frame
identity were checked individually. Receipt timestamps are nondecreasing host
monotonic poll times, not hardware encoder timestamps. Their
``camera_order_unverified`` timing quality remains explicit.

After testing, the harness closed the GUI, verified idle axes and restored the
original manual inputs (Tiger X=2, Y=3, Z=22) and saved speed/backlash/overshoot
settings without writing controller flash. Final positions were X=-1703.3,
Y=-3878.0, Z=5975.6 micrometers. No final repositioning was commanded.

Retained outputs and viewer metadata
------------------------------------

One complete 1,200-frame forward slab and one complete 1,200-frame reverse slab
were exported to each of the following formats. Acquisition itself wrote
indexed raw Zarr. These exports remain a separate offline workflow; selecting
a format in conventional acquisition does not automatically export a slab.

* **BDV XML/N5:** all native pixels, one setup per row/height sweep, lossless
  gzip level 1. ``dataset.xml`` is the BigStitcher/BigDataViewer entry point.
* **BDV XML/HDF5:** the same native pixels, identities and affine placements,
  also using lossless gzip level 1.
* **Reconstructed OME-Zarr:** all four sweeps as separate NGFF 0.4 image groups,
  nearest-neighbor sampling on a Cartesian grid with XYZ spacing
  (1.4, 0.9348, 0.9348) micrometers. This is a coarser viewer preview, not a
  full-native-resolution reconstructed copy. The native data remain in raw
  Zarr, N5 and HDF5.

N5 serializes dimensions and chunk coordinates in XYZ while NumPy and the
exported arrays use ZYX. XML setup dimensions, unsigned dtype, source identity,
row/height indices, forward/reverse sign and composed affine placements were
checked against independently calculated expectations from the acquisition.
Raw N5 and HDF5 validation compares every exported frame against the acquisition
hashes. OME-Zarr validation checks axes, units, scales, translations, validity
and 56 independent spatial samples per sweep, including boundary corners.
At exact half-pixel positions either equidistant pixel is accepted for nearest
sampling; floating-point arithmetic can choose either neighbor. This is not a
byte-for-byte comparison of the resampled volume.

Direct N5 viewing in Neuroglancer required two explicit metadata corrections:

* Supply both input and output dimensions in micrometers. Leaving the direct
  N5 loader's default input units caused a factor-of-1,000 scale error even
  when output units were provided.
* Shift translation by minus half of each affine column, because BDV's integer
  coordinates describe voxel centers while direct N5 in Neuroglancer uses
  voxel corners. The OME-Zarr loader already performs its center conversion.

Each setup now carries a complete ``neuroglancer_source_transform`` alongside
its BDV affine. Apply that entire object to the corresponding direct N5 source;
Neuroglancer does not read BDV XML placement. The older
``neuroglancer_affine_xyz_from_xyz`` matrix is also retained. These changes do
not alter pixels or BDV XML. The running test exports were started before the
final unit helper was added, so their sidecars were supplemented afterward,
with original sidecars and before/after hashes retained in the evidence bundle.

Independent reader checks
-------------------------

Fiji's actual ``XmlIoSpimDataMinimal`` and BigStitcher's ``XmlIoSpimData2``
readers opened both directions in N5 and HDF5. They loaded all four setups,
returned the expected dimensions and source-matching sample values, and read
all registration matrices correctly. The verification installation contained
BigStitcher 3.0.8, BigDataViewer core 10.6.11 and spim_data 2.3.5. Separate small
fixtures verified unsigned values 0, 32767, 32768 and 65535 through both readers.
TensorStore independently opened all eight N5 setups, checked XYZ dimensions
and unsigned dtype, and matched first, last and central pixels to the raw data.
These reader checks do not constitute an interactive BigStitcher registration
or fusion test.

Local Neuroglancer browser checks exercised the direct N5 source transforms
and rendered both forward and reverse OME-Zarr previews at specimen coordinates.
The viewer states, a screenshot and serving script are retained alongside the data. All
exports currently have one resolution level. Pyramids and automatic fusion are
not implemented. In particular, the larger plane chunks used for the reverse
raw export can make orthogonal slicing expensive; this matrix does not qualify
interactive performance on larger datasets. Validity masks are exported
separately and are not automatically applied by ordinary BDV image loading.

Optical and timing limits
-------------------------

The export profile is deliberately named
``engineering-only-assumed-global-NOT-optical-calibration``. It uses orthogonal
commissioning geometry, the SDK exposure readback, and explicitly assumed
global timing with zero trigger latency. It does not claim a measured shear
angle, rolling-row timing, trigger latency or optical registration. The metadata
is internally consistent with those stated assumptions; it is not yet suitable
as proof of quantitatively correct specimen geometry. Acquire illuminated
landmarks with measured timing and compare both directions before using the
placements for scientific stitching or fusion.

Evidence and cleanup
--------------------

Software validation included 376 relevant slab tests, followed by 77 focused
format tests and 14 selected N5/metadata tests after the final metadata changes.
Black, compilation, reStructuredText parsing and ``git diff --check`` were also
checked. The local viewer environment was isolated from project dependencies.

The local evidence root is::

   /home/mindspan/Downloads/usb4-diagnostics/gui-multiformat-stress-20261202-200341

``acquisition-metadata-audit.json`` summarizes counts, restart outcomes and Z
travel. Each source has ``hardware-evidence.json`` and
``independent-verification.json``. Export audits, reader checks, GUI outcomes,
configuration copies, source-bound profiles and the scripts needed to reproduce
checks are retained there. Representative outputs are
``forward-long-01-{n5,bdv,zarr}`` and ``reverse-long-01-{n5,bdv,zarr}``.

After successful raw verification, only the pixel chunks for the two 800-frame
repeat slabs were removed with user authorization, freeing 30,198,988,800 bytes.
Their metadata, all per-frame hashes, logs and verification results remain.
Each carries ``pixel-data-cleaned.json`` listing removed files; these evidence
archives are intentionally no longer replayable acquisition datasets. Both
1,200-frame sources and their three export types are retained.

See `reconstruction and export instructions <CONTINUOUS_SLAB_RECONSTRUCTION.rst>`_
for API and command-line use, and `Neuroglancer N5 documentation
<https://neuroglancer-docs.web.app/datasource/n5/>`_ and
`Neuroglancer Zarr documentation
<https://neuroglancer-docs.web.app/datasource/zarr/>`_ for viewer source handling.
