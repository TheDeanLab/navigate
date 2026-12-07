.. _continuous_slab_merge_qualification:

Continuous Slab: merge qualification
====================================

Integration target — December 4, 2026
-------------------------------------

PR #1278 now targets ``develop``. Earlier stack PRs were merged into their
parent feature branches, so their acquisition prerequisites were not all in
``develop``. Merge commit ``1e1533e83`` preserves that history and incorporates
``develop`` at ``a87d0dff4``. No force-push or direct merge into ``develop`` was
performed. The resulting review includes stack endpoint ordering, shared stack
geometry, relative Z stacks and acquisition progress alongside Continuous Slab.

The integration also brings in isolated ``NAVIGATE_HOME`` profiles and test
configuration protection. Hardware runs used a copied instrument profile;
the operator's configuration and unrelated local GUI changes were preserved.

Hardware test conditions
------------------------

The final acquisition source is ``29e4d96aafb2be2f53390a30ffd7004810e20987``.
The test harness invokes the real :menuselection:`Window --> Continuous Slab`
controls in Tk, with the physical model subprocess and normal indexed raw Zarr
writer. The camera, stage, DAQ and disk writer are not simulated.

* Hardware: installed ASI Tiger, Quest 2 serial 000473 over USB3, and
  PXIe-6738/6612/6363 with the existing encoder and native row-SYNC wiring.
* Timing: nominal 100 ms; configured achievable interval 101.818182 ms,
  1.400 micrometer mechanical spacing, 13.75 micrometers/second fast speed,
  and 10 ms exposure. This is the same commissioned operating point as the
  earlier tests, not a new frame-grabber qualification.
* Illumination: scope-only. No real illumination, galvo or focus was driven.
* Geometry: eight rows, one fast direction per batch, full-frame
  4096 by 2304 uint16 images. Completed acceptance runs use 20 frames per row.
  Return-cancel plans include a second height 20 micrometers below the first;
  acceptance requires cancelling before that second batch begins.
* Tiger Z baseline: 13640.6 micrometers. Test profile/calibration limits and
  a command guard restricted it to a 200 micrometer window around that baseline,
  inside the user's 2 mm limit. Z reported its upper limit at baseline; no
  upward move or limit override was requested. Its existing 10 micrometer
  backlash setting was preserved; X/Y backlash and overshoot were zero.

The saved test directory is
``/home/mindspan/Downloads/usb4-diagnostics/pr1278-merge-qualification-20261204-132806``
on protofactory02. It retains source identity, copied configuration, scan
register exchanges, GUI/model events, frame hashes, manifests, audit results,
and explicit pixel-retention notices. Disk capacity required sequential
acquisition, full pixel audit, then removal of bulk pixels. Sample frames and
all metadata remain; these pruned directories are not complete pixel datasets.

Issues found and corrected
--------------------------

The first eight-row attempt exposed a real geometry defect before capture.
Rounding the two slow-axis endpoints independently left a fractional encoder
increment between rows. For example, a requested 59434-count span over seven
intervals was programmed as 59430 counts by the installed controller. Native
preparation now rounds the first position and the uniform row increment to
integer encoder counts. Requested and commanded row coordinates, the increment
and maximum difference are saved separately. Bounds are checked again after
rounding; image records still identify their coordinates as planned.

This supersedes the earlier endpoint-only rounding description in
:doc:`native_raster_qualification`. At 100000 counts/mm, the worst-case bound
from rounding an origin and seven increments is 0.040 micrometers, rather than
0.005 micrometers for each independently rounded endpoint. The general command
layout is described in ASI's `SCANV reference
<https://docs.asiimaging.com/commands/scanv>`_; integer-increment and round-trip
behavior here are observations of the installed firmware.

Tiger 3.60 also sometimes read a restored three-row endpoint as 0.997540 mm
after a literal 0.997560 mm write. Repeating the identical write restored the
exact original value. The native handle now permits one identical retry only
for a small endpoint mismatch bounded by one encoder count per row interval.
Other fields must match, and the final readback must pass the original strict
check. Persistent, larger, unrelated or acknowledgement errors still fail and
retain cleanup ownership. No endpoint tolerance was widened.

A separate positioning attempt reached its target but timed out waiting for
Tiger Y to leave busy. ``INFO Y`` reported a two-encoder-count completion
threshold and 4920 ms of settling. Row/height positioning now allows ten seconds
of settling beyond estimated travel time instead of five. Cancel, position,
height and excursion checks remain active throughout that bounded allowance;
servo tuning was not changed.

A subsequent ten-frame row had nine NI-counted encoder events, nine trigger
and exposure events, and nine received/saved images. The next SYNC row start correctly
rejected the batch; all eight rows remained incomplete. The nine saved pixels
passed hash/metadata checks, and cleanup completed without restarting the GUI.
This was a feedback-count shortfall, not a USB delivery mismatch. The test did
not capture an independent waveform to distinguish the stage output from the
wiring/filter/monitor path. Its cause is unproven; longer successful rows do
not establish that it is fixed.

