Quest 2 slab acquisition: software checks and later acceptance
==============================================================

Device testing is postponed until the microscope computer is available.
The checks implemented here run with mocked SDK calls on the development
computer. They do not establish a safe acquisition rate or qualify the camera,
frame grabber, NI wiring, stage, illumination, storage or sample motion.
Physical slab execution remains blocked.

What is available
-----------------

The Quest 2 camera wrapper can produce an installed-settings report from an
already connected camera. ``read_slab_readbacks()`` performs checked DCAM reads;
it does not open a device, write camera properties or start capture.
``get_slab_readiness(frame_period_ns=..., exposure_time_ns=...,
safety_margin_ns=...)`` evaluates those readings. The pure equivalent is
``evaluate_quest_slab(readbacks, ...)`` in ``camera/quest_slab.py``.

The report distinguishes ``software_ready`` from ``physical_ready``.
``physical_ready`` is always false in this implementation. A software-ready
report means that the inspected settings and installed timing floor pass the
implemented checks; the pending physical evidence is still required. A
configuration file, camera class name or published 120 fps rate cannot establish
readiness.

The checked profile is:

* C15550-22UP identity and a nonempty camera identifier, camera firmware,
  driver version and DCAM version.
* CoaXPress, obtained from the installed DCAM bus string. Missing or unfamiliar
  strings fail closed rather than being inferred from a configuration label.
* Normal area sensor mode, Standard readout, 4096 by 2304 pixels, no binning,
  full-chip region and 16-bit MONO16 image and buffer containers.
* External rising-edge triggering in normal trigger mode, with zero configured
  trigger delay. Readout direction and complete memory-layout readings are
  retained with the settings.
* Checked exposure, readout, minimum trigger interval, trigger blank and cyclic
  trigger-period readings. Unavailable properties remain missing and block
  readiness; zero is not substituted for a failed SDK call.

The requested period must be at least the maximum of the installed minimum
trigger interval, exposure and readout times, plus the requested margin.
Exposure and readout may overlap in this camera mode, so the check does not
blindly add their durations. This is a conservative software floor, not a
measurement of trigger acceptance. Exposure requests must match the installed
readback to the nearest nanosecond; the evaluator does not change exposure.

The settings digest covers installed identity, all readbacks, errors and copy
semantics. Supply ``expected_settings_digest`` to reject a report that differs
from a previously reviewed snapshot. Take a fresh report before each attempt;
a saved digest does not prevent another owner from changing the camera later.
Readbacks are repeated within the connection lock to detect settings changes
during inspection. SDK calls run in the model worker, never on the Tk thread.

Owned image copies
------------------

Legacy acquisitions continue to use their attached shared buffers. They do not
advertise stable receipt copying. The optional slab path uses DCAM-owned capture
buffers and the SDK's ``dcambuf_copyframe`` function to copy a completed image
into a caller-owned contiguous MONO16 array. This distinction is necessary:
Hamamatsu documents ``copyframe`` for ``dcambuf_alloc`` buffers, not buffers
supplied with ``dcambuf_attach``.

The opt-in lifecycle is explicit:

1. While idle, call ``enable_slab_frame_copy()``. This selects the software path
   and checks the SDK entry points without changing camera properties.
2. Bind a new ``FrameStream`` with ``arm_frame_receipts(stream)`` before capture.
   The stream includes acquisition, sweep, attempt and camera identity and
   cannot be reused for another capture.
3. Start acquisition through the existing camera wrapper, providing a ring
   capacity of at least two. SDK-owned mode allocates its own ring; legacy
   buffer attachment is not used. A failed preparation retains cleanup
   responsibility and prevents a new stream from being armed.
4. Drain ``get_frame_receipts(timeout_ms=0, max_frames=batch_limit)`` regularly.
   The positive batch limit bounds receipt construction and preserves sequence
   order across calls. The count remains the cumulative completed-camera count.
   Overwritten unread frames, counter regression and SDK errors are explicit.
5. For each consecutive receipt from sequence zero, call
   ``OwnedFramePool.capture(record, lambda dst: camera.copy_frame(receipt, dst))``.
   Only a successful copy yields writer-owned storage. Partial native writes,
   changed ring identity or failed metadata checks invalidate the capture and
   cannot publish an owned frame to the writer.
6. After inhibiting triggers and stopping motion through the acquisition owner,
   stop the camera, drain final receipts and copy the retained images. Stopping
   this mode retains SDK buffers intentionally. Finally call
   ``disarm_frame_receipts()`` to release them and restore legacy behavior.
   Stop or release failures block reuse until cleanup succeeds. Another capture
   requires another opt-in and a new stream.

