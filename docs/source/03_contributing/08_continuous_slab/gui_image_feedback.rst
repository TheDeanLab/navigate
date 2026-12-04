.. _continuous_slab_gui_image_feedback:

Continuous Slab: camera image feedback
======================================

When a Continuous Slab acquisition starts, the :guilabel:`Camera` tab opens a
dedicated raw-image preview. This works with synthetic acquisitions and the
installed independent-row and native raster physical profiles. No additional
wiring is required. The physical profiles retain their scope-only restriction.

Using the display
-----------------

Move or close the Continuous Slab setup window if it covers the Camera tab.
Closing setup during acquisition only hides it; the main :guilabel:`Stop`
button remains available. Reopen setup through
:menuselection:`Window --> Continuous Slab` to see detailed progress or Recover.

* :guilabel:`Pause display` freezes the displayed image while acquisition and
  disk writing continue. Uncheck it to receive new previews.
* :guilabel:`Autoscale` uses the thumbnail's intensity range. Uncheck it to use
  :guilabel:`Min` and :guilabel:`Max`. Values below/above those limits are clipped.
  Gray, Inferno and Viridis change only the display colors.
* The label identifies camera, view, channel, height, row, frame, direction,
  sweep and attempt. Height, row and frame labels start at one; stored frame
  ordinals remain zero-based. Pixels use the raw camera orientation, independent
  of the legacy image-view flip settings.
* The histogram describes the thumbnail's intensity distribution. Both
  autoscaling and the histogram can miss features between sampled pixels.
* On Complete, Cancel or failure, the last displayed image remains with the
  acquisition status. After safe cleanup, :guilabel:`Close preview` restores
  the ordinary Camera controls. Starting a conventional acquisition also
  restores those controls. A new slab clears the old image.

Preview images are received data, not confirmation of successful saving or
trigger reconciliation. Use the separate received/saved counters and final
acquisition result for those checks. Native rows remain provisional until their
entire batch passes validation. Planned positions in preview metadata are not
stage readbacks. The camera receipt retains its original timestamp clock and
source; the display does not introduce an exposure timestamp.

The display offers up to five frames per second and samples each raw plane to
at most 1024 pixels along its longest dimension. Quest 4096 by 2304 images
therefore produce 1024 by 576 thumbnails at stride four. Full-resolution raw
pixels and saved metadata are unchanged. The display can skip frames, including
the final frame; its frame label always identifies the actual displayed plane.
With simultaneous cameras, the latest available thumbnail identifies its own
camera; this first version does not provide a separate live pane per camera.
It does not compute a slab reconstruction, MIP or stitched overview.

Acquisition and UI isolation
----------------------------

A thumbnail is copied after the SDK's stable frame copy and before ownership
passes to the disk writer. It has its own storage and retains no camera-ring
or writer-pool lease. A dedicated single-slot process queue carries the
thumbnail and immutable frame identity. A full queue drops optional previews
without waiting. Hidden and paused views continue draining it.

The existing controller thread pool performs queue reads, contrast processing,
resizing, color mapping and histogram calculation. Only control snapshots,
image presentation and labels run on Tk's main thread. One render job and one
retained thumbnail bound the display backlog. Each acquisition has a new model
generation and UI epoch, so late packets or render completions cannot appear
in a later scan. The disposable preview transport is not joined on model exit.
Preview errors are reported separately and do not abort the writer, Cancel or
Recover. No preview operation commands a camera, DAQ or stage.

Software verification
---------------------

Focused tests compare previews with independently reopened saved pixels in
both fast directions, with multiple rows/heights and simultaneous views. They
also check reuse of the source buffer, full/broken transport, a real child
process exiting with an unconsumed full-size thumbnail, stale generations and
worker completions, paused/hidden views, contrast clipping, raw orientation,
terminal status retention and display failure isolation. Synthetic results
establish software behavior, not physical device performance.

2026-12-03 hardware observations
--------------------------------