Acceptance results
------------------

All nine acceptance acquisitions used GUI process 3749425 and model process
3751846. The earlier nine-frame rejected batch also used those processes;
it did not require an application restart before the acceptance matrix.

.. list-table:: Eight-row GUI and disk-writing matrix
   :header-rows: 1
   :widths: 40 15 45

   * - Case
     - Saved frames
     - Result
   * - Forward
     - 160
     - Eight rows complete; 20/20/20/20/20 per row
   * - Reverse
     - 160
     - Eight rows complete; 20/20/20/20/20 per row
   * - Forward capture Cancel and Recover
     - 26
     - Partial counts agree; all eight attempts remain incomplete
   * - Forward after Recover
     - 160
     - Eight rows complete without restarting the application
   * - Reverse capture Cancel and Recover
     - 27
     - Partial counts agree; all eight attempts remain incomplete
   * - Reverse after Recover
     - 160
     - Eight rows complete without restarting the application
   * - Forward moving-return Cancel
     - 160
     - First eight rows valid; second height batch never started
   * - Reverse moving-return Cancel
     - 160
     - First eight rows valid; second height batch never started
   * - Forward after return Cancel
     - 160
     - Eight rows complete without restarting the application

The five counts are encoder, camera-trigger feedback, exposure-active feedback,
camera receipt and saved frame. All **1173 acceptance images** were reopened
at full resolution and compared with capture SHA-256 hashes before pruning.
That comprises 1120 images in seven naturally completed native batches and
53 images in deliberately interrupted batches. The nine images in the earlier
rejected short row were audited separately, bringing the total audited pixels
to 1182 frames without treating that failed acquisition as a pass.

Every completed batch had all 16 alternating SYNC edges, exact cumulative
counts at each row start, and exact stopped totals. Frame records were checked
for stream identity, camera sequence, row/height, direction, destination,
planned image-center coordinates, shape, dtype and timestamp provenance.
Requested/resolved instrument fingerprints, device bindings and nominal versus
achievable timing also passed independent checks. These checks do not establish
optical frame order; timestamps still identify host receipt polling.

Both capture cancellations used a deliberate one-shot camera-settings
restoration exception **after capture stop was confirmed**. The GUI retained
ownership, enabled :guilabel:`Recover`, then released ownership only after
successful recovery. This tests recovery sequencing, not a hung vendor SDK.
The subsequent forward and reverse acquisitions each saved 160 images without
an application restart. The main acquisition mode returned to Z-stack.

Return cancellation was measured against actual motor busy samples, rather
than GUI status alone. Forward and reverse returns still reported busy
0.906 s and 0.880 s after cancellation reached the model, respectively. Both
bounded returns completed and restored settings before cancellation skipped
the next height. No host-issued SCAN stop or HALT occurred in any of the seven
completed batches, including these return-cancel cases. Maximum sampled final
return error and outside-segment excursion were both 0.1 micrometers.

Nine internal camera reinitializations succeeded during this GUI session.
There was no USB image-delivery mismatch or blocked SDK stop in this matrix.
The earlier :doc:`gui_image_feedback` and :doc:`instrument_configuration`
records still establish an unresolved intermittent USB/SDK limitation.

Completed single-height eight-row acquisitions took 89.0–98.6 s from Acquire
through cleanup. This includes configuration, camera restart, positioning,
native retrace/row settling, writing and final return. It is not a sustained
camera-throughput measurement; the commissioned imaging cadence remains
101.818182 ms while a row is being captured.

Cleanup and scope of acceptance
-------------------------------

The GUI closed cleanly. Independent serial checks confirmed all X/Y/Z motors
idle, original speeds/backlash/overshoot and SCAN/SCANR/SCANV values restored,
and joystick mappings restored to X=2, Y=3, Z=22. Final positions were
X=-58972.7, Y=-7097.4 and Z=13640.6 micrometers. No Tiger Z MOVE command was
issued; all sampled Z positions stayed at 13640.6 micrometers, a zero sampled
span against the 2000 micrometer limit. The pre-existing upper-limit indication
remained. No controller flash was written.

Before hardware acceptance, 212 focused integration tests and 269 scan/protocol
regressions passed with the reviewed checkout on the import path. The latter
cover eight-row encoder-grid increments, exact restoration retries, rejection
of persistent/large/unrelated readback errors and finite slow-axis settling.
These software checks are separate from the real hardware results above.

This qualifies the tested eight-row/20-frame scope-only geometry and explicit
Cancel/Recover paths. It does not qualify every geometry up to the 600-frame
batch limit, or fix the observed short-row pulse deficit. Independent hardware
illumination inhibition, real-light/optical acceptance, frame-grabber transport,
additional stage adapters, other physical acquisition modes and autonomous
recovery from an actual SDK deadlock remain outside this acceptance matrix.

