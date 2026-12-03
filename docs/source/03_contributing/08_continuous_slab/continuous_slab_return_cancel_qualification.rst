.. _continuous_slab_return_cancel_qualification:

Continuous Slab: return cancellation hardware requalification
=============================================================

Test conditions — December 3, 2026
----------------------------------

This requalification used source commit
``3a23bf4056b379bcc4fb392d6b857798785d56cf`` on protofactory02. It targets
the review fix that defers Cancel during a successful sweep's guarded position
return, restores stage settings, and then honors cancellation between sweeps.
The earlier :doc:`continuous_slab_multiformat_qualification` predates this fix.

The harness operated the real Continuous Slab Tk controls and model subprocess
with Quest serial 000473 over USB3, the Tiger controller, and the installed
PXIe-6738/6612. No camera, stage, DAQ, or writer was simulated. Illumination TTL
remained connected only to the oscilloscope. The Tektronix MSO24 responded, and
all four input terminations read back as 1 megohm. This test did not record every
electrical pulse on the oscilloscope; independent feedback came from the NI
counters, with their configured 5.12 microsecond input filters.

The requested interval stayed at 100 ms, quantized by the installed profile to
101.818182 ms at 1.4 micrometer spacing and 13.75 micrometers/second. Each planned
sweep contained 100 full-frame 4096 by 2304 unsigned 16-bit images. The normal
indexed raw Zarr writer saved the images to disk. Return-cancel plans contained
two rows, 20 micrometers apart, so a successful cancellation must preserve the
first completed row and prevent the second from starting.

Tiger Z started at 13473.3 micrometers. Every plan used this same height; no
height change was requested. The copied test profile initially lacked explicit
Z2 limits, so preview refused the current height against the default 10000
micrometer limit before any acquisition. The test-only configuration was then
bounded to 12474.3–14472.3 micrometers around the fresh position, and the GUI was
relaunched before the qualification acquisitions. These are local test limits,
not generally applicable travel limits for another microscope.

The harness recorded the real return's busy readbacks, Tk Cancel invocation,
model cancellation receipt, and return completion. Its observation wrappers
called the original methods without changing motion, cancellation, or timing
decisions. Motion-cancel acceptance requires cancellation receipt before a
subsequent busy position sample, not merely before the GUI's final status.

Results
-------

The nine runs below used one GUI process (448452) and one physical model process
(450671). All eleven sweep attempts used disk writing. Nine sweeps completed
naturally with 100 frames each; two deliberately cancelled sweeps retained 28
frames each. All 956 saved images were reopened and matched the SHA-256 recorded
before writing. Encoder, trigger, exposure-active, camera-delivery and
saved-frame counts agreed in every attempt, including the partial attempts.
The cancelled attempts correctly remained incomplete against their planned
100-frame length.

.. list-table:: Same-session hardware matrix
   :header-rows: 1
   :widths: 45 15 40

   * - Run
     - Saved frames
     - Outcome
   * - Forward return Cancel
     - 100
     - Moving-return acceptance passed; second row skipped
   * - Forward follow-up
     - 200
     - Both rows complete without restart
   * - First reverse return Cancel
     - 100
     - Cancel arrived after motor stop; excluded from moving-return acceptance
   * - Reverse return Cancel with approach offset
     - 100
     - Moving-return acceptance passed; second row skipped
   * - Reverse follow-up
     - 200
     - Both rows complete without restart
   * - Forward capture Cancel and Recover
     - 28
     - Injected restoration failure recovered successfully
   * - Forward follow-up after Recover
     - 100
     - Complete without restart
   * - Reverse capture Cancel and Recover, retry
     - 28
     - Injected restoration failure recovered successfully
   * - Reverse follow-up after Recover
     - 100
     - Complete without restart

Ten internal camera reinitializations succeeded. No USB image-delivery failure
or excess filtered encoder count occurred in this matrix. Every run received a
distinct automatic acquisition ID while the editable ID stayed blank. The main
acquisition mode returned to its prior Z-stack setting when ownership was
released. Saved frame identity, row/height indices, planned positions, stream
IDs and receipt sequence were checked; the metadata retained its truthful
``camera_order_unverified`` timing quality. This audit does not turn host poll
timestamps into measured encoder timestamps or optically qualify the geometry.