The real GUI was exercised with Quest serial 000473, Tiger X/Y/Z and the
installed NI cards, saving full-resolution indexed raw Zarr. Settings remained
100 ms nominal (101.818182 ms installed cadence), 10 ms exposure and scope-only
illumination. Galvo/focus output remained unwired. Tests included forward and
reverse independent rows and native raster with two heights separated by
20 micrometers.

.. list-table:: Completed GUI acquisitions with image feedback and disk writing
   :header-rows: 1

   * - Execution / direction
     - Rows × heights
     - Frames per row
     - Encoder / trigger / exposure / camera / saved
     - Verified displayed thumbnails
   * - Independent, forward
     - 2 × 1
     - 30
     - 60 / 60 / 60 / 60 / 60
     - 26
   * - Independent, reverse
     - 2 × 1
     - 30
     - 60 / 60 / 60 / 60 / 60
     - 24
   * - Native, forward
     - 3 × 2
     - 80
     - 480 / 480 / 480 / 480 / 480
     - 199
   * - Native, reverse after process restart
     - 3 × 2
     - 80
     - 480 / 480 / 480 / 480 / 480
     - 199

All 1,080 full-resolution frames and 448 displayed thumbnails in these completed
slabs passed their hash/identity checks. Each completed slab ended naturally
without a host-issued scan stop. Recorded Tiger Z positions spanned
9833.5–9873.7 micrometers, or 40.2 micrometers, within the 2 mm limit.
The preview queue never exceeded one packet. Instrumented preview processing,
including qualification hashing, had a median of 4.9 ms and 99th percentile of
6.6 ms. The 250 ms GUI heartbeat remained active, with per-run 99th-percentile
gaps between 251 and 260 ms. These are observations of this workstation and
profile, not general performance guarantees.

Pause/resume, manual contrast, colormap changes and switching away from the
Camera tab were exercised during disk writing. Every displayed thumbnail was
matched by acquisition, sweep, attempt and ordinal to its saved raw image, then
compared by SHA-256 after the same stride-four sampling. Row/height identity
and direction were checked independently against the saved plan and records.
Every saved full-resolution frame was also compared with the SDK-copy hash.

Cancel during forward acquisition retained the last image. An injected camera
restoration error exercised retained ownership and Recover. A separate Cancel
request during the reverse return move finished the existing guarded return,
restored settings and prevented the next height from starting; it did not issue
an immediate motor halt. A new native acquisition then completed in the same
Navigate instance. These tests do not change the existing Cancel semantics.

An actual USB delivery failure also recurred during the first long reverse
native attempt. The camera delivered and saved 86 frames while encoder,
trigger and exposure counts reached 107. The two-second delivery watchdog
stopped the stage, inhibited/closed NI outputs and marked the attempt failed.
The preview retained its correctly identified last frame and displayed failure.
No preview exception was reported, but this does not establish the cause of
the USB failure.

The vendor SDK stop call remained blocked. Recover correctly retained device
ownership; a camera-only USB reset did not release that call. The test process
was restarted after confirming stopped stage and inhibited outputs, and the
recorded stage settings were restored before retrying. This is an outstanding
camera/SDK reliability limitation, not evidence of successful autonomous USB
recovery. A successful retry does not close this limitation.

Local evidence, pixel/thumbnail audits, lifecycle logs and diagnostic screenshots
are under
``/home/mindspan/Downloads/usb4-diagnostics/slab-preview-20261203``.
Bulk test pixels are pruned only after hash verification; sample images,
metadata, hashes and explicit ``PIXEL_RETENTION.json`` notices remain. The failed
run is preserved as a failed attempt and is not counted as a completed slab.

The broad non-hardware suite completed with 6,291 passes, 11 skips and 22
hardware deselections. Seven preview-test setup errors came from sharing a Tk
root with existing grid-managed widgets; the fixture now uses its own
Toplevel. The combined camera/preview/model checks subsequently passed 98 tests
with two skips; the final preview-only checks passed 19 tests. One unrelated
synthetic-galvo test assumes a microscope named ``Mesoscale`` in the workstation
configuration. It failed with the installed bench configuration and passed with
the repository's canonical configuration. The Sphinx documentation build uses
warnings as errors.