Each copy checks actual transfer counts and ring identity before and after the
SDK copy. During live capture, one additional slot is reserved for an inflight
frame; a ring with two slots therefore permits only the newest completed image
to be copied while acquisition continues. Once the SDK confirms capture has
stopped, all still-retained completed slots are eligible. The code never treats
a Python lock or a ``lockframe`` pointer as protection against camera DMA.

The SDK frame stamp of the first copied frame is measured, not assumed to be
zero or equal to a transfer count. Later copies require its consecutive stamp
increments to agree with the independently tracked capture sequence. Missing,
negative, repeated, skipped or wrapped stamps invalidate the attempt. This
validates camera image ordering; it does not prove which external triggers
were accepted. Correlated electrical traces are still needed for that proof.

Receipt timestamps currently describe host receipt observation. The SDK's
returned frame timestamp is not relabeled as exposure start: Hamamatsu states
that its producer and timing meaning depend on the device. No hardware exposure
timestamp is fabricated.

Acceptance on the microscope computer, later
--------------------------------------------

Preserve a separate result directory for each attempt, the exact camera settings
digest, software revision, frame-grabber identity/firmware, driver and DCAM
versions, and the matching NI/ASI configuration and qualification records.
Keep failed attempts and their raw evidence. Do not replace them with a passing
summary after a retry.

1. Verify the installed Quest identity, CoaXPress transport, full-chip geometry,
   normal area mode and Standard readout. Inspect the checked timing report for
   the actual exposure. Start below the measured trigger-rate limit with an
   explicit margin, and increase the rate only during a controlled acceptance
   test. The nominal 120 fps specification is not an acquisition authorization.
2. With motion and illumination initially disabled, use an externally controlled
   trigger source and capture the raw source edges, accepted DAQ waveform
   launches, physical camera trigger input and camera exposure output together.
   Establish edge-by-edge correspondence, pulse widths, polarity, delays and
   rejected busy-time events. Equal totals alone are insufficient.
3. Confirm exactly the requested image count and ordering for single frames,
   finite trains, very short exposures, endpoint extra pulses, aborts and
   deliberately excessive rates. Confirm that final pending camera readout is
   drained before the acquisition is considered complete.
4. Use a reproducible optical frame marker or another independently observable
   image sequence. Exercise ring wrap and delayed copies at the intended full
   frame rate. Verify image contents, SDK frame stamps, copied frame identities,
   and saved destinations. Deliberately stall receipt collection until overrun
   occurs and confirm that the attempt becomes invalid rather than being
   renumbered or silently completed. Measure actual memory and writer throughput.
5. Repeat with the intended lasers, camera output routing and stage motion.
   Measure rolling-row exposure timing and illumination overlap at both scan
   directions and all views. At 120 micrometres/second, 800 microseconds of
   illumination spans 0.096 micrometres of motion; this arithmetic is not proof
   of exposure uniformity or camera acceptance. Measure blur and the affine
   mapping independently; an affine correction cannot remove exposure blur.
6. Validate height changes, tile overlap, strip endpoints and view alignment on
   a calibration sample before an entire slab. Repeat the end-to-end throughput
   and deliberate-fault tests at the longest intended sweep and acquisition
   duration. Review the failed-attempt evidence and cleanup behavior as well as
   successful images.

These steps are a pending acceptance workflow. They have not been run here, and
this document does not grant permission to bypass the physical coordinator gate.

Sources and software validation
-------------------------------

* `Hamamatsu Quest 2 product documentation
  <https://camera.hamamatsu.com/jp/en/product/camera/C15550-22UP.html>`_
  describes the sensor dimensions and overlapping edge-trigger operation.
* `Hamamatsu DCAM-SDK4 distribution
  <https://www.hamamatsu.com/jp/en/product/cameras/software/driver-software/dcam-sdk4.html>`_
  supplies the vendor API headers and reference. The distribution license was
  not accepted and a native SDK was not installed on this development computer.
* The API binding was checked against the vendor-authored DCAM-API 4.1 Function
  Reference v21.6.6291, available in this
  `public reference mirror
  <https://raw.githubusercontent.com/tiagocoutinho/hamamatsu/master/docs/api_reference/dcamapi4_en.html>`_,
  and its companion vendor header. Relevant sections are ``dcambuf_alloc``,
  ``dcambuf_copyframe``, ``dcamcap_transferinfo``, ``DCAMBUF_FRAME`` and system
  metadata. Check the installed vendor documentation during later acceptance;
  a reference binding does not establish that a particular driver/device works.

Mocked tests cover checked readback failures, settings changes and digest
binding, timing rejection, copy descriptor ABI, allocation versus attachment,
SDK failure cleanup, bounded receipt ordering, ring reuse during copying,
frame-stamp disagreements and writer-buffer ownership. Existing attached-buffer
and receipt tests remain in place. These tests establish software behavior only.