Recorded Tiger Z positions stayed at 13473.3 micrometers throughout, a sampled
span of zero against the 2000 micrometer limit. The largest sampled return
excursion outside its commanded segment was 0.1 micrometer. These are sampled
controller readbacks, not continuous independent position metrology.

Afterward, the GUI closed cleanly, all axes reported idle, and the original
speeds, backlash and overshoot values were verified. Manual inputs were
restored to X=2, Y=3 and Z=22 without writing controller flash. Final positions
were X=-4195.6, Y=1739.5 and Z=13473.3 micrometers. No extra repositioning was
commanded. No production acquisition code changed for this requalification.

Return-cancel observations
--------------------------

Forward cancellation reached the model during a 2.5 micrometer post-scan
return correction. A subsequent position sample still reported the motor busy;
the first idle sample followed cancellation by 0.036 seconds. The bounded
return and setting restoration finished 1.566 seconds after cancellation.

The first reverse attempt delivered Cancel after the short correction had
already stopped. Its images and cleanup were valid, but it is excluded from
moving-return acceptance. A repeat placed the scan's approach point 100
micrometers from the initial X position, producing a 97.2 micrometer guarded
return. Cancellation arrived while that return was moving. The first idle
sample followed 0.957 seconds later; the return and setting restoration
finished 2.498 seconds after cancellation.

Both accepted moving-return tests retained a complete 100-frame first-row
attempt with no cleanup errors. Their slab-level results correctly recorded
``cancelled: true``, ``complete: false``, two expected sweeps and only one
executed attempt. No second row started. Neither return-cancel test issued
SCAN stop or HALT. Each was followed by a complete two-row, 200-frame scan in
the same GUI and model processes, without Recover or an application restart.

Capture Cancel and Recover
--------------------------

Each recovery case cancelled during frame delivery. After the real camera
capture stop, the harness raised one controlled exception before restoring
camera settings. The GUI disabled Preview and Acquire and enabled Recover.
Recover then retried restoration, verified cleanup and released ownership.
The next 100-frame scan completed without restarting the GUI or model.

The original partial-attempt records retained the injected ``restore_camera``
failure and consequent ``restore_polling`` failure. Separate recovery evidence
recorded ``cleanup_safe: true`` with no recovery error. Neither failure was
erased to make the cancelled attempt appear complete. Capture cancellation
issued SCAN stop and HALT, with one additional SCAN stop during reverse
recovery; all naturally completed and return-cancelled sweeps issued neither.

An isolated preflight refusal
-----------------------------

A later reverse recovery-test attempt was refused with ``Tiger Y is busy or
unreadable`` before creating acquisition outputs. Fresh readings showed Y
changed from 1739.7 to 1739.6 micrometers and Z remained at 13473.3 micrometers.
Three subsequent read-only preflights confirmed idle axes. The same-session
retry used the original safety checks; none was bypassed.

The original raw ``RS Y?`` reply was not captured. The cause remains unresolved:
these observations do not distinguish a transient servo busy indication from
an unexpected reply. If it recurs, capture the raw status response together
with position samples before changing the idle guard. A blocked preflight is
not counted as a successful acquisition or silently omitted from this record.

Retained evidence
-----------------

Local evidence is under
``/home/mindspan/Downloads/usb4-diagnostics/gui-return-cancel-20261203-0903``.
It includes the exact test configuration and calibration, harness scripts,
source revision, GUI events, model cancellation times, Tiger commands, camera
restart records, NI counter transitions, raw images and metadata, per-run
audits, and the final stage-setting readback. Desktop screenshots are local
diagnostics and are not distributed with the documentation.

These are engineering checks of the installed scope-only profile. They do not
qualify independent illumination inhibition, optical calibration, Yooka or
CoaXPress hardware, or indefinite USB reliability. Controlled cleanup failures
are distinct from reproducing the previously intermittent vendor USB hang.
