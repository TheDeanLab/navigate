.. _continuous_slab_implementation_history:

Continuous Slab implementation history
======================================

.. note::

   Dated checkpoints below preserve historical source revisions, failures and
   bench evidence. They are not current operating instructions. See
   :doc:`continuous_slab_acquisition`, :doc:`continuous_slab_reconstruction` and
   :doc:`continuous_slab_multiformat_qualification` for the current workflow and
   latest format qualification. The December 3
   :doc:`continuous_slab_return_cancel_qualification` records the later
   moving-return Cancel and same-session recovery retest at ``3a23bf405``.
   The December 4 :doc:`merge_qualification` records integration with
   ``develop``, eight-row geometry fixes and the subsequent hardware matrix.


- Saved: 2026-11-27.
- Last hardware/results update: 2026-12-04.
- Repository baseline reviewed for this plan: ``40834ba2e``.
- Status: phases 1–10 have the software implementation described below. Native
  pixel-saving execution now has an opt-in installed-profile backend with
  forward/reverse scope-only GUI and disk-writing qualification (see
  :doc:`native_raster_qualification`). A restricted physical encoder backend is connected to
  Window → Continuous Slab for the installed Tiger/NI/Quest setup: scope-only rows and
  heights at the nominal 100 ms interval. Stop/recovery verification, independent
  exposure reconciliation and production indexed writing are implemented. GUI hardware
  acceptance is recorded below; independent illumination inhibition, additional physical
  modes, optical quality and Fiji/BDV acceptance remain open.
- Purpose: preserve the implementation plan from the discussion and track incremental
  delivery.
- Current work: qualify remaining optical and illumination requirements, additional
  physical modes and viewer acceptance. The installed independent-row and native
  raster scope profiles have GUI acquisition and cleanup evidence. Native raster
  remains limited to one Quest camera, uniform Tiger X/Y rows and the documented
  row-SYNC input; see :doc:`native_raster_qualification` for tested geometry,
  recovery behavior, the successful post-fix upward-height retest, and the
  subsequent 2,400-frame repeated native stress matrix in both fast directions.
  Received camera thumbnails now have a separate, bounded Camera-tab display;
  see :doc:`gui_image_feedback` for behavior and qualification. This does not
  provide a reconstructed slab, MIP or tile mosaic during acquisition.
  General instrument profiles now provide explicit device/routing bindings and
  vendor-neutral stage/camera interfaces; see :doc:`instrument_configuration`.
  A USB image-delivery/SDK-stop hang recurred during that qualification;
  camera reinitialization has not eliminated this reliability limitation.
- Scope: continuous fast sweeps, slow-axis slab coverage, multiple physical sample
  heights, both encoder-triggered and cyclic DAQ timing, and calibrated reconstruction.
- Hardware: installed ASI Tiger with ``ENC_INT_2``, PXIe-6738/6612 and Hamamatsu
  ORCA-Quest 2. The December bench uses full-frame USB3 readout without a frame grabber.
  CoaXPress and future Prodrive Yooka 21F operation remain separate, unqualified
  targets.

This is an archived implementation and commissioning record. Dated phase checkpoints and their test totals below are
historical. The following commissioning record supersedes the earlier postponement of
all physical testing; it does not close unrelated acceptance gates.

.. _hardware-commissioning-and-next-gui-work--2026-12-02:

Hardware commissioning and next GUI work — 2026-12-02
-----------------------------------------------------

Tested configuration and scope
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The final passing bench runs used Navigate source ``4530ae0bb``, following the
installed-hardware fixes in ``e8c8ad59e``. The full chronological record, wiring, failed
attempts and artifact hashes are in the committed `microscope-systems hardware
journal <https://github.com/mindspanorg/microscope-systems/blob/c7e2715/journal/2026-12-02-continuous-slab-wiring.md#persistent-zero-corrections-and-sustained-retest-2026-12-02>`__.
These were engineering-harness acquisitions with a custom BigTIFF writer, not
acquisitions through Navigate's desktop service, coordinator or indexed writer.

- Host: ``protofactory02``, Linux ``7.0.0-44-generic``, NI 26.8 and Python ``nidaqmx``
  1.7.0; PXIe-1083 over the replacement Lenovo USB4 card, with the documented
  ``iommu=off`` workaround. This is evidence for this installed configuration, not
  general Linux/driver qualification.
- Motion: Navigate scan Z maps to physical Tiger X, card 1, axis ID 0; Tiger firmware
  3.60 with ``ENC_INT_2``. Encoder calibration is 100,000 counts/mm; divider 140 gives
  **1.400 µm mechanical spacing**. The initially requested approximately 1.398 µm and
  six lateral pixels at 233.7 nm (= 1.4022 µm) are not exactly this encoder lattice.
  Preserve the measured/quantized spacing in planning and metadata.
- Cadence: speed 0.013750 mm/s gives approximately **101.8 ms**, the tested setting for
  the nominal 100 ms request. This is not an exact or guaranteed minimum 100 ms
  interval. Quest exposure readback was approximately 10.0008 ms and readout
  approximately 56.5056 ms.
- Camera: ORCA-Quest 2 C15550-22UP, serial 000473, USB3, 4096 × 2304 MONO16. External
  positive-edge triggering; Timing Output 1 configured as positive Any-row exposure
  activity. SDK ring capacity 32 frames, writer pool eight frames.
- Only physical Tiger X was commanded. Physical Y and Z were monitored; the user's
  physical Tiger Z travel restriction remains at most 2 mm. Galvo/focus commands were
  skipped; AO0 was flat zero and unwired. Illumination output went to an oscilloscope.
  No sample illumination, optical reconstruction or independent hardware-inhibit
  behavior was qualified.

Installed routing used by these runs (confirm connector/cable pinouts before rewiring):

+------------------------+-------------------------------------------------------------+
| Signal                 | Route                                                       |
+========================+=============================================================+
| ASI encoder ÷ N        | T split to PXIe-6738 ``PXI1Slot4/PFI0`` and PXIe-6612       |
|                        | ``PXI1Slot3/PFI39`` (``ctr0``, encoder count)               |
+------------------------+-------------------------------------------------------------+
| Camera trigger         | 6738 ``port0/line0`` → T split to camera External Trigger   |
|                        | and 6612 ``PFI35`` (``ctr1``, trigger feedback)             |
+------------------------+-------------------------------------------------------------+
| Camera exposure active | Camera Timing Output 1 → 6612 ``PFI31`` (``ctr2``, exposure |
|                        | feedback)                                                   |
+------------------------+-------------------------------------------------------------+
| Illumination test TTL  | 6738 ``port0/line1`` → oscilloscope                         |
+------------------------+-------------------------------------------------------------+
| Inhibit request        | 6738 ``port1/line7``; unconnected in this bench, so it      |
|                        | provides no independent physical gate                       |
+------------------------+-------------------------------------------------------------+

The PXIe-6363 (``PXI1Slot2``) was present but unused. The 6738 generated 100 samples at
100 kHz per encoder event: a 1 ms waveform with a 100 µs camera trigger and 500 µs scope
pulse. Finite DO shared AO/SampleClock with retriggerable AO; 600 frames used exactly
60,000 AO and DO samples.

Endpoint, counter and return-position fixes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- ``e8c8ad59e`` accepts the installed Tiger's unlabeled individual SCAN-selector
  replies, restores the slow-axis selector before its saved SCANV positions, and accepts
  exact uint32 counter values returned as floats by NI's generic reader. Fractional,
  nonfinite and out-of-range counts remain errors.
- ``ScanProgram.expected_encoder_pulses`` checks the firmware's ``SCANR F?`` count after
  preparation and immediately before starting. A mismatch prevents motion. **Do not
  write SCANR F to force the desired count:** on this installed firmware it changed the
  endpoint without reliably producing the requested budget. A tested endpoint span is
  ``(N - 0.5) × 1.400 µm``, giving 839.3 µm for 600 events; this is an installed-system
  observation, not a replacement for count readback on other firmware.
- Autonomous completion requires both SCAN idle and the motor non-busy, followed by at
  least 0.5 s of stationary counter observation. Counts stayed fixed through natural
  deceleration/retrace. The bench used a 50 µm travel guard after a narrower guard
  rejected a prior reverse retrace; this is not a universal stage envelope.
- ``4530ae0bb`` changes scalar feedback-counter reads from an immediate attempt to a
  bounded 10 ms allowance per counter. Read failures still invalidate acquisition;
  counts are never substituted from output samples.
- The approximately 170 µm return detour was associated with ``OS X=-0.170800`` mm.
  Public backlash readback was zero while ``INFO X`` still reported 1,428 internal
  backlash counts. Reapplying ``BACKLASH X=0`` and ``OS X=0`` cleared both internal
  corrections. The cause of the original settings is unknown.
- Zero corrections were saved while card 1 was idle, **before** temporary acquisition
  settings, with ``1SS Z`` acknowledged as ``:A``. Public and internal values remained
  zero after serial reconnect and after both final acquisitions; other queried card
  settings were retained. This saves the card's current settings, not just those two
  parameters. **Cold power-cycle retention is still untested.** Capture runs must not
  save temporary scan settings to flash.

Sustained disk-writing results
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Both final runs at ``4530ae0bb`` completed autonomously, without a host-issued SCAN stop
or HALT. Each wrote an 11.325 GB uncompressed BigTIFF during acquisition; all 600 pages
were reopened and checked for sequence, shape and pixel checksum. The writer
synchronized to disk every ten frames and at close. Writing kept up with acquisition
(maximum queued depth one), at approximately 185 MB/s of image payload. These values
describe the bench writer, not the production save path.

+---------------------------------+---------+----------+----------+--------+----------+---------------+-----------+--------+
| Final run                       | Encoder | Trigger  | Exposure | Camera | Saved /  | First-to-last | Return    | Final  |
|                                 |         | feedback | feedback |        | checksum | copy          | excursion | return |
|                                 |         |          |          |        | verified |               | outside   | error  |
|                                 |         |          |          |        |          |               | commanded |        |
|                                 |         |          |          |        |          |               | segment   |        |
+=================================+=========+==========+==========+========+==========+===============+===========+========+
| Forward,                        | 600     | 600      | 600      | 600    | 600 /    | 60.985 s      | 0.0 µm    | 0.0 µm |
| ``forward-600-20261202-103311`` |         |          |          |        | 600      |               |           |        |
+---------------------------------+---------+----------+----------+--------+----------+---------------+-----------+--------+
| Reverse,                        | 600     | 600      | 600      | 600    | 600 /    | 60.996 s      | 0.0 µm    | 0.1 µm |
| ``reverse-600-20261202-103641`` |         |          |          |        | 600      |               |           |        |
+---------------------------------+---------+----------+----------+--------+----------+---------------+-----------+--------+

Return metrics use timestamped serial position samples, not independent high-bandwidth
metrology. Acceptance was ≤0.5 µm outside the commanded return segment and ≤0.3 µm
settled final error. The earlier approximately 170 µm detour was absent from the sampled
final trajectories. Copy duration is a host metric, not an exposure-timing measurement.
Earlier finite tests also matched counts for reverse 10 and both directions at 50 and
100 frames.

Retain the failures separately:

- ``forward-600-20261202-103018`` at ``e8c8ad59e`` failed on NI error -200474:
  encoder/trigger/exposure/camera counts reached 258, but only 257 frames were
  copied/saved. This led to the bounded-read fix. ``1SCAN X=80`` reported idle while the
  motor continued moving; a later explicit HALT stopped it. The bench now has an abort
  fallback, but that automatic fallback was not exercised by the passing runs and is not
  a qualified production stop implementation.
- ``reverse-600-20261202-103438`` matched all 600 counts and saved checksums with no
  return excursion, but its overall result remains failed: untouched Y readback shifted
  by 0.1 µm. No Y move was commanded; subsequent samples were stable and the cause is
  unresolved. The repeat passed the same checks without relaxing tolerances.

Local evidence root:
``/home/mindspan/Downloads/usb4-diagnostics/encoder-disk-zero-corrections/``. It
contains ``verification-summary.json``, ``failed-runs.json``,
``persist-20261202-102938.json``, ``return-traces.png``, both run directories, the
harness and ``artifact-sha256.json``. Raw images stay outside Git.

+---------------------------------------------+----------------------------------------------------------------------+
| Evidence file                               | SHA-256                                                              |
+=============================================+======================================================================+
| ``verification-summary.json``               | ``5df142db6b1fb8da10110537c99f815b56359b2914cbe0579f8441ab8623ee87`` |
+---------------------------------------------+----------------------------------------------------------------------+
| ``forward-600-20261202-103311/result.json`` | ``f67d996fbd169d227a6bb391a5209c458c719d2e1b79e903550f7a71ed6c0c60`` |
+---------------------------------------------+----------------------------------------------------------------------+
| ``reverse-600-20261202-103641/result.json`` | ``8c274d4c04e0bd011fe8f5796173d48e8fc570d5ed7e6638d4460e0032c76413`` |
+---------------------------------------------+----------------------------------------------------------------------+

.. _physical-gui-implementation--scope-only-installed-profile:

Physical GUI implementation — scope-only installed profile
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The earlier bench-only integration gap is now addressed by
```PhysicalEncoderBackend`` <src/navigate/model/physical_sweep.py>`__, selected through
```SlabAcquisitionService`` <src/navigate/model/slab_acquisition.py>`__ from **Window →
Continuous Slab**. The model supplies its existing camera, ASI stage and real NI DAQ;
the GUI does not open independent hardware connections. Synthetic acquisition remains
available. A camera readiness report or the word ``physical`` in a configuration is
insufficient: the installed profile and explicit scope-only confirmation must pass
preflight.

Implemented boundaries:

- **Verified stop and restore.** ```PreparedScan.stop()`` /
  ``restore()`` <src/navigate/model/devices/APIs/asi/asi_scan.py>`__ require valid motor
  non-busy replies and stable positions as well as SCAN idle. Replies that are missing,
  malformed or misframed do not establish safety. Bounded SCAN stop can escalate to HALT
  only with explicit controller-wide ownership; normal natural completion verifies
  stationarity without issuing a host stop. Failed verification retains the scan
  reservation. Serial stop recovery handles pending replies before trusting a subsequent
  status.
- **Installed profile.** The physical backend supports one encoder sweep, 2–600 frames,
  one camera/view/channel/row/height, Navigate Z → Tiger X, 1.400 µm mechanical spacing,
  full-frame Quest serial 000473, 10 ms requested exposure and the recorded 6738/6612
  routes. A 10 Hz request is visibly normalized in the frozen preview to 13.75 µm/s,
  approximately 101.8 ms per event. Slow/height targets must already match current
  positions; focus/galvo commands are excluded. A real ``NI`` DAQ configuration is
  required, even if camera and stage are already real devices.
- **Ownership.** Preparation verifies all Tiger axes idle, public/internal zero X
  corrections, camera format/readout, encoder calibration and firmware pulse budget.
  Stage polling is suspended and drained across device operations. Both model command
  dispatch and direct model mutation APIs reject competing operations while acquisition
  or recovery owns the devices. Direct Stop stages requests coordinated slab
  cancellation rather than an uncoordinated HALT. Other applications or physical
  joystick operation remain outside these process-owned guarantees.
- **Frame and disk integration.** The coordinator uses the production bounded threaded
  writer with 32 SDK buffers, eight owned frame buffers and a 1 GiB buffer budget.
  Independent exposure-feedback counts now accompany encoder, trigger and camera counts
  through observations, reconciliation and saved checkpoints. Required feedback cannot
  be inferred from output samples. Legacy manifests remain compatible when exposure
  feedback was not required. Natural completion waits for non-busy stationary motion,
  the quiet counter tail, bounded camera draining and writer completion. A separate
  position-finalization step verifies the requested return after device cleanup; a
  failed return invalidates the attempt.
- **Explicit recovery.** Cancel first attempts NI output closure and safe-value writes,
  then requests verified motion stop; cleanup failure retains ownership, partial images
  and errors. The GUI shows **Recovery required** when cleanup is unconfirmed. **Recover
  hardware** retries verified device cleanup without restarting acquisition or
  automatically moving an uncertain stage. Ownership is released only after backend
  verification and successful recovery evidence persistence. A device
  return-finalization failure can be recovered without repeating its move; unknown
  writer/coordinator ownership cannot be cleared merely because hardware cleanup
  succeeds.
- **Evidence.** ``hardware-evidence.json`` records final session state alongside the
  immutable manifest, journal and indexed Zarr data. ``hardware-recovery.json`` records
  the latest recovery result, error, timestamp and final hardware evidence separately
  from the original failed attempt. Failure to save the recovery record retains recovery
  state for retry. A failed directory reservation cannot overwrite another run's
  evidence.

The operating steps, required real-device configuration, checkbox and recovery workflow
are documented in
:doc:`continuous_slab_acquisition`. The
commissioning calibration is explicitly marked as **not an optical calibration**.
Scope-only output does not qualify a real illumination gate.

.. _physical-gui-hardware-acceptance--2026-12-02:

Physical GUI hardware acceptance — 2026-12-02
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Artifact root: ``/home/mindspan/Downloads/usb4-diagnostics/gui-encoder-20261202/``.
Tests invoke the real Tk Continuous Slab controls, actual model subprocess, model-owned
physical devices and production indexed Zarr writer. They do not substitute synthetic
camera, stage or DAQ devices. The user unlocked the desktop; the Acquisition, Preview
and Readiness panels were visually inspected. A dedicated preview-table style fixes low
contrast in the installed dark theme. Status and Cancel remain responsive while the
model worker runs; live camera image display and automatic reconstruction are still
separate work.

The initial complete GUI matrix, after integrating the camera's existing
``reinitialize_on_restart`` workaround, passed all five counts and every saved pixel
checksum:

+------------------------------+-----------------+-----------+-----------------+-----------------+
| GUI run                      | Encoder /       | Checksums | Actual host     | Sampled return  |
|                              | trigger /       |           | stop commands   | excursion /     |
|                              | exposure /      |           |                 | final error     |
|                              | camera / saved  |           |                 |                 |
+==============================+=================+===========+=================+=================+
| ``forward-10-restart-fixed`` | 10 / 10 / 10 /  | 10        | 0               | 0.0 / 0.0 µm    |
|                              | 10 / 10         |           |                 |                 |
+------------------------------+-----------------+-----------+-----------------+-----------------+
| ``reverse-10-restart-fixed`` | 10 / 10 / 10 /  | 10        | 0               | 0.0 / −0.1 µm   |
|                              | 10 / 10         |           |                 |                 |
+------------------------------+-----------------+-----------+-----------------+-----------------+
| ``forward-100``              | 100 / 100 / 100 | 100       | 0               | 0.1 / +0.1 µm   |
|                              | / 100 / 100     |           |                 |                 |
+------------------------------+-----------------+-----------+-----------------+-----------------+
| ``reverse-100``              | 100 / 100 / 100 | 100       | 0               | 0.1 / 0.0 µm    |
|                              | / 100 / 100     |           |                 |                 |
+------------------------------+-----------------+-----------+-----------------+-----------------+
| ``forward-600``              | 600 / 600 / 600 | 600       | 0               | 0.2 / 0.0 µm    |
|                              | / 600 / 600     |           |                 |                 |
+------------------------------+-----------------+-----------+-----------------+-----------------+
| ``reverse-600``              | 600 / 600 / 600 | 600       | 0               | 0.1 / 0.0 µm    |
|                              | / 600 / 600     |           |                 |                 |
+------------------------------+-----------------+-----------+-----------------+-----------------+

A review then added validation of the stopped camera's final receipt observation: a
successful SDK stop alone must not hide a failed transfer query or late frame. Both
sustained directions were repeated with source
``a61ad1b1845b3c6aecaa13814293b9171333bec2``:

+----------------------------+-------------+-------------+-------------+-------------+-------------+
| Final stopped-camera       | All five    | Saved       | Final SDK   | Actual host | Sampled     |
| validation run             | counts      | checksums   | count /     | stop        | return      |
|                            |             |             | issues      | commands    | excursion / |
|                            |             |             |             |             | final error |
+============================+=============+=============+=============+=============+=============+
| ``forward-600-final-stop`` | 600 each    | 600         | 600 / none  | 0           | 0.2 / +0.1  |
|                            |             |             |             |             | µm          |
+----------------------------+-------------+-------------+-------------+-------------+-------------+
| ``reverse-600-final-stop`` | 600 each    | 600         | 600 / none  | 0           | 0.0 / +0.1  |
|                            |             |             |             |             | µm          |
+----------------------------+-------------+-------------+-------------+-------------+-------------+

Each 600-frame run saved 11,324,620,800 uncompressed image bytes during capture. All
Zarr images were reopened, required valid-mask entries checked, and their SHA-256 values
compared with the owned pixels copied from DCAM before writer handoff. Normal completion
required exact encoder, trigger, exposure, camera and saved counts. Actual SCAN-stop and
HALT serial exchanges were separately traced; there were none in these normal
acquisitions. Return metrics use sampled serial positions, not independent
high-bandwidth metrology. The earlier ~170 µm detour was absent; measured excursions
were at most 0.2 µm in these runs.

Cancellation and recovery evidence:

- ``cancel-recovery-restart-fixed`` cancelled a 100-frame request after capture began.
  All five partial counts and saved checksums were **14**. The actual command trace
  recorded one SCAN stop and one HALT. A deliberately injected camera-restoration
  failure retained ownership; **Recover hardware** verified cleanup.
  Cancel-to-recovery-available was **6.012 s**, excluding the subsequent recovery
  action. ``hardware-recovery.json`` preserves its outcome separately from the original
  cancelled attempt. Subsequent 100- and 600-frame acquisitions in the same model
  session passed.
- ``cancel-recovery-final`` is an earlier successful injected-recovery check with 6.009
  s to recovery availability. These injections are not spontaneous camera restoration
  failures.
- **Later failed repetition, cleanup subsequently returned:**
  ``cancel-recovery-final-stop`` received no camera frames, so the test harness timed
  out before injecting a restoration fault. Cancel was requested through the real GUI.
  Progress continued through a 30 s drain, then cleanup stopped returning. Final
  persisted counts are **encoder 100 / trigger 100 / exposure 100 / camera 0 / saved
  0**. The stage completed naturally without a host stop. After cleanup returned, the
  final SDK observation remained zero frames with no receipt issues, and
  ``cleanup_errors`` was empty. The attempt remains **cancelled and incomplete**: its
  reconciliation records an expired abort-drain deadline and all 100 camera
  images/writes missing. Successful cleanup does not validate capture.
- **Native stack and eventual release:** The supplied
  ``stalled-model-native-stack.txt``, thread 5 (LWP 722921), shows ``ioctl`` through
  ``libusb``, ``LIBUSB::receive_ack``, ``u3v_write_packet``, ``setup_acquisitionstop``
  and ``on_abort_capture`` in Hamamatsu's USB acquisition libraries. This places the
  wait in the vendor USB acquisition-stop path. The trace was limited to 20 native
  frames and ``py-bt`` was unavailable, so it does not establish the exact public DCAM
  call or Python caller. The stack file timestamp was **12:44:38.724**, a kernel USB
  reset was logged at **12:44:39**, and cleanup returned at **12:44:42** (local time).
  These events are correlated; they do not prove that attaching the debugger fixed the
  stall. The old GUI then closed cleanly. A new GUI/model session loaded containment
  source ``d76354bc3``; its controlled-delay recovery and capture results are recorded
  below. The underlying USB frame-transfer/restart reliability remains unresolved.

Follow-up at containment source ``d76354bc3``:

- ``containment-pending-stop`` deliberately held the stop worker **before** its native
  SDK call. The real GUI cancelled a 100-frame request at **14** matched encoder,
  trigger, exposure, camera and saved frames; all 14 saved checksums matched. One SCAN
  stop and one HALT were traced. Recovery became available **9.016 s** after Cancel,
  including stage cleanup and the five-second camera wait. The first Recover retained
  ownership with ``cleanup_safe=false``, one stop attempt and the same native thread.
  After releasing the hold, the SDK stop/final-receipt operation returned in
  approximately **72 ms** and the second Recover verified cleanup, still with one stop
  attempt. The injected hold lasted **11.066 s**. The cancelled attempt remains
  incomplete; recovery success is recorded separately. This tests application
  containment around real hardware, not recovery from a reproduced vendor USB hang.
- ``containment-recovery-reverse-100`` then passed in the **same model process**: all
  five counts and saved checksums were 100, final SDK count was 100 without receipt
  issues, and no SCAN stop/HALT was sent. Sampled return excursion was 0.3 µm with final
  error −0.1 µm.
- ``containment-forward-10-repeat`` and ``containment-reverse-10`` each matched all five
  counts and 10 saved checksums with no host stop. Final camera counts were 10 without
  receipt issues. Sampled return excursions were zero, with final errors 0.0 and +0.1 µm
  respectively.
- ``containment-forward-600`` and ``containment-reverse-600`` then each matched **600
  encoder / trigger / exposure / camera / saved** and all **600 saved image checksums**.
  Final camera counts were 600 without receipt issues; each camera-stop operation
  completed in one attempt. Neither run sent a SCAN stop or HALT. Forward/reverse
  sampled return excursions were **0.1 / 0.0 µm** and both final return errors were
  zero. Both used nominal 100 ms operation (approximately 101.8 ms actual) and
  scope-only illumination. The test GUI and model then closed cleanly, releasing their
  device connections.

Retained failures and corrective changes:

- ``containment-forward-10``, the first capture in the new model process, failed with
  **12 encoder / 12 trigger / 12 exposure / 11 camera / 10 saved**. All 10 saved
  checksums matched; the single camera-stop operation returned in about 72 ms and
  cleanup completed. The final camera count was 11. AO/DO generated 1,100/1,000 samples.
  The identical immediate repeat passed, so this remains an intermittent observation,
  not proof of an endpoint/deceleration defect. The final counters are cumulative,
  sequential reads, and were repolled during finish/close; they do not locate the extra
  edges precisely in time. Further diagnosis should record counters around stationary
  verification and inhibit changes, together with scope traces of encoder, trigger and
  exposure. Do not change endpoints or discard edges merely to make reconciliation pass.
  The evidence's ``host_stop_issued=true`` means the stop path was requested; the actual
  serial trace contains no stop command because the stage was already idle. No automatic
  return was performed after this failure.
- ``reverse-10-final``: encoder 10, trigger 10, exposure 9, camera/saved 0. The
  integration bypassed the camera's configured USB restart workaround. The backend now
  reinitializes the existing DCAM session before configuring and arming subsequent
  captures; repeated captures above passed. The later stall remains a separate
  unresolved observation.
- The first stage-stop test encountered a stale acknowledgement after HALT. Serial
  deadline handling and quiet-drain resynchronization were corrected;
  ``stop-20261202-112502.json`` then verified one SCAN stop, one HALT, stable position
  and restored settings. Failed evidence remains retained.

The ordinary user launcher is
``/home/mindspan/.navigate/scope-only-encoder/launch-scope-slab.sh``. It uses the normal
Navigate entry point and seven explicit configuration files, without the test harness or
fault injection. Its experiment preset loads the commissioning calibration, a forward
10-frame request at nominal 100 ms and 10 ms exposure. Scope-only confirmation is
deliberately unchecked and the new output folder is blank. Launch, open **Window →
Continuous Slab**, confirm the scope wiring, choose an unused output directory, Preview
and Acquire. Normal ``~/.navigate/config/configuration.yaml`` remains the existing
Synthetic-DAQ profile. Alternate-profile exit still uses Navigate's existing shared
experiment save location; the launcher reloads its explicit preset on the next launch.
Do not launch a second instance while an acquisition or unresolved cleanup owns the
devices; the earlier stalled session has now finished cleanup and closed. The
commissioning calibration is not an optical calibration; update/recheck slow and height
coordinates after any manual stage moves.

Software validation for this implementation:

- Final affected-file check at ``a61ad1b18``: **462 passed**, including stop, backend,
  service, ledger, manifest, coordinator and GUI tests; Black checked all 21 modified
  Python files and ``git diff --check`` passed.
- The broader run started before the final source freeze and finished with **6,122
  passed, 3 failed, 8 skipped, 26 deselected** in 982.20 s. Two failures exposed
  generic-camera readiness/status regressions; these are fixed and the
  service/Yooka/controller recheck passed **194 tests**. The third failure referenced a
  stale loaded test body while its file was being rewritten; the final physical-backend
  tests passed in the frozen-source check. This is not described as a clean broad-suite
  pass.
- The fresh broad run finished with **6,139 passed, 8 skipped, 26 deselected** and 1,054
  warnings in **1,007.55 s**. All three prior failures passed in this run. The final
  worker-start-failure case was added after broad collection and passed in the separate
  **42-test** backend recheck. This is a clean pass of the selected suite, not of the
  excluded environment-dependent cases.
- The broad run excluded the two modules containing seven previously reproduced
  environment failures: popup input-grab tests and a synthetic-galvo fixture requiring a
  local ``Mesoscale`` configuration. The command used ``PYTHONPATH=src``, disabled
  coverage/addopts and selected ``not hardware and not integration``.
- The acquisition RST guide parses without warnings and its YAML configuration fragment
  was validated. The user's pre-existing GUI configuration edit is byte-for-byte
  unchanged and excluded from commits.

Stable completed-run metadata is indexed by ``verified-artifact-sha256.json``. At this
checkpoint:

+---------------------------------------+----------------------------------------------------------------------+
| Evidence index                        | SHA-256                                                              |
+=======================================+======================================================================+
| ``verification-summary.json``         | ``7ccc0393440103c97327a47d353991936bf41175e731d3ea0f4e31b8e2b594d3`` |
+---------------------------------------+----------------------------------------------------------------------+
| ``verified-artifact-sha256.json``     | ``ac15892d866e8ed002f5650a3bbd189f0f5f986f066c245060769dc6fbeeb445`` |
+---------------------------------------+----------------------------------------------------------------------+
| ``containment-followup-summary.json`` | ``924c2b1216f71712d5544002cf073db53274e3401b97bb8a05f0a3cfc32a45d3`` |
+---------------------------------------+----------------------------------------------------------------------+
| ``containment-followup-sha256.json``  | ``0793a098ba517294816d7e9a4543908f817e36117bf80c1eb2e12eec9778d611`` |
+---------------------------------------+----------------------------------------------------------------------+

The separate ``containment-followup-summary.json`` and
``containment-followup-sha256.json`` preserve the later diagnosis, controlled
pending-stop test, both passing and failed follow-up acquisitions, exact source and
harness hashes, and independent saved-pixel verification. Historical index files above
are unchanged. ``containment-pending-stop-audit.json`` records the single retained
operation and both recovery attempts. The follow-up source is
``d76354bc3c5e539e5ac8a1d5a39e791938f583b1``; the checkout during testing was
``3a49b7730b5c8f1858b21e6de4cafda1e8e9c474``, with no subsequent source edits.

``verification-summary.json``, per-run ``independent-verification.json``, ``*-ui.json``,
``stop-commands.jsonl``, ``hardware-evidence.json``, recovery records, source hashes and
software logs remain in the artifact root. Raw images stay outside Git. The controlled
pending-stop test above supplies physical application-containment evidence. Software
containment in ``d76354bc3`` retains one native stop/final-receipt operation with a
five-second wait, blocks other camera access while it remains pending, and requires
explicit recovery to acknowledge completion. A late completion cannot release buffers or
ownership by itself. Failed thread startup is retryable. Quiet abort draining now also
handles natural NI completion with missing camera frames without fabricating counts. All
**42 backend tests** passed; the combined affected-file recheck passed **537 tests**
before the final worker-start-failure test was added. The fresh broad regression result
is retained in ``full-regression-frozen.log``; the final backend recheck is in
``final-backend-42.log``. These are software tests; the earlier stalled process finished
cleanup using its older code. The controlled delay in the new session does not reproduce
that vendor failure. Native NI cleanup and other camera property/buffer operations are
not claimed to have universal time limits.

.. _follow-up-usb--extra-edge-investigation--2026-12-02:

Follow-up USB / extra-edge investigation — 2026-12-02
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The underlying intermittent faults are **not fixed or qualified as resolved**. The
follow-up adds two-second detection of exposure feedback without camera frame-count
progress, preserving actual counts and entering the existing verified abort/recovery
path. It does not reset a busy SDK connection, fabricate frames, or impose a time limit
on a blocked native call. Completion evidence now records NI snapshots before stationary
verification, before finish, and after finish. A separate decimal-boundary bug in scope
preflight was fixed: a measured Y offset of exactly 0.3 µm was rejected by binary
rounding. The comparison retains the 0.3 µm tolerance with a 1e-9 µm rounding allowance;
offsets of 0.31 µm still fail.

- ``diagnosis-first-10`` passed all counts and saved checksums. A following short
  reverse test delivered 10 images, but the model segfaulted during diagnostic SIGUSR1
  stack collection (kernel timestamp 13:08:34); no successful completion is claimed. The
  diagnostic signal hook was removed before further testing.
- ``watchdog-forward-600`` passed all five counts and 600 saved checksums with no host
  stop. Counter snapshots remained 600 through stationary verification and NI finish.
  Sampled return excursion was 0.1 µm, final error zero. The planned reverse run was
  blocked before motion by the decimal-boundary issue above.
- After that fix, ``investigation-final-forward-600`` **reproduced the edge fault during
  motion**, before finish or inhibit changes. Near 13:14:31 the counters diverged from
  matching values around event 447; a further burst occurred near 13:14:42. Final counts
  were **601 encoder / 599 trigger / 595 exposure / 592 camera / 592 saved**; all 592
  saved checksums passed. AO and DO generated 59,400 samples each. The attempt correctly
  failed, sent one SCAN stop and one HALT, and completed cleanup without errors. No
  automatic return followed. The reverse continuation was stopped pending investigation.
  This disproves an exclusively end-of-scan/deceleration explanation for this
  recurrence, but sequential counter observations cannot distinguish electrical glitches
  from real rapid encoder pulses without waveform measurements.
- With acquisition closed and the stage stationary, a separate test toggled only the
  unwired PFI7 inhibit 200 times. All three counters stayed zero during the baseline,
  one-second idle observation and transitions. Camera capture and AO/DO waveform
  generation were inactive; this does not reproduce active-scan loading or qualify
  signal integrity.
- Camera USB runtime power control was already ``on`` / ``active``. No autosuspend
  workaround was applied. The earlier zero-image USB delivery fault did not recur in
  these completed captures; its root cause remains open.
- The user connected a Tektronix MSO24; Linux enumerated it at 13:15:13 as
  ``/dev/usbtmc0``, after the recorded counter bursts. Access is currently root-only.
  Device access and simultaneous encoder/trigger/exposure waveform capture are the next
  steps. No scope-derived electrical result is claimed yet.

Validation: **229 focused tests passed** after the final comparison fix; a related
DAQ/ASI/camera/frame/writer selection passed **1,006 tests, 10 deselected** before that
comparison-only change. Black and whitespace checks pass. This is not a new full-suite
run. Raw transition logs, failed attempts, image checksums and
``inhibit-coupling-result.json`` remain under the existing commissioning artifact root.
The user's GUI configuration edit remains unchanged and uncommitted.

.. _connected-scope-repeat--2026-12-02:

Connected-scope repeat — 2026-12-02
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The user reported that a connection may have been bumped during the earlier bursts, and
connected the MSO24 over USB. Access is now working (firmware 2.14.3.2448). Only
illumination TTL was connected, by direct BNC cable. The scope's existing external
attenuation was 10×; it was corrected to 1× with 1 MΩ input termination retained.

``stable-wiring-forward-600`` completed stage motion naturally but observed **599
encoder / trigger / exposure / camera / saved** events. All 599 saved checksums passed.
Counts were already 599 before stationary verification and before NI finish, and stayed
there afterward; both waveform tasks generated 59,900 samples. Final camera count was
599 without receipt issues. Cleanup completed without errors and no SCAN stop/HALT was
transmitted. The attempt correctly remains failed/incomplete; no automatic return or
subsequent reverse run was performed. This observation does not show USB image loss, and
neither it nor the earlier bursts establish a root cause.

A short CH1 capture (``stable-wiring-scope.bin`` and its JSON preamble) contains one 500
µs illumination pulse. After correcting the historical 10× display factor for the
confirmed direct cable, its low/high medians are 0/5 V, with brief extrema −3.04/+6.4 V
and smaller pre-pulse transients. These observations are at the scope input, not at the
encoder or camera receivers. A later long capture contained only idle noise under AUTO
triggering and is explicitly marked invalid for pulse timing; its threshold crossings
are not physical pulse counts. The capture helper now requires NORMAL triggering and
rejects insufficient signal amplitude.

Acquisition is stopped pending tees to CH2 encoder, CH3 camera trigger and CH4
exposure-active, preserving the existing device connections and CH1 illumination.
Four-channel capture is needed to locate missing or extra events; no electrical fix or
successful final forward/reverse qualification is claimed. Tektronix's `2 Series
programmer
manual <https://download.tek.com/manual/2-Series-MSO-Programmer_077177604.pdf>`__ was
used for the USB and waveform-query interface. No production source changed in this
repeat.

.. _four-channel-capture-and-filtered-input-commissioning--2026-12-02:

Four-channel capture and filtered-input commissioning — 2026-12-02
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

With acquisition stopped, the user teed CH2 to the encoder, CH3 to camera external
trigger and CH4 to Timing Output 1 exposure-active, keeping CH1 on illumination and all
existing device connections intact. All four inputs use direct BNC cables, 1×
attenuation, DC coupling and 1 MΩ termination. Signals are measured at the tees, not
independently at every receiver.

The unfiltered ``four-channel-forward-10`` GUI attempt passed all five counts, all ten
saved checksums and natural completion with zero actual host stops. Its simultaneous
scope capture measured two normal events: encoder high widths 146/116 µs, camera
triggers 100 µs, illumination gates 500 µs and exposure-active high widths 18.295 ms.
The exposure-active envelope is not the configured per-row exposure time (camera
readback about 10.0008 ms). Encoder-to-trigger latency was about 10–11 µs and
encoder-to-illumination about 200 µs. A short normal-event capture cannot establish
whole-sweep electrical integrity.

Added optional ``EncoderProgram.input_filter_ns``, default zero. The installed
scope-only profile requests **5120 ns** on the 6738 AO encoder start trigger and all
three 6612 count inputs. Every enabled/width readback must match after task commit. The
serialized program records nonzero filtering; legacy zero programs retain their original
serialized identity. Invalid widths and widths that would reject the programmed camera
feedback pulse are refused. Other profiles do not acquire a filter implicitly. NI
documents filtering for these inputs in the `6738/6739
manual <https://docs-be.ni.com/bundle/ni-6738-6739-features/raw/resource/enus/375140b.pdf>`__,
`6738 specifications <https://download.ni.com/support/manuals/375391a.pdf>`__ and `6612
specifications <https://download.ni.com/support/manuals/374074b.pdf>`__.

This is a pulse-qualification mitigation, **not a demonstrated root-cause fix**. Counts
with filtering enabled are filtered event counts, not raw edge counts. Valid source
pulses must satisfy both high/low duration requirements. The filter cannot repair absent
source events or USB image delivery. The filtered short capture showed encoder high
widths 138/24 µs, 100 µs camera pulses and 500 µs illumination. Trigger latency
increased to about 15 µs and illumination latency to about 205 µs. The scope captured
ordinary pulses only; the narrowest observed valid pulse across the short records was 23
µs. Requalify different wiring/rates.

A subsequent pulse-width-triggered record, ``filtered-reverse-narrow``, captured
falling-edge rebounds on CH2 and CH3 at 0.8 ns/sample. At the **2.5 V analysis
threshold**, the additional positive intervals were approximately **13.6 ns** (encoder)
and **8.8 ns** (camera trigger). The scope's trigger-level readback was 2.48 V. Both
traces begin high, fall, briefly rebound, then settle low; these are not additional 100
µs commanded camera pulses. CH4 remained exposure-active. `The captured transition
plot <../../images/continuous_slab_encoder_rebounds.png>`__ shows both rebounds.
This is electrical ringing at the scope tees, not proof of extra edges recognized by the
NI/camera receivers: their thresholds/hysteresis differ, and the tees can affect the
waveform. It neither identifies the source nor explains the earlier 599-event
source-shortfall attempt. No cable termination was changed to 50 Ω.

Initial filtered GUI results:

+--------------------------+----------------------+-----------------+----------------------+
| Attempt                  | Encoder / trigger /  | Saved checksums | Outcome              |
|                          | exposure / camera /  |                 |                      |
|                          | saved                |                 |                      |
+==========================+======================+=================+======================+
| ``filtered-forward-10``  | 10 each              | 10              | Complete, natural    |
|                          |                      |                 | completion, no host  |
|                          |                      |                 | stop, no sampled     |
|                          |                      |                 | return excursion     |
+--------------------------+----------------------+-----------------+----------------------+
| ``filtered-forward-600`` | 600 each             | 600             | Complete, natural    |
|                          |                      |                 | completion, no host  |
|                          |                      |                 | stop, no sampled     |
|                          |                      |                 | return excursion     |
+--------------------------+----------------------+-----------------+----------------------+
| ``filtered-reverse-600`` | 600 each             | 600             | Capture/counts       |
|                          |                      |                 | passed, but return   |
|                          |                      |                 | crossed its          |
|                          |                      |                 | commanded segment;   |
|                          |                      |                 | retained as failed   |
+--------------------------+----------------------+-----------------+----------------------+

The reverse return moved from −1494.1 µm toward the original −2335.8 µm and was sampled
at −2338.8 µm while busy. The unchanged 0.5 µm segment guard rejected that roughly **3
µm** excursion. No SCAN stop or HALT was sent in the attempt; subsequent explicit GUI
Recover verified cleanup without retrying the return. This is much smaller than the
historical 170 µm correction, but is not a successful return. All 600 saved images and
the final SDK count were correct.

Approach/return moves now temporarily cap Tiger X at **0.1 mm/s**, preserving any lower
pre-existing speed. Readbacks gate motion and verify restoration; failed moves retain
the saved speed for recovery after a confirmed stop. The move deadline includes
distance/speed plus five seconds. Existing position and excursion tolerances, scan
speed, saved zero B/O corrections, and flash settings are unchanged. Software tests
cover normal restoration, failed-return recovery, refused speed readbacks and the
travel-time allowance. A fresh GUI preview subsequently rejected a stationary Y offset
of 0.4 µm; the local commissioning Y reference was refreshed from −4735.3 to −4734.9 µm
using a fresh read, without moving Y or widening the tolerance. Physical Z remained
3072.4 µm.

Final source-frozen GUI pair with filtering and the temporary move-speed cap:

+--------------------------------+----------------+-----------------+----------------+----------------+
| Attempt                        | Encoder /      | Saved checksums | Return         | Actual host    |
|                                | trigger /      |                 | excursion /    | stop           |
|                                | exposure /     |                 | final error    |                |
|                                | camera / saved |                 |                |                |
+================================+================+=================+================+================+
| ``filtered-final-reverse-600`` | 600 each       | 600/600         | 0.0 / 0.0 µm   | None           |
+--------------------------------+----------------+-----------------+----------------+----------------+
| ``filtered-final-forward-600`` | 600 each       | 600/600         | 0.0 / 0.0 µm   | None           |
+--------------------------------+----------------+-----------------+----------------+----------------+

Both attempts completed naturally and closed the production Zarr writer without cleanup
errors. The reverse run began in a fresh GUI/model process; the forward run exercised
camera reinitialization in the same process. Final stopped-camera counts were 600 with
no receipt issues. Each saved 11,324,620,800 raw image bytes. The reverse approach and
long return both read back 0.1 mm/s; all speed restorations passed. Serial return
samples establish these reported values, not independent high-bandwidth position
metrology. No Y or physical Z movement was commanded. The final fresh read was Tiger X
−2338.1 µm, Y −4734.9 µm, Z 3072.4 µm. The ordinary local scope-launch profile's
stationary Y reference was also refreshed with its previous calibration file backed up.

The final forward waveform record again showed 100 µs camera pulses, 500 µs
illumination, approximately 15 µs encoder-to-trigger and 205 µs encoder-to-light
latency; the two encoder highs were 27/23 µs. These records do not qualify every pulse
or every receiver. The earlier zero-image USB failure did not recur. Kernel logs retain
camera USB resets around the existing restart workaround and ``usbfs`` interface-claim
warnings; no vendor-level repair is claimed. The original USB stall, missing source
event, and attribution of electrical ringing remain open. Acquisition and the GUI/model
were closed cleanly after validation; the scope is stopped on its final four-channel
capture with 1 MΩ inputs.

Current software validation with ``PYTHONPATH=src``, coverage/addopts disabled: **599
DAQ/backend tests passed**; **584 related motion/camera/coordinator/frame/ writer tests
passed, 10 deselected**. Black passed for all five changed Python files; the RST guide
parsed without warnings (syntax highlighting disabled for the parser-only check);
``git diff --check`` passed. These focused regressions are separate from the historical
broad suite and the physical runs above. The user's existing ``gui_configuration.yml``
edit is unchanged and excluded.

Frozen evidence, source, harness, waveforms, verification records and software logs are
under ``four-channel-investigation-frozen/`` in the existing artifact root. Its
``sha256.json`` digest is
``0624a186b448d2c054651cce4e794bc2bbd2911c3c3f2531f56d6dd27ecb29f0``. The frozen
``summary.json`` separates the failed return from the successful final pair. Raw Zarr
images remain in the original run directories outside Git; the transition plot is
included in the repository for review.

.. _repeated-gui-restart-stress-test--2026-12-02:

Repeated GUI restart stress test — 2026-12-02
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

With acquisition source unchanged at ``79fb20780d008f11c043d2ec9cbdf423139e80c6``,
completed **20 consecutive alternating GUI scans in one model process**. The actual
Continuous Slab controls drove the physical backend and production Zarr writer. No
failure injection, recovery, application restart, or source change was used during this
matrix. Nominal interval remained 100 ms (installed cadence about 101.8 ms), exposure 10
ms, spacing 1.400 µm, and illumination scope-only. The existing 5.12 µs input filters
and temporary approach/return speed cap stayed enabled. These are filtered feedback
counts, not raw electrical edge counts.

+---------------------+------+----------------------------+----------------------------+
| Direction / length  | Runs | Encoder / trigger /        | Independently verified     |
|                     |      | exposure / camera / saved  | images                     |
|                     |      | per run                    |                            |
+=====================+======+============================+============================+
| Forward, 100 frames | 8    | 100 each                   | 800                        |
+---------------------+------+----------------------------+----------------------------+
| Reverse, 100 frames | 8    | 100 each                   | 800                        |
+---------------------+------+----------------------------+----------------------------+
| Forward, 600 frames | 2    | 600 each                   | 1,200                      |
+---------------------+------+----------------------------+----------------------------+
| Reverse, 600 frames | 2    | 600 each                   | 1,200                      |
+---------------------+------+----------------------------+----------------------------+

All **4,000** saved full-frame images passed independent SHA-256 verification. A final
audit additionally checked unique contiguous camera ordinals, saved validity masks,
signed directions in each manifest, scope-only/filter settings, and final SDK counts.
Total raw pixel data: **75,497,472,000 bytes** (75.5 GB). The matrix took approximately
**18.8 minutes**, including setup, restarts, returns and independent disk checks.

- **19/19 camera reinitializations returned successfully**, all in the same model PID.
  Measured durations were **3.8666–3.8700 s**.
- All **20 camera-stop/final-receipt operations** returned in **72.13–72.64 ms**,
  without pending-stop recovery or receipt issues.
- All scans completed naturally with **zero actual SCAN stop/HALT commands**, no cleanup
  errors and no recovery requests.
- Maximum sampled return excursion outside the commanded segment was **0.0 µm**; maximum
  absolute settled return error was **0.2 µm**. These remain serial samples, not
  independent high-bandwidth position measurements.
- Fresh idle position reads preceded previews. Only the local commissioning stationary-Y
  reference was refreshed when needed; no Y/Z move or tolerance change was introduced.
  Final Tiger X/Y/Z were −2338.4/−4735.0/3072.4 µm.
- The **USB image-delivery failure did not recur**. Kernel logs contained the existing
  restart-associated USB resets/interface-claim warnings, but no new timeout, segfault
  or IOMMU fault matched the stress interval. This finite passing matrix does not
  establish a vendor-level root cause or universal restart reliability.

The GUI/model closed cleanly after the final audit. No production code changed, so the
prior software regression results are not relabeled as a new test run. The user's
pre-existing GUI configuration edit remained unchanged.

Artifacts are retained at
``/home/mindspan/Downloads/usb4-diagnostics/gui-restart-stress-20261202-134539/``.
``stress-audit.json`` contains the aggregate and per-run results;
``stress-summary.json`` preserves each five-count/checksum result. Restart and
camera-stop traces, GUI evidence, kernel logs, configuration, harness and run metadata
are copied into ``frozen-evidence/``, with index SHA-256
``5ac3ac1fbdad501d8bac9265841b75de68197dec72ddaa8ca4134e09ee52b24b``. Raw Zarr images
remain in the original run directories outside Git. Acquisition was stopped and devices
released at the end of the test.

.. _forwardreverse-gui-cancel-and-recover--2026-12-02:

Forward/reverse GUI Cancel and Recover — 2026-12-02
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Tested eight consecutive physical GUI cases in one Navigate/model process (PID 3324259),
with checkout ``65692880dc5a9681772b3b1598563b01934646fd`` and acquisition code
unchanged from ``79fb20780``. Nominal 100 ms cadence, 10 ms exposure, disk writing,
scope-only illumination, 5.12 µs feedback filtering and the existing approach/return
speed cap were retained. Each cancellation was requested after at least 25 received
frames of a planned 600-frame sweep. Every cancellation or recovery was followed by a
new 100-frame sweep in the same direction, without restarting Navigate.

+--------------------+--------------------+--------------------+--------------------+
| Cancel test        | Preserved encoder  | Cleanup / Recover  | Subsequent         |
|                    | / trigger /        |                    | complete scan      |
|                    | exposure / camera  |                    |                    |
|                    | / saved            |                    |                    |
+====================+====================+====================+====================+
| Normal forward     | 28 each            | Automatic verified | 100 each, all      |
|                    |                    | cleanup in 6.51 s; | checksums verified |
|                    |                    | Recover correctly  |                    |
|                    |                    | disabled           |                    |
+--------------------+--------------------+--------------------+--------------------+
| Normal reverse     | 28 each            | Automatic verified | 100 each, all      |
|                    |                    | cleanup in 6.41 s; | checksums verified |
|                    |                    | Recover correctly  |                    |
|                    |                    | disabled           |                    |
+--------------------+--------------------+--------------------+--------------------+
| Forward with       | 27 each            | Recover available  | 100 each, all      |
| one-shot camera    |                    | at 5.81 s; cleanup | checksums verified |
| restoration        |                    | verified by 7.12 s |                    |
| failure            |                    | from Cancel        |                    |
+--------------------+--------------------+--------------------+--------------------+
| Reverse with       | 27 each            | Recover available  | 100 each, all      |
| one-shot camera    |                    | at 5.81 s; cleanup | checksums verified |
| restoration        |                    | verified by 7.02 s |                    |
| failure            |                    | from Cancel        |                    |
+--------------------+--------------------+--------------------+--------------------+

The recovery cases deliberately raised one exception **after camera capture had stopped,
before camera-settings restoration**. This exercised the real Recover button and
retained ownership; it did not simulate or reproduce a blocked USB/SDK call. Before
Recover, both Preview and Acquire were disabled. After Recover,
``hardware-recovery.json`` confirmed safe cleanup without an error, Recover became
disabled and Preview became available. The original cancelled attempts and their
injected cleanup errors remain intact; recovery does not relabel partial data as a
complete sweep.

All **510 saved images** passed independent checksums. The final audit also checked
unique contiguous frame identities, validity masks, manifest direction, all five counts
and final stopped-camera counts. All four new scans completed naturally with no
host-issued stop and no cleanup error. They had maximum sampled return excursion and
final absolute return error of approximately 0.1 µm. These position observations are
serial samples, not independent high-bandwidth metrology.

Each cancellation sent one ``1SCAN X=80`` and one ``HALT``, as required by verified stop
escalation. Command submission traces place SCAN stop 0.053–0.266 s and HALT 1.514–1.728
s after the harness submitted Cancel; these are host-command times, not electrical
shutdown measurements. No cancelled attempt initiated an automatic return. All eight
native camera-stop/final-receipt calls returned in 72.20–72.38 ms, one operation per
attempt; Recover did not repeat an already confirmed camera stop. All seven intervening
camera reinitializations succeeded. No USB image-delivery failure was observed.

One test-harness assertion initially misclassified pre-scan approach samples in the
existing ``return_samples`` evidence field as an automatic post-cancel return.
Inspection showed that the reverse samples ended at the scan start and that no
``return_start_um`` was recorded. The assertion was corrected to check whether a return
actually started; the original harness/summary were retained. Testing resumed in the
same Navigate process. No production code was changed or software regression suite rerun
for this hardware-only qualification.

Fresh idle reads set the local commissioning reference to the user's current stage
location before the matrix. Tiger Y and Z were not commanded to move. Initial X/Y/Z were
−3159.1/−6221.4/3069.2 µm; final X/Y/Z were −2378.3/−6221.4/3069.2 µm. Cancellation
intentionally preserves the stopped position, and the subsequent complete scans return
to their own starting positions. The GUI/model closed cleanly after the final audit.

Evidence is retained at
``/home/mindspan/Downloads/usb4-diagnostics/gui-cancel-recover-20261202-162244/``.
``cancel-recover-audit.json`` summarizes all eight cases; ``stop-latency-audit.json``
records command timing. The frozen harness, UI states, recovery records, metadata, logs
and per-run verification are indexed under ``frozen-evidence/``, with ``sha256.json``
digest ``c00f33605b34e1d9276c23b2c1cbf4f82a7043a51d72d760920dfd9716a242a4``. Raw Zarr
images remain outside Git. The user's pre-existing GUI configuration edit remained
unchanged.

.. _multi-row-and-multi-height-gui-implementation--2026-12-02:

Multi-row and multi-height GUI implementation — 2026-12-02
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The physical adapter now executes the existing GUI's frozen row/height plan, with one
Quest view/channel, encoder timing, 2–600 frames **per sweep**, nominal 100 ms
(installed approximately 101.818 ms), 10 ms exposure, production indexed Zarr writing,
and scope-only illumination. Navigate ``z/y/z2`` map to physical Tiger ``X/Y/Z``.
Forward, reverse and Alternate rows plans share this path; physical resume, multiple
channels/views, focus, cyclic and native raster remain blocked. No remote push is
requested for this change.

Before any motion, every sweep's fast envelope and row/height target is checked against
calibration and configured travel limits. X/Y have no added 2 mm cap. The entire planned
physical Z range, including its starting position, must fit in 1,999 µm plus 0.5 µm
monitoring margin at each end. This is a maximum excursion window, not cumulative
travel. No Z return is attempted after cancellation. Keep calibrated absolute Z bounds
appropriate to the actual specimen/setup.

Between sweeps, the prior writer and devices must finish verified cleanup. Row/height
motion occurs with the camera stopped and NI tasks closed, uses a checked speed of at
most 0.1 mm/s, and requires idle/settled target readback. The controller's existing Y/Z
speed, backlash and overshoot are retained; corrections are temporarily zeroed and
internal encoder corrections checked, then settings restored after verified stop. The
installed Z axis had 10 µm backlash before this test. Its requested 0.099 mm/s move
speed read back as 0.098952 mm/s; restoration permits one installed Z speed quantum
(0.00015 mm/s). No settings are saved to flash. X retains its existing successful-sweep
return; Y/Z stay at the last row/height. This is sequential per-sweep orchestration, not
native rastering or an optimized continuous serpentine return path.

A coordinator cancellation callback now interrupts blocking positioning. Stop checks all
controller axes when no prepared SCAN owns the motion, and retains unrestored transition
settings/ownership for Recover. Per-session evidence now includes sweep/stream identity,
row/height and writer position indices, per-sweep NI budgets, measured Y/Z positions
before arming, and transition samples/settings. The root NI example uses the first
sweep's budget instead of the incorrect slab-total budget.

Partial physical result and unexpected motion
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The real GUI planned two rows at Y −6231.5/−6211.5 µm and two heights at Z 3069.2/3089.2
µm, with 20 frames per forward sweep. Three sweeps completed naturally with no
host-issued stop, retaining 60 full-frame images:

+-------+-------------------+-------------------+-----------------+-------------------+
| Sweep | Row / height      | Encoder / trigger | Pixel checksums | Measured Y / Z    |
|       | indices           | / exposure /      |                 | (µm)              |
|       |                   | camera / saved    |                 |                   |
+=======+===================+===================+=================+===================+
| 0     | 0 / 0             | 20 / 20 / 20 / 20 | 20 verified     | −6231.5 / 3069.2  |
|       |                   | / 20              |                 |                   |
+-------+-------------------+-------------------+-----------------+-------------------+
| 1     | 1 / 0             | 20 / 20 / 20 / 20 | 20 verified     | −6211.5 / 3069.2  |
|       |                   | / 20              |                 |                   |
+-------+-------------------+-------------------+-----------------+-------------------+
| 2     | 0 / 1             | 20 / 20 / 20 / 20 | 20 verified     | −6231.5 / 3089.3  |
|       |                   | / 20              |                 |                   |
+-------+-------------------+-------------------+-----------------+-------------------+

All three X returns had zero measured outside-segment excursion and zero final return
error. Reopened Zarr records had distinct destination position indices 0/1/2 and
matching row/height identities. Their ``planned_position_um`` values are
specimen-relative image centers, not absolute Tiger coordinates; the independent
verifier checks the calibrated sweep origin and signed fast direction.

During the fourth sweep's Y positioning, readback moved outside its commanded segment;
acquisition stopped before camera/NI arming. Cleanup initially could not confirm all
motors stopped, retained ownership, and **Recover hardware** subsequently verified
cleanup. The partial run is not a complete slab or a passing hardware matrix. The
original three successful sweep records remain intact; no attempt was overwritten.

After recovery, Y and Z changed by much more than the requested transition. Raw serial
queries confirmed Z near 13,451.2 µm, about 10,382 µm above the original 3069.2 µm
position. Coordinates continued changing after Navigate closed while the diagnostic
client sent only queries. The operator reported being away from the lab and no known
other operator. The initial harness did not record every transmitted command. The
operator subsequently confirmed that **another person was in the lab using the stage**.
The concurrent use explains why this run cannot qualify autonomous row/height behavior;
the observations do not establish an uncommanded hardware fault. A scan-planning limit
is not an independent hardware motion interlock.

For containment, the diagnostic saved manual input assignments X=2, Y=3, Z=22, set each
``J axis=0``, verified zero readbacks and issued HALT. Coordinates then stabilized near
X −1704.2, Y −4287.5, Z 13451.2 µm during the recorded idle window. No large return move
or flash save was performed. A later idle check found Z already re-enabled (``J Z=22``).
After the user explicitly requested joystick restoration, X=2 and Y=3 were restored and
all three assignments verified; the controller was released to the person in the lab. No
device-acquisition tests were run until the user subsequently confirmed exclusive
access. ``manual-input-restoration.json`` records that handoff. ASI documents the
commands at https://docs.asiimaging.com/commands/joystick.

The final backend additionally requires zero X/Y/Z manual-input assignments at
preflight, prepare and camera arming. This guard is covered by software tests; no
further physical run was attempted while the other person used the stage. Testing was
held until the user confirmed exclusive access; the resumed results below supersede that
hold. Commissioning references and absolute Z limits were refreshed from the
then-current safe stage position, without a return to the old Z reference. Optical
overlap/focus and reconstruction remain separately unqualified.

Artifacts, raw partial Zarr data, recovery evidence, raw serial snapshots and the
independent 60-frame verification are retained under
``/home/mindspan/Downloads/usb4-diagnostics/gui-multirow-height-20261202-192522/``. The
first diagnostic verifier compared specimen-relative records to absolute stage positions
and rejected that comparison; it was corrected to use calibrated image-center
coordinates. Pixel checksum comparison was unchanged.

Resumed exclusive-access validation
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The user subsequently confirmed that the other person had finished and the stage was at
a vertically safe position, and authorized further device tests. Fresh initial positions
were X −1704.4, Y −4287.8, Z 5975.4 µm. The local commissioning calibration was rebased
there, with Z limits 4976.4–6974.4 µm; no return to the earlier Z location was
commanded. Manual assignments X=2, Y=3, Z=22 were recorded, set to zero and verified
before reopening the GUI. The current backend, including the manual-input and
height-change guards, was loaded into a new real Navigate/controller/model process.

The following full slabs completed naturally. Each row/height is a separate production
Zarr sweep. All encoder / trigger / exposure / camera / saved counts matched; every raw
pixel checksum and the distinct writer destinations were independently checked. No
successful sweep issued a host SCAN stop or HALT.

+-----------------------------+-----------------+-------------+-----------------+-----------------+
| Run                         | Sweeps × frames | Row spacing | Height          | Verified frames |
|                             |                 |             | spacing/order   |                 |
+=============================+=================+=============+=================+=================+
| ``forward-2x2-exclusive``   | 4 × 20, forward | 20 µm       | 20 µm,          | 80              |
|                             |                 |             | ascending       |                 |
+-----------------------------+-----------------+-------------+-----------------+-----------------+
| ``reverse-2x2-exclusive``   | 4 × 20, reverse | 20 µm       | 20 µm,          | 80              |
|                             |                 |             | descending      |                 |
+-----------------------------+-----------------+-------------+-----------------+-----------------+
| ``alternating-2x2-wide``    | 4 × 100,        | 800 µm      | 500 µm,         | 400             |
|                             | alternating     |             | ascending       |                 |
|                             | rows            |             |                 |                 |
+-----------------------------+-----------------+-------------+-----------------+-----------------+
| ``warmup-after-drain-fix``  | 2 × 20, forward | 20 µm       | One height      | 40              |
+-----------------------------+-----------------+-------------+-----------------+-----------------+
| ``after-transition-cancel`` | 4 × 20, reverse | 20 µm       | 20 µm,          | 80              |
|                             |                 |             | descending      |                 |
+-----------------------------+-----------------+-------------+-----------------+-----------------+

The wider plan initially requested 10% height overlap, which correctly failed preview
because a 500 µm step provides less than that overlap with this field of view. It was
changed to a 5% minimum before acquisition; no motion occurred for the rejected preview.
The reverse run's external monitoring process exited with code 143 before writing its
summary. The still-running GUI reported Slab complete, all four durable attempt results
were complete, and independent data verification passed. The GUI/model was not restarted
for that monitoring issue.

The first transition-cancel test stopped a Z move before camera/NI arming and retained
an empty cancelled attempt with verified cleanup. It exposed an unnecessary 30-second
abort-drain timeout: no NI executor had been created, but closure was not recognized
until after the drain. The final code now marks that unallocated NI ownership as closed
when inhibition is requested, allowing the empty camera drain to finish. Unmeasured
feedback counts remain ``None``, not invented zero counts. A regression test checks that
no camera or DAQ call is made by this path. The original timeout record is retained.

After reloading the fix, a two-row warmup, another cancellation during a Z move, and a
complete reverse 2 × 2 slab ran in the **same Navigate/model process**. Cancellation
issued one HALT about 0.275 s after its request and verified cleanup in 2.788 s,
compared with 32.259 s before the fix. The Z samples confirmed busy motion when
cancellation occurred. There was no automatic position return, no later move in the
cancelled attempt, no drain timeout, and no cleanup error or need for Recover. The
intentionally cancelled attempt has zero camera/saved frames and unmeasured NI counters
(``None``); it is not marked complete. Recover after retained transition-setting
failures is separately covered by software tests. The subsequent 80-frame reverse slab
completed without restarting Navigate.

In total, **680 full-frame images across 18 successful sweeps** were reopened and
checksum verified in the exclusive-access tests. Sixteen camera reinitializations were
confirmed across the two GUI/model lifetimes (the reload was required to test the drain
fix). Measured Z positions across the completed runs spanned **5975.4–6475.6 µm, or
500.2 µm**. Maximum sampled transition excursions outside commanded segments were 0.4 µm
on Y and 0.2 µm on Z.

The test GUI closed cleanly. Final idle X/Y/Z readbacks were −1704.1/−4277.9/5975.5 µm.
Speed, backlash and overshoot were restored: X/Y speed 1.286250 mm/s and zero
corrections; Z speed 1.286377 mm/s, backlash 0.010000 mm and zero overshoot. The
original joystick assignments X=2, Y=3, Z=22 were restored and verified. No further
motion or flash save was commanded.

Final software validation is separate from those device observations:

- **223 focused tests passed** after the drain fix, covering the physical adapter,
  coordinator, service and Continuous Slab controller.
- **1,511 related tests passed, 14 deselected** on the final code across
  physical/synthetic slab execution, receipts/writing/manifests, NI, ASI and Hamamatsu
  adapters. Log: ``final-drain-regression.log``.
- The preceding broad row/height run passed **5,949 tests, 8 skipped, 23 deselected**,
  in 791.61 s, with ``PYTHONPATH=src``, coverage/addopts disabled and
  ``-m 'not hardware and not integration'``. It covered ``test/model``,
  ``test/controller``, ``test/tools`` and ``test/view``, excluding the two previously
  documented environment-sensitive popup/galvo modules. It predates only the small
  empty-NI-drain fix and its new regression test; the final-code checks above cover that
  change. Log: ``software-regression-final.log``. This is a selected-suite result, not a
  claim that all repository/environment tests pass.
- Black, compilation, RST parsing and ``git diff --check`` passed. Current Ruff reported
  the same seven pre-existing findings reproduced from HEAD in the physical adapter/test
  files; no new finding was introduced.
- The pre-existing user edit in ``src/navigate/config/gui_configuration.yml`` remained
  byte-for-byte unchanged (SHA-256
  ``ece81f88a15c1641cb12589f917fa96cf3f26c83e2a5597324e7fee0cc0c7e8d``) and is excluded
  from this commit.

``multirow-height-audit.json``, ``transition-cancel-audit.json``,
``final-stage-state.json``, per-run independent verification, UI/event records, and
``frozen-final/sha256.json`` retain the evidence. That 168-file frozen index has SHA-256
``c97274bb9eb86d2e10994ff575144349d39c5192bd9a8d8fad5aced8b82a19d1``. The diagnostic
file named ``all-tiger-commands.jsonl`` records calls through the public
``send_command`` method; internal transactional stop commands are in
``stop-commands.jsonl``. These are complementary logs, not a complete serial-wire trace.
Raw Zarr images remain outside Git. No remote push was requested.

These tests use scope-only output and verify acquisition bookkeeping, not optical
overlap, focus or specimen reconstruction.

Remaining physical gates
~~~~~~~~~~~~~~~~~~~~~~~~

1. Diagnose the missing USB frames, intermittent restart failure and isolated
   excess-edge observation. The controlled stop delay and subsequent capture passed, but
   do not establish the root cause or a reliable fix for the vendor USB wait. Complete
   additional fault injections for disconnected/unresponsive devices, camera overrun and
   writer/storage failure; distinguish software tests from physical observations.
2. Verify saved zero-correction retention after a normal cold controller power cycle.
   The existing flash acknowledgement and serial reconnect do not establish cold-boot
   retention.
3. Wire and qualify independent illumination inhibition before using real light. Actual
   illumination, galvo/focus behavior, moving beads/PSF, optical calibration, overlap
   and reconstructed Fiji/BDV output remain unqualified.
4. Extend multi-row/height commissioning to representative specimens and longer repeated
   slabs under exclusive stage access; the engineering GUI matrix above passed.
   Implement and qualify physical resume, cyclic timing, native raster line events,
   multiple channels/views, CoaXPress and Yooka/dual-Apollo separately; those modes
   remain blocked. Observe the physical Tiger Z travel restriction of at most 2 mm.

Software regressions for the two hardware fixes are separate from the physical
measurements above. The post-fix DAQ/ASI suite passed **928 tests**, including
bounded-read latency and fatal-timeout cases. The historical 6,004-test phase-10 result
predates these fixes; it is not a new full-suite result for ``4530ae0bb``.

Earlier PR-push validation on 2026-12-02, before the physical GUI implementation, with
source at ``4530ae0bb``:

- Fresh focused run: **928 passed** in 5.33 s across ``test/model/devices/daq``,
  ``test/model/devices/APIs/asi`` and ``test/model/devices/stages/test_asi_scan.py``,
  excluding hardware tests.
- Broad run: **6,035 passed, 7 failed, 8 skipped, 26 deselected**, 1,042 warnings in
  872.43 s. This is **not** a clean full-suite pass. All six cases in
  ``test_context_menu_dismissal.py`` failed with X11 input-grab contention
  (``grab failed: another application has grab``);
  ``TestGalvoSynthetic.test_dunder_del`` failed during setup because the local
  configuration has no microscope named ``Mesoscale``.
- All seven failures reproduced on the original PR head ``1a97760bb`` in an isolated
  checkout using the same Python environment. The six popup cases were repeated after
  the broad test process exited and still failed; the galvo case independently raised
  the same ``KeyError``. Those source/test files are unchanged by these hardware fixes.
  No unrelated GUI changes were made to conceal the failures.
- Black checks pass for all six modified Python files, and ``git diff --check`` passes.
  The user's existing GUI configuration edit remains byte-for-byte unchanged and is
  excluded from these commits. No new physical acquisition was run for this
  documentation/push task.

Broad-run command:

.. code:: bash

   PYTHONPATH=src .venv/bin/python -m pytest -p no:cov -o addopts= \
       -m 'not hardware and not integration'

Focused, broad and baseline-comparison logs are retained under
``/home/mindspan/Downloads/usb4-diagnostics/pr1278-validation-20261202-wxcIoh/``.

Incremental delivery checklist
------------------------------

The detailed sections below define the acceptance gates. Check off a deliverable only
after its relevant software validation and, where required, hardware qualification are
recorded.

- ☒

  1. Axis roles, calibration schema, immutable slab planner, and coverage tests.

- ☒

  2. ASI scan capability discovery and corrected command interfaces.

- ☒

  3. Frame identities, loss reporting, buffer ownership, and explicit writer indexing.

- ☒

  4. Sweep coordinator and deterministic synthetic end-to-end acquisition.

- ☐

  5. Encoder-triggered NI execution and electrical qualification.

- ☐

  6. Cyclic NI execution with encoder monitoring.

- ☐

  7. Slow-axis/height UI, persistent manifests, and validated Quest slab acquisition.

- ☐

  8. Composed reconstruction and calibrated BDV/export support.

- ☐

  9. Serpentine/native raster optimizations and multiview scheduling.

- ☐

  10. Yooka adapter and sustained high-throughput qualification.

Phase 7 progress:

- ☒ Slow/height setup controls, calibrated role selection, geometry preview, and
  persisted experiment settings; 242 focused UI/legacy tests passed.
- ☒ Immutable full-plan manifest and separate attempt journal, durable progress, checked
  synthetic resume; 90 manifest/coordinator tests and two additional byte-limit tests
  passed.
- ☒ Connect the UI to cancellable model-worker jobs and acquisition ownership; 42
  service tests and real UI-to-synthetic encoder/cyclic acquisition checks pass.
- ☒ Quest readback readiness and opt-in SDK-owned frame copying; 179 camera-focused
  tests pass, including overwrite and failed-stop/release boundaries. This is software
  validation only.
- ☒ Complete independent review and broad software regression: 5,125 passed / 14 skipped
  / 26 deselected; final affected-file recheck 453 passed / 4 deselected.
- ☒ Standalone installed Quest/ASI/NI encoder bench: finite forward/reverse sweeps and
  sustained 600-frame disk writing in each direction (2026-12-02; scope and failures
  above).
- ☒ Connect the restricted installed encoder profile to the model-owned physical backend
  and GUI, with verified stop/recovery and independent exposure reconciliation.
- ☒ Counted forward/reverse GUI acquisition and production saving at 10, 100 and 600
  frames, plus injected restoration failure and verified recovery (limits and later
  stalled repetition above).
- ☐ Resolve the later USB cleanup stall; independent illumination inhibition,
  bead/image-quality and multi-height qualification remain open.

At the original phase-7 checkpoint, desktop execution used only
``SyntheticSweepBackend``. The December physical GUI implementation above adds the
restricted installed encoder profile. General physical slab qualification and the
overall phase-7 gate remain open; the scope-only profile does not enable other cameras,
multiple rows/heights or illumination.

Phase 8 progress:

- ☒ Immutable reconstruction timing and calibration with explicit source conventions;
  compose optical geometry, signed fast direction, slow/height placement, saved-image
  flips, row timing and registration in one transform. Exact grouped row timing remains
  piecewise rather than silently approximated; 109 geometry tests passed.
- ☒ Bounded Cartesian sampling in one resampling pass, explicit center coordinates,
  interpolation support and validity masks, adaptive source-region subdivision,
  cancellation and memory/voxel limits; 65 resampling tests passed.
- ☒ Offline source reader with exclusive acquisition-directory ownership, validated
  manifest/attempt selection, bounded read-only raw chunk access, and explicit
  incomplete-source policy; 26 reader tests passed.
- ☒ Calibrated typed BDV XML/HDF5 export, original sweep/attempt provenance, exact
  XYZ/ZYX mapping, raw intensity preservation, auxiliary masks, exclusive output
  creation and incomplete-output reporting; 70 BDV metadata/export tests passed.
  Independent review confirmed the profile against BDV 10.6.4 primary reader/writer
  sources.
- ☒ Document the offline workflow, complete profile JSON, timing/illumination
  conventions, exact/raw versus corrected export, masks, partial outputs, memory/volume
  limits and CLI/API examples. Both updated RST guides parse without warnings; example
  JSON loads through the profile schema and CLI help includes the documented options.
- ☒ Source-bound profile/CLI orchestration, corrected OME-NGFF 0.4 Zarr/BDV integration,
  and combined end-to-end/fault tests. All 331 phase-8 tests pass, including 41 export
  integration and 20 memory/publication tests.
- ☒ Complete independent integration review and final broad software regression: 5,458
  passed / 14 skipped / 26 deselected. All new production and test files pass
  formatting, current Ruff, Python 3.9-targeted type checks and repository hooks.
- ☐ Open representative raw/corrected exports in Fiji/BigDataViewer and qualify physical
  moving-bead residuals, overlapping rows/heights, and PSF broadening against a
  stationary reference. These measurements were not part of the December encoder/disk
  bench; recheck viewer/runtime availability on the acquisition host.

Phase 8 preserves the native raw attempts and exports one volume per accepted sweep
without fusion or registration estimation. Affine raw BDV export preserves retained
pixel values; exact grouped timing requires corrected export. Measured timing provenance
never relabels planned constant velocity as measured motion, and non-affine motion
requires a separate trajectory model. Exposure blur is not undone by a geometric
transform. The developer workflow is documented in
:doc:`continuous_slab_reconstruction`.

Phase 8 software validation (2026-11-28):

- Combined focused run: **331 passed** in 24.40 seconds. Tests reopen saved coordinator
  output and independently check analytic ramps across both directions, two views,
  channels, multiple slow rows and heights, and unequal XYZ output spacing. Corrected
  Zarr and BDV pixels and masks agree; cropped/flipped raw BDV preserves original values
  and placement.
- Review fixes bound physical output chunks as well as sampler regions, reserve one
  quarter of the workspace for storage and three quarters for reconstruction, release
  previous buffers before the next read, translate cancellation through BDV callbacks,
  and prevent failed checkpoints or late cancellation from reporting complete output.
- Current Ruff, Python 3.9-targeted basedpyright, and repository pre-commit hooks pass
  for all six new production modules and seven new test files. Both RST guides parse
  without warnings; the documented JSON profile and CLI options are checked against the
  implementation.
- Final broad regression: **5,458 passed, 14 skipped, 26 deselected**, 1,058 warnings,
  588.64 seconds, with this checkout forced onto ``PYTHONPATH`` and
  ``-m "not hardware and not integration"``. This includes all 331 new phase-8 tests
  after the final test-helper typing cleanup. Restored the test-generated GUI
  configuration rewrite. Physical qualification and actual Java/Fiji loading remain
  separate acceptance checks.

Reproduce the phase-8 focused checks with:

.. code:: bash

   PYTHONPATH=src uv run --no-sync python -m pytest -p no:cov -o addopts= \
       test/tools/test_slab_reconstruction.py test/model/test_slab_resampling.py \
       test/model/test_slab_reader.py test/model/test_slab_export.py \
       test/model/test_slab_export_limits.py \
       test/model/data_sources/test_slab_bdv_export.py \
       test/model/metadata_sources/test_slab_bdv_metadata.py

The first usable release includes deliverables 1–8: multiple slow-axis rows at multiple
physical heights, validated raw sweeps, and calibrated reconstruction. Deliverables 9–10
are subsequent optimizations and camera expansion. Interfaces and their consumers may be
developed together across these reviewable changes.

Phase 9 progress:

- ☒ Add ``SlabRequest.traversal``, ``sweep_order``, and explicit ``view_groups``, plus
  ``reverse_sweep()`` and ``plan_sweep_groups()``. Serpentine reverses the same rounded
  physical lattice; simultaneous views expand to one covering, limit-checked trajectory.
  Existing default geometry stays unchanged. **50 new planning tests pass**; 244
  combined geometry/reconstruction checks pass.
- ☒ Model retained stage positions across synthetic passes and bounded per-axis
  transition totals. Confirm stop positions before reuse, retain only completed
  preparation moves, and keep unknown positions unresolved after failed stops. **19 new
  transition tests pass**; 50 combined synthetic checks pass. These distances are
  simulated, not measured turnaround times.
- ☒ Execute simultaneous cameras on one synthetic stage/DAQ timeline with independent
  receipts, pools, writers, per-camera timing and draining. A member fault invalidates
  the whole group; cleanup failures block retry. **59 multiview tests pass**, including
  shared motion, unequal readout, lost/duplicated/busy frames, cancellation, aggregate
  memory limits and camera overrides preserving shared motion/DAQ faults.
- ☒ Atomic group reservation/completion, whole-group retry/resume, old manifest identity
  compatibility, worker/UI scheduling controls and per-view reconstruction provenance.
  **31 new integration tests and 12 new UI tests pass**; a 260-test related regression
  run passed. A golden manifest generated by the phase-8 commit reopens and resumes with
  its original identity. Sequential custom-camera timing is also recorded per view.
- ☒ Native raster geometric eligibility, reversible ASI multiline staging, independent
  line-event monitoring, bounded deterministic control simulation and qualification
  documentation. **73 new native tests plus 82 ASI regressions pass**. Physical native
  start is explicitly blocked; serial polling and frame counts do not establish line
  identity. Frozen-plan checks and representable timing reject inconsistent candidates
  without silently changing the schedule.
- ☒ Complete independent review, focused regression and changed-file checks. **244 new
  tests pass**; formatting, lint, Python 3.9 type checks, repository hooks and
  documentation parsing pass.
- ☒ Complete the broad non-hardware regression suite. **5,702 passed, 14 skipped, 26
  deselected**, 1,068 warnings, 600.40 seconds; includes all 244 new phase-9 tests.
  Restored the test-generated GUI configuration rewrite.
- ☐ Compose a pixel-saving native raster backend: independent line-event receiver,
  finite/retriggered DAQ scheduling, indexed writer draining and interrupted-batch
  manifests. Current native tooling stages settings and validates a control contract
  only.
- ☒ Standalone reverse encoder/endpoints and return correction tested on the installed
  Tiger/NI/Quest setup, including a 600-frame saved run (2026-12-02).
- ☐ Qualify forward/reverse optical overlap and PSF, GUI serpentine transitions,
  camera/illumination grouping, and physical native line gating/ownership/buffering.
  These remain outside the completed bench scope.

The phase-9 schedule remains one channel per shared pass. Hardware-interleaved channels
or delayed/alternating view triggers are not represented as simultaneous frames: they
require explicit per-event spatial offsets and a separate qualified execution adapter.
Native raster staging and its control simulation do not yet constitute a pixel-saving
native ASI/NI/camera acquisition backend.

Phase-9 check procedure and limits:

- All **244 newly added** scheduling, transition, multiview, native, integration and UI
  tests passed together in **5.61 seconds** after independent review. The final broad
  run passed **5,702 tests** with the source frozen, this checkout on ``PYTHONPATH``,
  and ``-m "not hardware and not integration"``.
- The updated acquisition and reconstruction guides and the new
  ``docs/NATIVE_RASTER_QUALIFICATION.rst`` parse with warnings treated as errors. The
  latter records primary ASI command references, explicit same-card XY restrictions, and
  the missing physical line-event/DAQ/writer integration.
- At the 2026-11-28 phase-9 checkpoint, no physical camera, NI or ASI device was
  operated. See the December commissioning record for subsequent encoder tests; optical
  overlap, native pixel acquisition, interleaved channels/view triggers and Fiji/PSF
  checks remain open.

Reproduce the phase-9 focused checks with:

.. code:: bash

   PYTHONPATH=src uv run --no-sync python -m pytest -p no:cov -o addopts= \
       test/tools/test_slab_scheduling.py \
       test/model/test_synthetic_slab_transitions.py \
       test/model/test_multiview_sweep.py \
       test/model/devices/APIs/asi/test_native_raster.py \
       test/model/test_raster_monitor.py test/model/test_synthetic_raster.py \
       test/model/test_slab_group_acquisition.py \
       test/controller/sub_controllers/test_slab_scheduling.py

Phase 10 progress:

- ☒ Inspect the supplied Yooka camera manual v5.0.0 and vendor FocalPoint SDK 5.0.0
  source/bindings. Confirm global-shutter full-chip geometry, standard trigger
  selectors, supported PFNC formats and explicit/implicit arming. The SDK relies on the
  producer for a complete logical stream; no consumer-side dual-Apollo aggregation is
  assumed. Vendor packages remain outside the repository and were not installed or
  executed.
- ☒ Implement a lazy optional GenTL transport with strict complete-image validation,
  bounded producer-buffer ownership, loss reporting and checked cleanup. **53 tests
  pass**; includes incomplete/underrun detection, raw DMA stop confirmation and retained
  failed-open cleanup handles. Harvesters/GenICam APIs were checked against official
  source without loading vendor binaries.
- ☒ Add the Yooka camera wrapper and shared connection lifecycle, configurable settings
  and exact readbacks, preserving ``CameraBase``, Virtual Devices and existing camera
  drivers. **49 camera/factory tests pass**. Idle-only exposure is an opt-in camera
  capability: the existing microscope prepares a common confirmed exposure before
  arming, and Yooka accepts identical active-channel settings without writes. Five
  lifecycle regressions cover this addition; different selected channel exposures fail
  before capture.
- ☒ Add camera-neutral slab readiness integration and exact-format throughput/buffer
  budgeting with bounded sustained-run evidence checks. **67 readiness/UI tests and 121
  throughput tests pass**. Both trigger banks enter readiness provenance; failed
  selector restoration retains model/UI ownership. External-trigger minimum interval
  remains unknown and physical readiness is always false.
- ☒ Add mocked acquisition/writer integration, lifecycle and failure tests; document
  installation and physical qualification. **Seven complete transport-to-writer tests
  pass**, preserving 8/10/12-bit intensities and signed destinations after
  producer-buffer reuse, and retaining gaps in failed volumes. **428 focused and related
  regression tests pass**. New-file typing, formatting, lint, repository hooks and both
  new RST guides pass.
- ☒ Complete the broad non-hardware regression with source frozen. **6,004 passed, 14
  skipped, 26 deselected**, 1,080 warnings, 594.78 seconds. This includes all **302 new
  tests**: 297 in new files and five existing-lifecycle regressions. Restored the
  test-generated GUI configuration rewrite.
- ☐ Validate the Yooka/dual-Apollo producer topology, electrical trigger acceptance,
  full-frame pixel integrity, sustained host/storage throughput and moving-sample image
  quality on the acquisition computer. The December Quest USB3 results do not qualify
  this camera or transport.

Initial capture support is unpacked Mono8/Mono10/Mono12, 1x1 binning, normal
global-shutter area acquisition and supported centered vertical ROI. Packed formats are
represented in throughput calculations but rejected by capture. FocalPoint SDK 5.0.0 was
inspected as a vendor reference; this implementation uses the optional Harvesters
consumer and an explicitly configured installed GenTL producer. Neither SDK presence nor
one logical image proves that the dual-Apollo host can sustain the selected full-frame
rate.

Reproduce the phase-10 focused checks with:

.. code:: bash

   PYTHONPATH=src uv run --no-sync python -m pytest -p no:cov -o addopts= \
       test/model/devices/APIs/prodrive \
       test/model/devices/camera/test_prodrive.py \
       test/model/devices/camera/test_shared_camera_connection.py \
       test/model/devices/camera/test_yooka_slab.py \
       test/tools/test_yooka_throughput.py test/model/test_yooka_pipeline.py \
       test/model/test_confirmed_exposure_timing.py

Decisions to resolve during implementation
------------------------------------------

- ☒ Confirm the bench fast axis: Navigate Z → physical Tiger X, card 1, axis ID 0.
- ☐ Confirm slow, height and focus mappings and shared controller/card ownership for GUI
  acquisition.
- ☒ Record bench mechanical encoder spacing: divider 140 gives 1.400 µm; distinguish
  this from optical plane spacing and the original approximate request.
- ☒ Record installed encoder-bench DAQ hardware, routing, firmware and Quest timing
  readbacks (December commissioning record above).
- ☐ Establish per-view calibration, usable field/depth coverage, overlap, and
  depth-dependent focus behavior.
- ☐ Select channel/illumination-view groups and determine which cameras can acquire
  simultaneously.
- ☐ Record measured timing margins, acceptable motion blur, spatial error, and sustained
  storage requirements.

Detailed implementation plan
----------------------------

I would add a separate **Continuous Slab** acquisition mode built around complete
hardware-timed sweeps. It would support both encoder-triggered frames and cyclic DAQ
playback, with slow-axis tiling and physical height changes managed around those sweeps.

The central design decision is to make **one fast sweep the unit of acquisition,
validation, saving, and recovery**. A slab becomes a collection of sweeps with known
spatial relationships.

I reviewed the current Navigate implementation. This requires changes beyond the old
constant-velocity plugin: the model currently advances acquisition one frame at a time,
camera receipts primarily identify reusable buffer slots, and tiling assumes particular
relationships between camera and stage axes.

The following plan keeps the physical axes configurable. X/Y/Z below are examples, not
assumptions about your hardware.

+------------------+---------------------------------+---------------------------------+
| Role             | Purpose                         | Behavior during a fast sweep    |
+==================+=================================+=================================+
| Fast axis        | Moves the specimen through the  | Continuous, approximately       |
|                  | imaging plane                   | constant velocity               |
+------------------+---------------------------------+---------------------------------+
| Slow axis        | Moves to the next overlapping   | Stationary                      |
|                  | strip across the slab           |                                 |
+------------------+---------------------------------+---------------------------------+
| Height axis      | Moves the specimen vertically   | Stationary                      |
|                  | to another depth band           |                                 |
+------------------+---------------------------------+---------------------------------+
| Focus adjustment | Compensates optical alignment   | Fixed initially; synchronized   |
|                  | or depth-dependent focus        | following only if explicitly    |
|                  |                                 | supported                       |
+------------------+---------------------------------+---------------------------------+
| Camera/view      | Defines image-plane             | Acquires continuously           |
|                  | orientation, pixel scale, and   |                                 |
|                  | row timing                      |                                 |
+------------------+---------------------------------+---------------------------------+

**Physical height must be separate from Navigate’s logical “Z-stack” and focus roles.**
In fact, the current ASI defaults map logical axes to differently named controller axes,
so relying on axis letters would be particularly risky.

.. _1-build-a-calibrated-slab-planner-before-changing-acquisition-timing:

1. Build a calibrated slab planner before changing acquisition timing.
----------------------------------------------------------------------

Phase 1 progress:

- ☒ Configurable fast/slow/height/focus roles with explicit logical-to-hardware
  identities and signed specimen directions.
- ☒ Immutable, versioned calibration schema with validation and JSON round-trip support.
- ☒ Pure immutable planner with mechanical/optical spacing, encoder quantization,
  explicit endpoints, padding, overscan, and travel-limit validation.
- ☒ Conservative oblique coverage planning for slow rows and automatic or explicit
  physical heights; fixed or per-height focus targets.
- ☒ Independent geometry and coverage tests, including misleading bounding-box overlap,
  pixel flips, nonorthogonal stage directions, and missing-height coverage.
- ☒ Final review, broad non-hardware regression tests, formatting, lint, and type
  validation.

Implemented interfaces:

- `slab_calibration.py <src/navigate/tools/slab_calibration.py>`__: ``AxisCalibration``,
  ``AxisRoles``, ``ViewCalibration``, and schema-versioned ``SlabCalibration.to_dict()``
  / ``from_dict()``.
- `slab_geometry.py <src/navigate/tools/slab_geometry.py>`__: ``Bounds3D``,
  ``SlabRequest``, ``SamplingPlan``, ``SweepPlan``, ``SlabPlan``, ``plan_slab()``, and
  an inclusive ``height_positions()`` range helper.
- `Calibration tests <test/tools/test_slab_calibration.py>`__ and `geometry/coverage
  tests <test/tools/test_slab_geometry.py>`__ exercise the public interfaces without
  hardware or GUI dependencies.

Phase 1 conventions and limits:

- All physical distances are micrometers. Axis references and travel limits use absolute
  device coordinates; calibrated axis and pixel vectors use one common specimen
  coordinate system.
- An axis direction specifies how the **sampled imaging origin in specimen coordinates**
  changes per positive commanded micrometer. Calibration must include the sign inversion
  between physical sample motion and the coordinates being sampled; copying controller
  axis signs alone is insufficient.
- The planner accepts a specimen-space box, transforms it into the stage-role basis, and
  conservatively covers that enclosing box. It intersects the selected views' actual
  projected polygons and tiles a rectangle inscribed in the intersection. This can
  acquire extra volume or reject a plan when views lack a common projected field; it
  never substitutes bounding-box overlap for coverage.
- ``SlabPlan.role_origin_um`` anchors role-space coverage cells in specimen coordinates.
  Translating every view and the requested volume together preserves physical stage
  targets.
- Encoder sampling rounds the mechanical spacing down to the supported encoder divider,
  then reports actual normal spacing for every selected view. Cyclic sampling retains
  the requested spacing. A normal-spacing request involving multiple views must name its
  reference view.
- First and last acquired planes are inclusive, with the far endpoint extended to the
  next sample when needed for coverage. ``valid_frame_stop`` is exclusive.
  Reconstruction padding is acquired outside the valid interval; overscan adds
  non-imaging travel outside the acquired planes. All are checked against stage limits.
- Heights can be automatic, an explicit ordered tuple of physical stage coordinates, or
  an inclusive range from ``height_positions()``. Explicit heights must cover the volume
  at the requested overlap. Focus is a separate fixed or per-height target.
- View/channel combinations are separate sweeps, ordered by height, channel, view, then
  slow row. All sweeps use the requested direction; serpentine and simultaneous views
  remain later work.
- The immutable plan stores one record per sweep, not per frame. Frame coordinates are
  calculated on demand. Time estimates include frame periods only; storage estimates
  include uncompressed full-image payload only.
- Camera rate, encoder identity, speed fidelity, acceleration margins, row timing, and
  device routing still require later integration and hardware qualification. This phase
  does not register a GUI mode or initiate motion.

Phase 1 validation (2026-11-27):

- Final focused run: **199 passed**, including 165 new calibration/geometry tests and
  existing stack geometry/progress tests.
- Broad regression run: **3,792 passed, 14 skipped, 26 deselected** using
  ``-m "not hardware and not integration"``; physical hardware and external integrations
  were excluded.
- Repository pre-commit hooks passed (end-of-file, trailing whitespace, pinned Black,
  pinned Ruff); current Ruff and Python 3.9-targeted basedpyright error checks also
  passed. ``git diff --check`` passed.
- An illustrative 45-degree diSPIM configuration produced three slow rows at two
  physical heights (six sweeps), with 1.41 µm mechanical pitch and approximately 0.997
  µm normal pitch after encoder quantization. This was a pure planning check, not a
  hardware measurement.

Reproduce the focused checks with:

.. code:: bash

   PYTHONPATH=src uv run --no-sync python -m pytest -p no:cov -o addopts= \
       test/tools/test_slab_calibration.py test/tools/test_slab_geometry.py \
       test/tools/test_stack_geometry.py test/tools/test_stack_progress.py

Reproduce the broad regression check with:

.. code:: bash

   PYTHONPATH=src uv run --no-sync python -m pytest -p no:cov -o addopts= \
       -m "not hardware and not integration"

Introduce a pure planning module, such as ``navigate.tools.slab_geometry``, with
immutable records for:

+---------------------+----------------------------------------------------------------+
| Proposed record     | Contents                                                       |
+=====================+================================================================+
| ``SlabCalibration`` | Stage-axis mappings, specimen coordinate system, per-view      |
|                     | image geometry, focus calibration, calibration identifier      |
+---------------------+----------------------------------------------------------------+
| ``SlabRequest``     | Requested volume, sampling, overlaps, heights, channels,       |
|                     | views, timing mode                                             |
+---------------------+----------------------------------------------------------------+
| ``SweepPlan``       | Height/row/segment identifiers, direction, endpoints, speed,   |
|                     | spacing, frame count, overscan, camera schedule                |
+---------------------+----------------------------------------------------------------+
| ``SlabPlan``        | Ordered sweeps, total frames, coverage, output layout,         |
|                     | estimated duration and storage                                 |
+---------------------+----------------------------------------------------------------+

Follow the frozen-plan approach already used by
`stack_acquisition.py <src/navigate/model/stack_acquisition.py>`__. Reuse the
conventions and pure-function style of
`stack_geometry.py <src/navigate/tools/stack_geometry.py>`__, while giving the slab
planner its own three-dimensional geometry.

The planner should distinguish:

- Mechanical travel along the fast axis.
- Separation between successive detection planes.
- Physical specimen height.
- Coordinates in the reconstructed volume.

For example, if the requested spacing is normal to the detection plane:

.. _-delta-s_mathrmmechanical:

[ \\Delta s\_{\\mathrm{mechanical}}
===================================

\\frac{\\Delta z\_{\\mathrm{normal}}} {\|\\hat n\_{\\mathrm{view}}\\cdot\\hat
b\_{\\mathrm{fast}}\|} ]

At a 45° angle, **1 µm normal spacing requires approximately 1.414 µm of mechanical
travel**. At approximately 120 frames/s, that means approximately 170 µm/s mechanical
velocity. Our earlier 120 µm/s example applies when the motion projected onto the
sampled coordinate is 120 µm/s.

The UI must therefore identify what “1 µm spacing” means and display both requested
optical spacing and realized mechanical spacing.

After encoder quantization, recompute the actual spacing, speed, frame count, and
coverage. Define endpoint inclusion explicitly rather than independently rounding counts
in the stage, DAQ, and writer.

*Acceptance gate:* geometry tests cover arbitrary axis mappings, non-45° views, negative
scan directions, encoder quantization, and consistent frame counts.

.. _2-plan-slow-axis-coverage-and-vertical-depth-bands-from-the-actual-imaged-volume:

2. Plan slow-axis coverage and vertical depth bands from the actual imaged volume.
----------------------------------------------------------------------------------

Each sweep captures a three-dimensional region: the camera’s image plane swept through
the fast-axis range. Its useful footprint depends on view orientation, illumination
coverage, rolling-shutter correction, and reconstruction cropping.

The planner should:

- Determine the useful footprint of each sweep in specimen coordinates.
- Choose slow-axis spacing from the useful strip width and requested overlap.
- Choose height spacing from useful depth coverage and requested vertical overlap.
- Verify that the resulting sweeps cover the requested slab, including edges.
- Include extra acquisition margins where reconstruction needs neighboring planes.

For simple aligned geometry, the familiar calculation remains useful:

[ \\text{tile pitch}=\\text{usable extent},(1-\\text{overlap fraction}) ]

For oblique geometry, however, coverage must be checked using the transformed footprint.
Overlapping axis-aligned bounding boxes alone do not guarantee that the actual imaged
regions overlap.

The current `tiling controller <src/navigate/controller/sub_controllers/tiling.py>`__
assumes particular camera-to-stage axis relationships. Its table handling can be reused,
but its FOV calculations should not drive this mode unchanged.

Height selection should support:

- An explicit list of physical stage heights.
- Start, end, and height spacing.
- Automatically calculated heights from requested specimen coverage and overlap.

At each height, calculate the corresponding per-view origin and any required lateral
repositioning. **A vertical specimen move can produce both depth and lateral
displacement in an oblique view.**

Keep focus compensation separate. Initially support a fixed focus value per height or a
calibrated offset table. Autofocus must have a defined depth-relative target; it should
not simply return to the original surface after the user deliberately moves deeper.

*Acceptance gate:* simulated landmarks remain correctly positioned across neighboring
rows and heights, with verified coverage after cropping.

.. _3-add-the-user-facing-acquisition-mode-and-freeze-its-settings-before-motion:

3. Add the user-facing acquisition mode and freeze its settings before motion.
------------------------------------------------------------------------------

Add **Continuous Slab** to acquisition-mode selection and a dedicated configuration
panel containing:

================ =============================================================
Controls         Information shown
================ =============================================================
Axis roles       Fast, slow, physical height, optional focus
Fast range       Start/end or specimen bounds
Sampling         Definition of spacing, requested value, realized value
Slow coverage    Bounds, overlap, number of rows
Height coverage  Explicit heights or range/overlap
Timing           Encoder-triggered or cyclic
Traversal        Unidirectional initially; serpentine when qualified
Cameras/channels View groups, exposure, illumination settings
Preview          Coverage, travel envelope, frame count, duration, data volume
================ =============================================================

The preview should distinguish **imaged travel** from acceleration, overscan, and return
travel.

On Acquire, the model should resolve a stopped-stage reference, validate every planned
move, and freeze the plan. Subsequent GUI edits must not change an acquisition already
in progress.

Show progress by height, row, sweep, received frames, and saved frames. Use the existing
event-dispatch and progress patterns; keep Tk work on its main thread and avoid
acquisition-time serial polling for animation.

*Acceptance gate:* UI tests cover setting persistence, axis changes, invalid plans, and
thread-safe progress updates.

.. _4-repair-and-extend-the-asi-scan-interface:

4. Repair and extend the ASI scan interface.
--------------------------------------------

Phase 2 progress:

- ☒ Add immutable capability/program records and strict parsers for BUILD, card
  identity, modules, versions, encoder scale, and numeric replies.
- ☒ Implement opt-in read-only discovery on the existing shared controller; retain
  physical encoder-wiring declarations separately from firmware reports.
- ☒ Correct Tiger card/axis selection, integer divider/line commands, ``SCANV`` argument
  separation, and explicit state-machine start/stop commands.
- ☒ Separate MS2000 role-selection, overshoot-factor, toggle-start, and controller-wide
  HALT semantics; report unsupported managed lifecycle capabilities explicitly.
- ☒ Fix logical-to-physical speed mapping and intersect scan travel limits with
  explicitly configured stage limits.
- ☒ Add owned Tiger preparation with snapshots, verified writes, bounded stop,
  restoration/retry, and shared-connection transaction isolation.
- ☒ Complete independent protocol/failure tests, broad regression checks, formatting,
  lint, and type validation.

Implemented interfaces:

- `scan_protocol.py <src/navigate/model/devices/APIs/asi/scan_protocol.py>`__: immutable
  ``ScanCapabilities`` and ``ScanProgram``, strict reply parsing, family-specific
  limits, and explicit encoder-wiring declarations.
- `asi_scan.py <src/navigate/model/devices/APIs/asi/asi_scan.py>`__: read-only
  ``discover_scan_capabilities()``, corrected legacy scan commands, and owned
  ``PreparedScan`` sessions with checked configuration, explicit start/stop, and
  retryable restoration.
- `ASIStage <src/navigate/model/devices/stage/asi.py>`__: logical-axis mapping for
  speed/discovery/preparation, configured travel-limit enforcement, and
  existing-controller reuse.
- `Protocol tests <test/model/devices/APIs/asi/test_scan_protocol.py>`__,
  `serial-emulator tests <test/model/devices/APIs/asi/test_asi_scan.py>`__, and `stage
  tests <test/model/devices/stages/test_asi_scan.py>`__: exact commands, malformed
  replies, family differences, shared-connection isolation, limits, stale settings, and
  interrupted preparation/restoration.

Phase 2 boundaries to retain during later integration:

- Managed scan sessions currently require Tiger motor SCAN firmware version 3.20 or
  newer, so ``SCANV T`` can be queried, disabled, and restored. MS2000 supports
  discovery and corrected legacy command interfaces; a managed MS2000 lifecycle is not
  enabled without a qualified state/readback contract. MFC inheritance does not imply
  Tiger scan support.
- Discovery cannot establish physical encoder wiring or external trigger routing.
  Encoder-mode preparation requires an explicit installed output type and wired axis
  that agree with the observed firmware.
- ``ScanProgram`` uses physical millimeters, mm/s, and Tiger settling milliseconds. The
  phase-1 planner uses micrometers; its geometric overscan distance must not be passed
  directly as ``SCANV F``.
- Bounds include a conservative full-speed acceleration-time distance, settling
  distance, the magnitude of the existing backlash setting, and an explicit extra
  margin. Backlash is read and rechecked before start, not changed. This is a
  command-envelope check, not measured stage dynamics; mechanical validation remains
  required.
- Requested values are verified against readbacks. A clamped or quantized speed that
  disagrees with the requested program is rejected and rolled back, pending an
  acquisition-level replanning policy.
- A prepared session reserves its motor card against other software owners'
  motion-setting changes while allowing read queries and unrelated-card traffic. Failed
  restoration retains ownership for a retry; an IN0 input is not rearmed after
  incomplete motion-setting restoration. The shared connection remains open.
- Hardware scan boundaries and interval/pulse counts remain distinct from the phase-1
  planner's inclusive image count. Do not automatically convert a ``SweepPlan`` into
  guaranteed camera triggers until the first/last encoder-edge relationship is
  electrically qualified. ``SCANR F`` is not used to guess this relationship.

Phase 2 validation (2026-11-27):

- Focused regression run: **646 passed**, including **257 new tests** for protocol
  parsing, controller sessions, and logical-stage integration, plus existing ASI device
  and slab geometry/calibration tests.
- Broad regression run: **4,069 passed, 14 skipped, 26 deselected** using the phase-1
  command with ``-m "not hardware and not integration"`` (553 seconds). The run emitted
  1,042 warnings from existing code/dependencies. The GUI tests' configuration-file
  rewrite was restored afterward.
- Repository pre-commit hooks passed. Current Ruff checks passed for the new
  modules/tests; Python 3.9-targeted basedpyright error checks passed for the new
  protocol and session modules. Existing stage-module type errors are outside this
  change.
- Independent final review found no additional actionable issues. ``git diff --check``
  passed.
- At this phase-2 software checkpoint no physical stage, camera or DAQ qualification was
  performed. The December commissioning record adds installed replies, encoder endpoints
  and frame counts; the later physical GUI section records stop/recovery implementation
  and its bounded acceptance scope.

Run the new phase-2 tests with:

.. code:: bash

   PYTHONPATH=src uv run --no-sync python -m pytest -p no:cov -o addopts= \
       test/model/devices/APIs/asi/test_scan_protocol.py \
       test/model/devices/APIs/asi/test_asi_scan.py \
       test/model/devices/stages/test_asi_scan.py

The former `ASI scan
helpers <src/navigate/model/devices/APIs/asi/asi_tiger_controller.py>`__ had gaps in
card addressing, axis selection, command construction, and controller-specific behavior.
Phase 2 implements the software corrections below; actual controller replies, motion,
and trigger timing still require hardware qualification.

Introduce an explicit scan-capability description containing:

- Controller family, card address, and physical axis identifiers.
- Which axis actually has the encoder-output modification.
- Encoder counts per distance and supported divider/count limits.
- Firmware modules and available synchronization outputs.
- Supported scan patterns, state queries, and stop behavior.

Then implement a controller-specific scan program:

- Select the actual fast axis.
- Set axis-specific speed and read it back.
- Set scan boundaries and encoder subdivision.
- Configure acceleration and overscan.
- Start and stop the intended scan/card.
- Preserve and restore modified settings.

Keep ``SCANR``, ``SCANV``, and ``SCAN`` responsibilities explicit. ``SCANV`` configures
slow-axis lines and overshoot; its overshoot semantics differ between Tiger and MS2000.
ASI also documents special single-axis configuration for ``ENC_INT_2`` Z-stage scans.
`ASI scan documentation <https://docs.asiimaging.com/scan_module>`__, `command
reference <https://docs.asiimaging.com/products/serial_commands>`__.

For the first implementation, let Navigate move the slow and height axes **between
individual fast sweeps**. This supports separate controllers and provides a clean
boundary for channel changes, data draining, and retries.

Native ASI multi-line raster scanning can follow once line boundaries and timing are
qualified. It is an optimization, not a prerequisite for eliminating per-plane settling.

*Acceptance gate:* emulator tests verify exact commands, logical-to-physical mappings,
controller differences, full travel limits, and restoration after errors.

.. _5-introduce-an-acquisition-path-that-prepares-and-arms-a-complete-sweep:

5. Introduce an acquisition path that prepares and arms a complete sweep.
-------------------------------------------------------------------------

Phase 4 progress:

- ☒ Define immutable execution settings, sweep specifications, observations, writer
  acknowledgements, and attempt/run results with explicit backend and writer contracts.
- ☒ Validate the complete frozen plan, timing support, stable camera copying, image
  format, and buffer budget before output creation or motion.
- ☒ Implement preparation, ordered arming, readiness checks, motion start, bounded
  receipt collection, final readout/write draining, reconciliation, and checkpointing.
- ☒ Traverse the planned fast sweeps, slow rows, physical heights, views, channels, and
  focus positions in their frozen order; isolate every retry in a new attempt directory.
- ☒ Add bounded writer workers and deterministic simulated write delays, retaining image
  ownership through active writes and bounded shutdown.
- ☒ Add virtual-clock stage, encoder, preloaded DAQ, and camera behavior for encoder and
  cyclic timing, including rolling rows, camera busy intervals, transfer loss, source
  overwrite, and motion faults.
- ☒ Exercise lifecycle faults, cancellation, whole-sweep retries, multi-height/row
  acquisition, reverse scans, and reopening explicitly indexed raw data.
- ☒ Complete final independent review, broad compatibility regression, formatting, lint,
  type checks, and whitespace checks.

Implemented interfaces:

- `sweep_contract.py <src/navigate/model/sweep_contract.py>`__: ``CoordinatorOptions``,
  ``SweepSpec``, ``SweepObservation``, ``SweepAttemptResult``, ``SlabRunResult``, and
  backend/session/clock/writer protocols.
- `sweep_coordinator.py <src/navigate/model/sweep_coordinator.py>`__:
  ``SweepCoordinator.preflight()`` and ``run_slab()`` are opt-in worker-facing entry
  points. The coordinator uses the phase-3 ledger and owned staging pool; the ordinary
  model's per-frame acquisition path is not entered.
- `sweep_writer.py <src/navigate/model/sweep_writer.py>`__: ``ThreadedSweepWriter``
  performs storage writes on a dedicated worker; ``ScheduledSweepWriter`` supplies
  deterministic virtual write delay while writing real local test data.
- `synthetic_sweep.py <src/navigate/model/synthetic_sweep.py>`__: ``VirtualClock``,
  ``SyntheticSweepConfig``, and ``SyntheticSweepBackend`` model one complete sweep
  without sleeps or random timing. Existing synthetic device behavior remains unchanged.

Phase 4 boundaries to retain during later integration:

- Physical backends are explicitly rejected until their timing, endpoints, and stable
  camera-buffer copying are qualified. No automatic conversion from a slab sweep to an
  ASI ``ScanProgram`` is introduced: simulated encoder crossings include both endpoint
  planes, while physical pulse phase/count conventions remain a bench qualification
  requirement.
- One planned view/channel is acquired per sweep. Slow/height/focus moves and
  view/channel changes occur between sweeps. Simultaneous camera groups, native raster
  operation, and hardware interleaving remain later work.
- The simulator uses constant velocity with instantaneous transitions at
  approach/departure. It records virtual exposure/row times and simulated positions;
  these are neither measured hardware telemetry nor a mechanical acceleration model.
  Frame coordinates derived from camera transfer order retain their provisional
  timing-quality label.
- Position events, accepted DAQ launches, and completed camera transfers are counted
  independently. Final completion requires matching counts, no sticky integrity faults,
  all owned images released, and a matching writer checkpoint. Final camera batches are
  drained until empty, even after camera completion is reported.
- Fault cleanup inhibits outputs before stopping motion, drains already accepted images
  within a deadline, and independently attempts every restoration step. Camera polling
  failure does not prevent already owned writes from draining. Cleanup or bounded
  writer-close failure prevents another attempt or sweep; cancellation never retries.
- Every attempt saves its sweep specification, raw pixels, validity mask, frame records,
  and execution result. ``attempt_result.json`` and ``run_result.json`` report
  execution/cleanup success separately from the raw-data checkpoint; a later close
  failure can leave complete raw data in a failed execution. Full restart/resume
  manifests and calibrated exports remain phases 7–8.
- Writer submissions and image buffers are bounded. A blocked writer retains its active
  lease until its worker exits; those resources must not be reused after a close
  timeout. Simulated write delay is a reproducible fault model, not a throughput
  benchmark. Physical runs will need worker-backed storage and sustained-load
  qualification.
- The new API is not yet registered as a GUI acquisition mode and does not alter legacy
  acquisition behavior. Phase 7 supplies the user-facing integration.

Phase 4 validation (2026-11-28):

- **181 new tests passed**: 65 contract-validation tests, 32 writer ownership/shutdown
  tests, 31 deterministic backend tests, and 53 coordinator/end-to-end tests.
- **557 earlier-phase regression tests passed**, covering calibration/planning, ASI scan
  contracts, camera receipts, frame accounting, ownership, and indexed storage.
- The combined acquisition tests check both timing modes, two views with different image
  vectors/centers, rows, heights, channels, focus settings, both scan directions, exact
  saved pixels/identities, readout draining, loss/busy/overrun faults, writer stalls,
  cancellation, and isolated retries.
- Independent review caught and fixed bounded final-batch draining, camera-fault
  preservation of owned writer jobs, cleanup after clock failure, strict
  readiness/shutdown confirmation, and bounded retry of a failed writer close.
- **4,385 passed, 14 skipped, 26 deselected** in the broad non-hardware/non-integration
  suite, with this checkout forced onto ``PYTHONPATH`` (568.60 seconds; 1,086 warnings).
  The test-generated GUI configuration rewrite was restored after verification.
- Black, repository pre-commit hooks, current Ruff, Python 3.9-targeted type error
  checks on the four new production modules, and whitespace checks passed. These results
  establish software behavior only; physical timing, copy ownership, and sustained
  throughput remain unqualified.

Reproduce the broad check from the repository environment:

.. code:: bash

   PYTHONPATH=src uv run --no-sync python -m pytest -p no:cov -o addopts= -q -o log_cli=false -m 'not hardware and not integration'

The existing `model acquisition path <src/navigate/model/model.py>`__ runs signal
features, records stage position, operates the DAQ, and advances bookkeeping for each
frame. A continuous sweep should bypass that path.

Add a sweep coordinator, with interfaces along these lines:

- ``prepare_sweep(plan)`` — construct outputs and allocate resources.
- ``arm_sweep()`` — arm cameras, DAQ, counters, and receiver.
- ``start_scan()`` — initiate stage motion after readiness is confirmed.
- ``collect_status()`` — obtain bounded batches of hardware/data events.
- ``finish_sweep()`` — drain and reconcile.
- ``abort_sweep(reason)`` — stop illumination and motion, preserve failure information.

The execution lifecycle should be:

.. code:: text

   Validate plan
       → Move to height/row/start approach
       → Apply channel, view, and focus settings
       → Prepare and arm camera/DAQ/counters/receiver
       → Confirm readiness
       → Start stage sweep
       → Complete planned hardware sequence
       → Drain every selected camera
       → Reconcile counts and finish saving
       → Commit sweep as complete
       → Advance to next sweep

No per-frame stage query, DAQ task restart, waveform upload, or Python laser toggle
should be required during the sweep.

A useful initial traversal order is:

.. code:: text

   For each physical height:
       For each channel / illumination-view group:
           For each slow-axis row:
               Acquire and validate the fast sweep

That reduces filter changes. The plan should retain explicit ordering so alternative
schedules can be introduced later.

*Acceptance gate:* mocked acquisition verifies that all receivers are ready before
motion, the last camera frame is drained, and the ordinary per-frame path is never
entered.

.. _6-implement-both-hardware-timing-backends-behind-the-same-sweep-contract:

6. Implement both hardware timing backends behind the same sweep contract.
--------------------------------------------------------------------------

Phase 5 progress:

- ☒ Review NI's native retriggering, FIFO-only regeneration, shared sample-clock
  routing, counter semantics, and the existing shared-device ownership paths.
- ☒ Add an immutable encoder program with explicit AO channels, camera/illumination
  pulse samples, physical routes, independent event-counter inputs, safe values, finite
  frame budget, camera timing, and positive rearm margin.
- ☒ Add a separate NI executor that uploads once, arms once, uses native finite AO
  retriggering, and clocks finite digital output from the accepted AO sample clock.
- ☒ Add exclusive shared-DAQ ownership and reject conflicting legacy or independently
  owned resources.
- ☒ Add independent event accounting, partial-prepare recovery, explicit
  inhibit/safe-state writes, and retained ownership when cleanup cannot be confirmed.
- ☒ Add an explicit standalone bench runner, versioned evidence records/checker, and an
  electrical test procedure.
- ☒ Complete mocked-driver, fault-injection, compatibility, lint/type, and broad
  software regression checks.
- ☐ Execute and archive electrical measurements on the installed NI system, including
  timing margin, event identity, first/last pulses, analog fidelity, and output
  inhibition under host faults.

Phase 5 implementation decisions:

- A single AO timing engine accepts rising encoder edges and plays one finite preloaded
  frame. Camera and illumination digital patterns receive that engine's sample clock,
  rather than accepting encoder triggers independently. Digital generation has a finite
  ``samples_per_frame * expected_frames`` budget and regenerates one frame onboard.
  Cross-board AO synchronization, active-low output interfaces, and cyclic triggering
  are outside this first executor.
- Both AO and DO must fit their onboard FIFOs. The driver must accept onboard-only
  regeneration, the exact routing, and the finite digital sample budget; unsupported
  properties or routes fail explicitly. Coerced timing is checked again against the
  frame/rearm/camera interval budget.
- Camera and illumination pulses leave a dark first/final sample. A separately wired
  inhibit is required before task preparation and first during abort. Neither the
  terminal samples nor successful software cleanup prove darkness after a stalled clock
  or failed host; that requires measured independent gating behavior.
- Raw position edges and physical frame-launch loopback edges use separate counters.
  Camera exposure-output counting is optional for a DAQ-only bench run and required
  evidence for camera acceptance. Software generated-sample totals are diagnostics, not
  a substitute for observed frame events.
- The shared ``NIDAQ`` factory reserves the new executor separately from legacy tasks
  and must reject uncertain task ownership or conflicting configured NI devices.
  Standalone bench execution is performed with Navigate closed. Production handoff of
  independently owned laser, shutter, stage, galvo, or focus resources remains a
  separate integration requirement.
- Native task-clear failures permanently retain unresolved ownership within the process.
  The NI wrapper can discard a task handle even when native release fails, so a later
  no-op ``close()`` is not recovery evidence. The executor reports
  ``requires_external_recovery``; legacy task-clear failures also prevent a new
  process-local encoder reservation. Safe-value writes and owner callbacks can be
  retried only when native task release is otherwise confirmed. No private-handle repair
  or automatic device reset is attempted.
- At the phase-5 checkpoint the development machine was macOS arm64 and NI-DAQmx was
  unavailable. The December commissioning record supersedes that environment for
  physical encoder tests on the installed Linux PXIe-1083/6738/6612 system; the 6363 was
  present but unused.
- Evidence reports keep DAQ electrical behavior, camera acceptance, and illumination
  fault gating separate, and bind findings to the exact configuration and capture
  hashes. The checker alone does not unlock the physical slab coordinator. The December
  bench supplies installed endpoint and owned-copy evidence; the later restricted
  physical GUI implementation adds production ownership and saving, while independent
  inhibition and general physical qualification remain open.
- The adversarial endpoint probe deliberately leaves AO armed after the finite DO
  budget. Evidence must show that AO accepted the extra input while camera and every
  declared illumination output emitted only the planned prefix. Probe the DO terminals
  upstream of the independent inhibit so host shutdown cannot mask an extra pulse. This
  tests finite digital containment, not an automatic N-event AO stop; an excess-input
  acquisition remains invalid. ``--probe-extra-input`` keeps the bench runner open for
  this capture and never reports a complete acquisition.

Implemented interfaces:

- `encoder_program.py <src/navigate/model/devices/daq/encoder_program.py>`__:
  ``AnalogOutput``, ``DigitalPulse``, ``EdgeCounter``, and ``EncoderProgram``, including
  versioned JSON and configuration/waveform fingerprints.
- `ni_encoder.py <src/navigate/model/devices/daq/ni_encoder.py>`__: inert
  ``NIEncoderExecutor`` with explicit ``prepare()``, ``arm()``, ``enable_outputs()``,
  ``poll()``, ``finish()``, and checked ``close()``. Task configuration/readbacks and
  observed CI counts remain available after cleanup. Finite digital completion also
  requires its full generated-sample budget. Unconfirmed native release retains the
  owner and requires external recovery.
- `ni.py <src/navigate/model/devices/daq/ni.py>`__: ``NIDAQ.create_encoder_sweep()``
  reserves a process-wide encoder owner without opening tasks. ``active_encoder_sweep``
  retains a session needing cleanup. Legacy operations, task callbacks, and reset cannot
  compete with the reservation; independent configured NI devices are excluded even
  where different terminal names alias physical pins or timing engines.
- `ni_encoder_bench.py <src/navigate/tools/ni_encoder_bench.py>`__: standalone
  validate/run/check commands. Physical execution requires ``--enable-outputs`` and a
  wiring revision. Failed attempts retain artifacts; ``BenchCleanupError`` retains an
  unresolved executor and ``retry_cleanup()`` preserves the same owner. Camera exposure
  loopback may drain after digital generation finishes.
- `encoder_qualification.py <src/navigate/model/devices/daq/encoder_qualification.py>`__:
  immutable requirements, timestamped signal/capture evidence, one/two-frame endpoint
  records, and independent ``passed``/``failed``/``incomplete`` scope reports. Checks
  reject different accepted event sets, ambiguous timestamp correspondence, dropped
  ready-time inputs, missing busy rejection, untested extra endpoint pulses, and
  incomplete host/link/power fault evidence.
- :doc:`ni_encoder_qualification`: standalone
  wiring, capture, fault-injection, artifact hashing, and recovery procedure. Raw
  instrument interpretation still requires review; the checker validates supplied
  evidence and does not authenticate its physical origin.

Phase 5 software validation (2026-11-28):

- **294 new tests passed**, plus **41 existing NI tests** (335 focused): 39 program, 51
  executor, 48 ownership, 117 qualification, and 39 bench-harness tests. The combined
  bench/executor test uses an injected NI driver and verifies one preload/start per
  waveform task with real saved execution artifacts. Native-clear failure tests
  reproduce the wrapper losing its handle and verify that a second no-op close cannot
  release ownership. The final CLI regression also stops offering cleanup retries if
  native handle loss first occurs during a retry. An additional **266-test phase-4/NI
  compatibility run passed**.
- Every newly used NI API was checked against isolated ``nidaqmx==1.5.0``, matching the
  Windows constraints; no native tasks were opened. New interfaces and decorators retain
  Python 3.9 compatibility.
- Repository pre-commit hooks pass. Current Ruff and Python 3.9-targeted type checks
  pass for the four new production modules. The modified legacy NI module retains only
  baseline errors (23 current Ruff findings versus 24 at baseline; 24 type errors versus
  26 at baseline). These unrelated legacy findings are not treated as new successful
  checks.
- The broad non-hardware/non-integration suite, with ``PYTHONPATH=src``, reported
  **4,630 passed, 48 failed, 14 skipped, 26 deselected** (543.66 seconds; 1,100
  warnings). All 48 failures had the same HDF5 ``bad object header version number``
  error from a generated ``test.h5`` left by an earlier interrupted run. The corrupt
  artifact was preserved outside the checkout; all **48 affected tests passed on rerun**
  (35.92 seconds), giving 4,678 passing tests across the broad run and its
  repaired-fixture rerun. The subsequent cleanup-prompt adjustment and one additional
  case passed the final 335-test focused run; no acquisition code changed after the
  broad run. No unexplained failures remain.
- The standalone RST procedure parses with warnings treated as errors. Pre-commit and
  whitespace checks pass. The test-generated GUI configuration rewrite was restored
  after verification.
- NI read/write calls use explicit timeouts, but native stop/clear calls do not expose a
  Python timeout. Neither software tests nor command return values establish bounded
  physical shutdown under driver/host faults. Physical captures remain required, and
  phase 5's overall acceptance checkbox stays open until they pass.

Phase 6 progress:

- ☒ Add an immutable cyclic program with one external start, a finite frame budget,
  exact cycle timing, and explicit encoder-monitor routing and tolerances.
- ☒ Add bounded timestamp monitoring that detects missing/extra encoder events, clock
  regression, interval error, cumulative phase drift, and incomplete evidence.
- ☒ Add single-start finite AO/DO generation with one preloaded frame regenerated
  onboard, independent event counts, and buffered encoder timestamps.
- ☒ Share exclusive NI ownership and failed-cleanup safeguards between encoder and
  cyclic execution.
- ☒ Add a standalone cyclic bench runner, deterministic injected-driver tests, and a
  physical measurement procedure.
- ☒ Complete focused and broader regression, formatting, lint, and type checks.
- ☐ Measure scan-start alignment, clock accuracy, encoder/cycle correspondence, finite
  endpoints, and fault inhibition on the installed NI system before enabling physical
  acquisition.

Phase 6 design boundaries:

- Cyclic output runs for a predetermined number of complete cycles. Stage endpoint
  timing does not substitute for this finite hardware budget. Camera and illumination
  retain one shared AO sample clock.
- Encoder events have their own expected count and timing. A buffered counter records
  elapsed timebase ticks at encoder edges; independent input counters retain raw event
  and output counts. Matching totals alone do not establish motion fidelity.
- The timestamp clock's relationship to the AO start and its nominal frequency must be
  measured. Declared tolerances are not measured calibration. A bounded arm lifetime
  must exclude an unobserved full 32-bit timestamp wrap.
- Phase 5 electrical qualification and physical ASI/camera ownership gates remain
  pending. Software execution and monitoring reports do not enable physical slab
  acquisition.

Phase 6 implemented interfaces and tested steps:

- `cyclic_program.py <src/navigate/model/devices/daq/cyclic_program.py>`__ adds frozen
  ``CyclicProgram`` and ``EncoderMonitorSpec`` records, versioned JSON, fingerprints,
  and explicit resource ownership. Exact rational cycle duration determines camera
  timing; there is no per-frame rearm gap.
- `cyclic_monitor.py <src/navigate/model/devices/daq/cyclic_monitor.py>`__ adds
  ``EncoderTimingMonitor`` and immutable ``EncoderMonitorSnapshot`` results. Raw data,
  read batches, and findings have explicit bounds. Progress snapshots avoid repeatedly
  copying the growing capture; final snapshots retain raw ticks, the observed arm
  elapsed time, and drain evidence. **91 pure-schema/monitor tests pass**.
- `ni.py <src/navigate/model/devices/daq/ni.py>`__ adds ``create_cyclic_sweep()``,
  ``active_sweep``, and ``active_cyclic_sweep``, sharing the existing reservation path
  and retaining encoder-only compatibility. **34 cyclic ownership tests and 89 existing
  ownership/legacy NI tests pass**.
- `ni_cyclic.py <src/navigate/model/devices/daq/ni_cyclic.py>`__ adds inert
  ``NICyclicExecutor``, with the same explicit lifecycle as the encoder executor plus a
  hardware-free ``snapshot(include_ticks=True)``. AO uses a single non-retriggerable
  start and a finite total sample budget; DO uses the same finite budget and AO clock.
  The monitor starts before output, uses a local 20 MHz source on a PXIe-6363/6612, and
  rejects unsupported capabilities or changed readbacks. **57 cyclic executor tests
  pass**.
- The shared executor now provides small protected timing/monitor hooks, retaining the
  phase-5 preload, discovery, safe-output, and ownership paths. A native clear
  interrupted by ``KeyboardInterrupt`` also retains uncertain ownership; it cannot be
  certified by a later no-op close. **57 encoder executor tests pass**, including six
  new interruption cases.
- Final cyclic monitoring stops the committed input task, with read auto-start disabled,
  before draining retained samples. Reads are bounded by declared capacity; edges
  arriving during stop or between readback queries remain observable. Refused stopped
  reads, failed stop, buffer/cursor disagreement, and late excess events invalidate the
  attempt. NI's documented stopped-buffer semantics and 30 newly used properties plus
  the counter-reader signature were checked against pinned ``nidaqmx==1.5.0``; physical
  acceptance was not tested.
- `ni_cyclic_bench.py <src/navigate/tools/ni_cyclic_bench.py>`__ validates without
  opening hardware and requires explicit output enable plus a wiring revision for
  physical execution. It saves exact programs, device/readback identity, counters, full
  raw timestamps and monitoring evidence, and unresolved cleanup status. A finalization
  deadline overrun cannot report success. **34 cyclic bench tests pass**, including
  actual executor/injected-driver artifact tests for nominal timing, drift, and failed
  reads. Shared encoder bench helpers retain owners even if cleanup or retry is
  interrupted; **40 encoder bench tests pass**.
- :doc:`ni_cyclic_qualification` documents
  scan-start alignment, finite endpoints, duplicate-start rejection, motion
  perturbations, load/overflow, camera acceptance, and fault-inhibit measurements.
  Neither timing validity nor an execution report is an electrical qualification or
  calibrated-coordinate result. Phase-5 encoder evidence must not be relabeled as cyclic
  qualification.

Phase 6 software validation (2026-11-28):

- **223 new tests pass**: 91 pure-schema/monitor, 57 cyclic executor, 34 cyclic
  ownership, 34 cyclic bench, and seven shared cleanup regressions. The combined
  phase-5/phase-6 focused run passed **558 tests**.
- Independent review covered stopped-buffer finalization, concurrent encoder arrivals,
  buffer ownership, timestamp-wrap bounds, shared device ownership, cancellation/cleanup
  retention, and bench artifacts. New modules and the modified shared executor/bench
  pass Python 3.9-targeted type checking; repository pre-commit hooks and current Ruff
  checks pass for these files. The standalone RST procedure parses with warnings treated
  as errors.
- The broad non-hardware/non-integration regression suite passed **4,902 tests, with 14
  skipped and 26 deselected**, using ``PYTHONPATH=src`` (574.24 seconds; 1,064
  warnings). The GUI tests' generated configuration rewrite was restored after
  verification. No unexplained failures remain.
- Physical measurements remain pending on the installed NI host; neither timing backend
  is enabled in the physical slab coordinator. The overall phase-6 checkbox remains open
  until its physical acceptance measurements pass.

The `NI DAQ implementation <src/navigate/model/devices/daq/ni.py>`__ currently uses
software restart behavior in its legacy external-trigger path. The new backends have
explicit hardware timing capabilities rather than simply setting ``external_trigger``.

+-------------------+------------------------------------------------------------------+
| Backend           | Required behavior                                                |
+===================+==================================================================+
| Encoder-triggered | Every accepted position event launches one preloaded finite      |
|                   | frame waveform                                                   |
+-------------------+------------------------------------------------------------------+
| Cyclic            | One scan-start event launches a periodic waveform for a          |
|                   | predetermined number of complete frame cycles                    |
+-------------------+------------------------------------------------------------------+

For **encoder triggering**:

- Use hardware retriggering.
- Preserve a fixed internal sample clock for the waveform.
- Include delays, illumination, scanner return, and rearm time in the minimum event
  interval.
- Ensure camera triggers and analog outputs cannot silently accept different event sets.
- Count position events and actual frame launches separately.

For **cyclic playback**:

- Use regenerated waveform data and a shared hardware timing reference.
- Finish after the planned number of frames.
- Continue recording encoder timing to check motion and establish coordinate quality.
- Detect disagreement between the expected motion interval and the acquisition sequence.

For both:

- Make camera-trigger width configurable; the current 4 ms pulse is unsuitable for 1
  kHz.
- Audit onboard memory, output-channel allocation, and counter/routing resources.
- Prefer onboard-only regeneration when the waveform fits.
- Define laser-off output states for completion and fault paths.
- Test the shortest actual trigger interval, not just the nominal average.

Use the quoted PXIe-6612 for timing measurements where its routing permits. If the
available NI routing cannot guarantee a required shared acceptance or fault-gating
behavior, identify that as a hardware requirement; do not substitute software timing.

*Acceptance gate:* a standalone electrical test demonstrates matching event sets,
waveform fidelity, correct first/last frames, and reliable stopping under host load.

.. _7-make-frame-identity-and-buffer-ownership-reliable-before-enabling-long-slab-scans:

7. Make frame identity and buffer ownership reliable before enabling long slab scans.
-------------------------------------------------------------------------------------

Phase 3 progress:

- ☒ Add immutable stream, receipt, timestamp, destination, frame-record, issue,
  reconciliation, and checkpoint records.
- ☒ Validate camera identities before attaching coordinates; preserve the armed sequence
  baseline and latch loss, duplicate, generation, and counter inconsistencies.
- ☒ Add bounded staging storage with generation-checked leases, nonblocking exhaustion,
  and exclusive consumption ownership through writes.
- ☒ Add opt-in synthetic and Hamamatsu receipt interfaces with explicit capabilities,
  count/slot observations, error reporting, and capture-epoch ownership.
- ☒ Add explicit indexed raw storage with isolated attempt directories, per-frame
  identities and validity masks, and a writer checkpoint handshake.
- ☒ Complete fault-injection, reopen, compatibility, broad regression, formatting, lint,
  type checks, and independent review.

Implemented interfaces:

- `frame_pipeline.py <src/navigate/model/frame_pipeline.py>`__: ``FrameStream``,
  ``FrameReceipt``, ``FrameRecord``, ``FrameLedger``, ``OwnedFramePool``, and the
  immutable checkpoint/reconciliation contracts.
- `frame_receipts.py <src/navigate/model/devices/camera/frame_receipts.py>`__:
  capability reporting and camera-local receipt tracking, used by the opt-in synthetic
  and Hamamatsu adapters.
- `indexed_frame_writer.py <src/navigate/model/features/indexed_frame_writer.py>`__:
  ``IndexedFrameWriter``, also exposed by ``ImageWriter.create_indexed_writer()``;
  ordinary sequential acquisition remains on its existing path.

Phase 3 boundaries to retain during later integration:

- A ``FrameStream`` identifies one acquisition/sweep/attempt/camera capture epoch. It is
  armed before capture starts; restarting requires a new stream. Source-camera sequence,
  source slot/generation, staging ownership, output indices, and physical sample height
  are distinct fields.
- The ledger validates receipts before creating frame records. Camera-order coordinates
  remain provisional: a camera may reject an input trigger while reporting consecutive
  transferred-image numbers. Completion requires independently observed launch and
  camera counts; encoder counts have a separately configured expectation. Unknown
  required counts, dropped images, or duplicate writes cannot produce a complete
  attempt.
- Final reconciliation is performed after draining, not as a progress poll. Faults
  remain sticky. The writer must checkpoint the exact written ordinals, and every
  staging lease must be released before completion.
- Staging buffers are preallocated and bounded. Exhaustion raises immediately so the
  future sweep coordinator can abort. A consumer retains exclusive ownership throughout
  writing; another owner cannot release or reuse that allocation midway through the
  write.
- A Python lease cannot protect a vendor DMA ring. Synthetic copies are protected by the
  producer lock and checked source generation. At the phase-3 checkpoint Hamamatsu
  advertised ``stable_copy=False`` and rejected live-buffer copying. Phase 7
  subsequently added opt-in SDK-owned copying; the December bench adds standalone
  full-frame disk evidence. The later December physical GUI implementation composes that
  path with production coordinator ownership and frame identities for the installed
  scope-only profile; broader camera modes remain unqualified.
- Available timestamps are labeled as host monotonic receipt observations, never
  exposure timestamps. Camera counter regression or unqualified rollover fails
  explicitly; no counter modulus or clock relationship is guessed.
- The phase-3 raw store is local Zarr with pixel axes
  ``(position, timepoint, channel, z, y, x)``, fixed declared shapes, per-frame JSON
  records, and an independent validity mask. Unwritten planes remain holes. Every
  attempt uses a new directory; existing paths and duplicate destinations are rejected.
  This is not an OME-Zarr/BDV export.
- Storage/validation faults prevent a successful completion checkpoint. Full frozen-plan
  manifests, restart/resume policy, calibrated exports, and production-throughput
  qualification remain in later phases. This phase does not register an acquisition mode
  or replace the model's per-frame loop.

Phase 3 validation (2026-11-28):

- **135 new tests passed**: 46 identity/accounting/ownership tests, 40 camera
  receipt/cleanup tests, 45 indexed writer tests, and four combined synthetic
  receipt-to-reopened-storage tests.
- The focused camera/model/writer/storage regression run passed **818 tests** with 14
  hardware/integration tests deselected. After cleanup corrections, another 90
  camera/API tests passed. The first broad run exposed a legacy synthetic preparation
  regression: setup can precede buffer allocation. This behavior is restored while
  receipt capture still requires explicit buffers/capacity; all 52 affected
  camera/microscope/settings tests and the final 135-test phase-3 run passed.
- Reopen checks verify pixel/record agreement, reverse and out-of-order destinations,
  preserved gaps, failed triggers despite consecutive camera sequences, stalled writers,
  and incomplete-attempt checkpoints. Deterministic thread tests hold a consumer while
  verifying that its slot cannot be released/reused and other slots remain available.
- Final broad regression run: **4,204 passed, 14 skipped, 26 deselected** using
  ``-m "not hardware and not integration"`` (557 seconds). The run emitted 1,064
  warnings from existing code/dependencies. The GUI tests' configuration-file rewrite
  was restored afterward.
- Repository pre-commit hooks passed. Current Ruff checks passed for new modules/tests;
  Python 3.9-targeted basedpyright error checks passed for the new pipeline, receipt
  helper, and indexed writer modules. ``git diff --check`` passed.
- Independent review is complete. Review corrections retain shared cleanup failure state
  across legacy/receipt modes and ensure a failed final count query cannot bypass buffer
  release or prevent a later cleanup retry.
- No physical camera, stage or DAQ qualification was performed at this phase-3
  checkpoint. Later copy support, standalone hardware results and restricted GUI
  integration are recorded in phase 7 and the December commissioning section; these do
  not qualify other physical profiles.

Run the phase-3 tests with:

.. code:: bash

   PYTHONPATH=src uv run --no-sync python -m pytest -p no:cov -o addopts= \
       test/model/test_frame_pipeline.py \
       test/model/test_frame_pipeline_storage.py \
       test/model/devices/camera/test_frame_receipts.py \
       test/model/features/test_indexed_frame_writer.py

This is essential to your “no missed frames” requirement.

The current `Hamamatsu frame
API <src/navigate/model/devices/APIs/hamamatsu/HamamatsuAPI.py>`__ returns
circular-buffer slots and can log an overrun while returning the most recent available
frames. A reused buffer slot is not a persistent image identity.

Add a receipt interface that exposes, when supported:

- Absolute camera frame sequence/count.
- Buffer slot and generation.
- Camera or frame-grabber timestamp.
- Explicit overrun/loss information.
- Acquisition and sweep identifiers.

Associate each image with an explicit ``FrameRecord``:

.. code:: text

   acquisition_id, sweep_id, attempt_id
   height_index, row_index, segment_index
   camera/view, channel, frame_ordinal
   camera_sequence, buffer_slot, buffer_generation
   timestamps and their clock/provenance
   planned coordinates, measured timing quality
   explicit destination indices

Validate receipts **before assigning coordinates and passing frames to the writer**. The
current model saves batches before running some data-feature validation, so this
ordering needs a dedicated path.

The receiver and writer need bounded queues and explicit buffer ownership. A buffer must
not be reused while an outstanding write still references it. Preview and MIP updates
may skip frames; saved acquisition data may not.

Reconcile, according to the configured schedule:

- Expected position events.
- Accepted frame launches.
- Per-camera frame events.
- Received unique frames.
- Successfully written frames.

Handle hardware counter rollover and clock synchronization explicitly.

If a frame is missing, do not renumber subsequent frames to close the gap. Mark that
sweep attempt incomplete.

*Acceptance gate:* injected drops, duplicates, buffer wrapping, overwritten slots, and
writer stalls are detected without silently corrupting spatial indexing.

.. _8-save-raw-sweeps-with-enough-metadata-to-reconstruct-all-heights-and-views:

8. Save raw sweeps with enough metadata to reconstruct all heights and views.
-----------------------------------------------------------------------------

Extend `ImageWriter <src/navigate/model/features/image_writer.py>`__ to accept explicit
frame destinations for this mode. Its current sequential indexing is insufficient for
retries, reverse scans, and independently identified height bands.

Keep raw sweeps independently identifiable. For compatibility, a position ID can
represent:

[ (\\text{height},\\text{slow row},\\text{fast segment}) ]

Preserve those structured fields separately in metadata. The within-sweep frame index is
a scan coordinate; it is not automatically physical vertical height.

Save:

- Frozen acquisition plan and calibration identifiers.
- Requested and confirmed camera settings.
- Actual encoder spacing and commanded/read-back speed.
- Motion direction, trigger delays, row timing, illumination timing.
- Per-view spatial transforms.
- Event counts, missing-frame status, and timing quality.
- Valid reconstruction region and padding.
- Sweep attempt and completion status.

Write data incrementally while a sweep is running, but mark the sweep **complete only
after validation and a writer checkpoint**. This avoids holding an entire sweep in
memory while still distinguishing valid data from a partial attempt.

Phase 8 implements separate offline export paths instead of routing Continuous Slab
through the legacy sequential metadata writers:

- `The checked source reader <src/navigate/model/slab_reader.py>`__ derives shapes,
  stream identities and valid attempts from the frozen plan and checkpoints, so the new
  mode cannot fall through to an assumed single-plane acquisition.
- `Slab BDV metadata <src/navigate/model/metadata_sources/slab_bdv_metadata.py>`__ and
  `the streaming exporter <src/navigate/model/data_sources/slab_bdv_export.py>`__ write
  calibrated per-sweep transforms, typed pixels and XYZ/ZYX conventions without changing
  legacy BDV behavior. Raw exports compose the retained crop offset exactly once;
  grouped row timing must be resampled first.
- `The reconstruction/export entry point <src/navigate/model/slab_export.py>`__ writes
  corrected Cartesian OME-NGFF 0.4 Zarr or BDV. Versioned export provenance retains the
  full raw transform, source identity, processing profile, original attempts and
  missing-source coverage. Volumes remain separate and have one resolution level; image
  fusion and pyramids are not implemented.

Only complete selected outputs publish completion; cancellation and failures retain
explicit state and partial data. The original raw source remains unchanged. Current
software tests independently reopen the written XML/HDF5/Zarr; a Fiji/BigDataViewer
opening check remains pending because a Java runtime is unavailable locally.

*Acceptance gate:* reopening saved data recovers the original frame identities, sweep
placement, height offsets, and incomplete-attempt status.

.. _9-implement-optical-deskew-and-rolling-shutter-correction-as-one-reconstruction:

9. Implement optical deskew and rolling-shutter correction as one reconstruction.
---------------------------------------------------------------------------------

Use a coordinate model of the form:

[ \\mathbf p = \\mathbf o\_{\\text{height,row,view,channel}} +\\mathbf a_u u +\\mathbf
a_r r +\\mathbf b\_{\\text{fast}}s_k +\\mathbf
v\_{\\text{sample}}\\tau\_{\\text{view}}(r) ]

The terms represent:

- Sweep origin, including height and slow-axis placement.
- Camera column and row coordinates.
- Fast-axis position at frame (k).
- Motion during the row’s acquisition-time offset.

Include trigger latency and the illumination/exposure midpoint in the timing convention.

For constant velocity and linear row timing, this becomes one affine transform per
sweep/view/channel/direction. Preserve the Quest’s paired-row timing for an optional
exact correction.

Compose:

- Optical geometry.
- Rolling-shutter correction.
- Scan-direction handling.
- Height and row placement.
- Per-view registration.

Apply them in **one resampling operation**. Also account for image flips applied before
saving; native sensor row order and saved image row order may differ.

If measured motion departs materially from the affine model, use trajectory-based
reconstruction or flag the sweep as unsuitable for affine correction. Never label
assumed motion as measured position.

Full-resolution reconstruction should run outside the acquisition timing path. An
asynchronous reduced-resolution preview can show coverage and alignment during
acquisition.

Phase 8 software now provides
```SweepTransform`` <src/navigate/tools/slab_reconstruction.py>`__ and `bounded one-pass
sampling <src/navigate/model/slab_resampling.py>`__ for offline workers. Global/linear
row timing produces an exact affine; grouped timing is exact at sensor-row centers and
interpolated between adjacent rows. Optional illumination timing describes a uniform
window relative to each row's exposure start, not a globally pulsed laser clipped
differently by rolling rows. Native/saved row order, crop, trigger latency and
exposure/illumination midpoint are explicit. Non-affine motion is rejected rather than
reconstructed from assumed velocity. Live reduced-resolution preview and
measured-trajectory reconstruction remain separate work.

*Acceptance gate:* synthetic landmarks reconstruct correctly across directions, views,
rows, and heights; moving-bead measurements establish residual registration error and
PSF broadening.

.. _10-add-channelview-scheduling-and-serpentine-operation-in-controlled-increments:

10. Add channel/view scheduling and serpentine operation in controlled increments.
----------------------------------------------------------------------------------

A diSPIM-like orientation does not necessarily imply simultaneous dual-view acquisition,
so represent views explicitly and support a single view cleanly.

Initially:

- Acquire one channel/illumination-view group per sweep.
- Perform filter, exposure, and focus changes between completed sweeps.
- Arm all cameras participating in a group together.
- Drain and validate each camera independently before advancing.

Later, hardware-interleaved channels or alternating views can reduce overhead. However,
successive exposures occur at different specimen positions during continuous motion.
Their metadata must retain those offsets; they must not be assigned the same nominal
plane without correction.

Start with unidirectional sweeps and a dark return. Add serpentine acquisition after
qualifying:

- Reverse-direction encoder behavior and endpoint inclusion.
- Mechanical take-up and constant-velocity margins.
- Reverse-direction rolling shear.
- Explicit frame-to-position indexing.
- Alignment between forward and reverse strips.

Keep native ASI multi-line scanning as a subsequent optimization. It requires reliable
line identification and enough buffering to handle hardware-controlled turnarounds.

*Acceptance gate:* overlapping forward/reverse acquisitions and multiview data register
within the chosen tolerance.

.. _11-define-interruption-retry-and-restart-behavior:

11. Define interruption, retry, and restart behavior.
-----------------------------------------------------

Separate normal completion, user cancellation, and acquisition faults.

For normal completion, let the last intended exposure and readout finish. For a fault,
inhibit illumination and new exposures promptly, stop motion safely, and preserve
whatever valid data can still be drained.

Examples requiring an incomplete sweep include:

- Camera or DAQ rejected an event.
- Camera buffer overflow.
- Missing scan-start signal.
- Stage motion inconsistent with the acquisition plan.
- Writer backlog exceeding available buffer capacity.
- Failure to receive the expected final frames.

Retry the **whole affected sweep** with a new attempt identifier. Do not silently
overwrite the original attempt.

A resumable manifest should identify completed sweeps and their calibration/settings. On
restart, validate the current setup and reacquire incomplete sweeps from their planned
beginnings.

Cleanup must attempt every relevant device even if one operation fails, and restore the
settings changed by this mode: speeds, scan settings, camera trigger configuration, DAQ
state, and polling state.

*Acceptance gate:* cancellation and faults injected at every lifecycle state leave the
system recoverable and the saved dataset unambiguous.

.. _12-qualify-the-implementation-in-stages-including-the-future-camera:

12. Qualify the implementation in stages, including the future camera.
----------------------------------------------------------------------

Expand SyntheticDAQ, SyntheticStage, and SyntheticCamera into a deterministic sweep
simulator. Use a virtual clock to model continuous trajectories, encoder crossings,
rolling rows, camera busy intervals, frame loss, and delayed saving. The current
sleep-based synthetic behavior is insufficient for these tests.

The qualification sequence should be:

+----------------------------------+---------------------------------------------------+
| Stage                            | What it establishes                               |
+==================================+===================================================+
| Pure geometry tests              | Correct coordinates, overlap, height placement,   |
|                                  | endpoint conventions                              |
+----------------------------------+---------------------------------------------------+
| Synthetic integration            | Correct lifecycle, identities, retries, metadata, |
|                                  | reconstruction                                    |
+----------------------------------+---------------------------------------------------+
| Mock device tests                | Correct ASI commands and NI task configuration    |
+----------------------------------+---------------------------------------------------+
| Electrical bench test            | Actual trigger acceptance, waveform timing,       |
|                                  | first/last-frame behavior                         |
+----------------------------------+---------------------------------------------------+
| Single Quest sweep               | Full-frame acquisition at a validated rate and    |
|                                  | exposure                                          |
+----------------------------------+---------------------------------------------------+
| Bead volume                      | Spatial accuracy and blur against a stationary    |
|                                  | reference                                         |
+----------------------------------+---------------------------------------------------+
| Multi-row, multi-height specimen | Coverage, stitching, depth placement, and focus   |
|                                  | behavior                                          |
+----------------------------------+---------------------------------------------------+
| Sustained slab acquisition       | No frame loss or buffer overwrite over            |
|                                  | representative run duration                       |
+----------------------------------+---------------------------------------------------+
| Yooka qualification              | Camera adapter, timing, data transport, and       |
|                                  | storage at its selected bit depth                 |
+----------------------------------+---------------------------------------------------+

For the Quest, use the existing confirmed timing readbacks to determine the allowable
rate. An 800 µs exposure is a reasonable commissioning candidate, with signal quality
deciding the final value.

For the Yooka, define the common timing and frame-receipt interfaces now, but treat its
driver and sustained acquisition qualification as separate work. I did not find a
Yooka/Prodrive adapter in the current camera directories. Handling 1 kHz trigger signals
does not establish that the image pipeline can sustain approximately 21 GB/s.

Run targeted tests first, format changed Python with Black, run relevant lint/type
checks, then the broadest practical non-hardware suite with ``PYTHONPATH=src``. Hardware
qualification remains separately reported.

I would split delivery into these reviewable changes:

====== ============================================================================
Change Deliverable
====== ============================================================================
1      Axis roles, calibration schema, immutable slab planner, coverage tests
2      ASI scan capability discovery and corrected command interfaces
3      Frame identities, loss reporting, buffer ownership, explicit writer indexing
4      Sweep coordinator and deterministic synthetic end-to-end acquisition
5      Encoder-triggered NI execution and electrical qualification
6      Cyclic NI execution with encoder monitoring
7      Slow-axis/height UI, persistent manifests, validated Quest slab acquisition
8      Composed reconstruction and calibrated BDV/export support
9      Serpentine/native raster optimizations and multiview scheduling
10     Yooka adapter and sustained high-throughput qualification
====== ============================================================================

The first usable release should already acquire **multiple slow-axis rows at multiple
physical heights**, save validated raw sweeps, and provide calibrated reconstruction.
Serpentine scanning, native multi-line rastering, and high-speed channel interleaving
can then improve throughput without changing the underlying acquisition and coordinate
model.

Implementation log
------------------

Use this table to record completed work, validation evidence, and the next action.
Preserve hardware qualification separately from synthetic or mocked results.

+------------+-----------------------+---------------------------------------------+---------------------------+
| Date       | Deliverable /         | Change or evidence                          | Remaining work            |
|            | decision              |                                             |                           |
+============+=======================+=============================================+===========================+
| 2026-11-27 | Plan saved            | Discussion preserved; no implementation     | Begin axis roles,         |
|            |                       | completed                                   | calibration schema, and   |
|            |                       |                                             | pure slab planner         |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-27 | Phase 1: schema       | Added immutable axis/view records,          | Integration with          |
|            |                       | configurable roles, schema version 1, JSON  | installed-device          |
|            |                       | round-trip validation, and physical-axis    | discovery remains phase 2 |
|            |                       | alias checks                                |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-27 | Phase 1: planner      | Added frozen sampling/sweep/slab records,   | Hardware-backed sweep     |
|            |                       | calibrated polygon coverage,                | preparation remains later |
|            |                       | rows/heights/focus planning, explicit       | work                      |
|            |                       | endpoints, and full travel-limit checks     |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-27 | Phase 1: validation   | 199 focused tests passed; broad run 3,792   | Begin phase 2: ASI        |
|            | complete              | passed / 14 skipped / 26 deselected;        | capability discovery and  |
|            |                       | pre-commit, Ruff, type error checks, and    | command interfaces        |
|            |                       | whitespace validation passed                |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-27 | Phase 2: capability   | Added read-only discovery, immutable        | Managed MS2000 lifecycle  |
|            | and command           | protocol records, controller-family         | awaits a qualified        |
|            | interfaces            | handling, axis mapping, and checked         | state/readback contract   |
|            |                       | physical-unit scan preparation              |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-27 | Phase 2: runtime      | Added shared transaction scopes, owned-card | Electrical and mechanical |
|            | ownership and         | mutation guards, setting snapshots, bounded | qualification remains     |
|            | recovery              | stop, rollback, and recoverable restoration | separate                  |
|            |                       | failures; included backlash in travel       |                           |
|            |                       | bounds and kept IN0 disabled after          |                           |
|            |                       | incomplete restoration                      |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-27 | Phase 2: validation   | 257 new tests; 646 focused tests passed;    | Begin phase 3: frame      |
|            | complete              | broad run 4,069 passed / 14 skipped / 26    | identities, loss          |
|            |                       | deselected; independent review, pre-commit, | reporting, buffer         |
|            |                       | current Ruff, new-module type error checks, | ownership, and explicit   |
|            |                       | and whitespace validation passed            | writer indexing           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 3: identities   | Added immutable receipt/destination         | Connect to the phase-4    |
|            | and ownership         | records, sticky accounting faults, explicit | sweep coordinator         |
|            |                       | event-count reconciliation, and bounded     |                           |
|            |                       | owned staging buffers                       |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 3: camera       | Added opt-in synthetic receipt/copy support | Qualify a DCAM            |
|            | receipts              | and checked Hamamatsu transfer metadata;    | stable-copy or lease path |
|            |                       | unknown hardware copy ownership remains     | before physical sweep     |
|            |                       | unsupported explicitly                      | acquisition               |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 3: indexed      | Added attempt-isolated raw Zarr storage,    | Full plan manifests and   |
|            | writer                | explicit destinations, frame metadata and   | calibrated export remain  |
|            |                       | validity masks, and checkpoint              | later phases              |
|            |                       | acknowledgements                            |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 3: validation   | 135 new tests passed; focused regression    | Begin phase 4: sweep      |
|            | complete              | 818 passed; affected compatibility targets  | coordinator and           |
|            |                       | 52 passed; final broad run 4,204 passed /   | deterministic synthetic   |
|            |                       | 14 skipped / 26 deselected; independent     | end-to-end acquisition    |
|            |                       | review, formatting, lint, new-module type   |                           |
|            |                       | checks, and whitespace checks passed        |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 4: coordinator  | Added validated sweep contracts, full-plan  | Physical adapters remain  |
|            | and writer ownership  | preflight, ordered lifecycle, bounded       | gated pending             |
|            |                       | receipt/write draining, isolated retries,   | qualification             |
|            |                       | cancellation, restoration, and persistent   |                           |
|            |                       | execution outcomes                          |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 4:              | Added a virtual clock and continuous        | Physical ASI/NI/camera    |
|            | deterministic         | stage/encoder, finite DAQ, camera/readout   | activation and            |
|            | synthetic acquisition | and writer-delay models; combined tests     | qualification remain      |
|            |                       | reopen multi-row/height/view/channel raw    | later phases              |
|            |                       | sweeps and retain failed attempts           |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 4: validation   | 181 new tests passed; 557 earlier-phase     | Begin phase 5:            |
|            | complete              | regression tests passed; final broad run    | encoder-triggered NI      |
|            |                       | 4,385 passed / 14 skipped / 26 deselected;  | execution and electrical  |
|            |                       | independent review, pre-commit, current     | qualification             |
|            |                       | Ruff, new-module type error checks, and     |                           |
|            |                       | whitespace checks passed                    |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 5: timing       | Added immutable single-engine encoder       | Complete NI executor,     |
|            | architecture and      | programs with shared-clock digital          | ownership, bench tooling, |
|            | program               | patterns, finite digital frame budgets,     | and software regression   |
|            |                       | explicit resource/counter routing, safe     |                           |
|            |                       | values, and timing validation; 39 initial   |                           |
|            |                       | program tests passed                        |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 5:              | Verified the supplied quote and read-only   | Run the documented        |
|            | qualification         | local NI runtime availability; quoted       | electrical captures on    |
|            | environment           | hardware is not an installed inventory and  | the installed NI          |
|            |                       | native DAQmx execution is unsupported on    | acquisition computer;     |
|            |                       | this Mac                                    | retain this acceptance    |
|            |                       |                                             | gate as pending           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 5: NI executor  | Added preloaded AO/DO execution with one    | Final broad software      |
|            | and ownership         | shared acceptance clock, finite digital     | regression and            |
|            |                       | frame budget, independent observed          | installed-hardware        |
|            |                       | counters, safe-state recovery, and retained | electrical qualification  |
|            |                       | exclusive ownership; verified new APIs      |                           |
|            |                       | against pinned NI Python 1.5.0              |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 5: bench and    | Added explicit standalone execution,        | Archive physical captures |
|            | evidence tooling      | bounded offline capture loading,            | and review each           |
|            |                       | configuration-bound scoped reports, and     | qualification scope       |
|            |                       | documented normal/early/endpoint/load/fault | before enabling           |
|            |                       | captures; 335 focused tests passed after    | microscope acquisition    |
|            |                       | independent endpoint/correspondence and     |                           |
|            |                       | native-clear recovery review                |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 5: software     | 294 new tests; 335 focused tests passed;    | Physical electrical       |
|            | validation complete   | broad run plus repaired-fixture rerun       | qualification remains     |
|            |                       | validated 4,678 tests, followed by the      | pending on the installed  |
|            |                       | final cleanup-prompt regression;            | NI host; phase 5's        |
|            |                       | formatting, lint, new-module type checks,   | overall gate remains open |
|            |                       | RST parsing, and whitespace checks passed   |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 6: cyclic       | Added immutable single-start cyclic         | Integrate the NI          |
|            | schema and timing     | programs, independently specified encoder   | execution and bench       |
|            | monitor               | timing, exact cycle-period checks, bounded  | evidence paths            |
|            |                       | raw timestamp capture, and auditable final  |                           |
|            |                       | elapsed/drain evidence; 91 tests passed     |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 6: finite NI    | Added finite regenerated AO/DO, committed   | Electrical timing, source |
|            | execution and shared  | buffered encoder capture, stopped-buffer    | alignment, and physical   |
|            | ownership             | final drain, independent counts, and shared | resource handoff remain   |
|            |                       | encoder/cyclic ownership; 57 cyclic         | separate qualification    |
|            |                       | executor and 34 cyclic ownership tests      | requirements              |
|            |                       | passed                                      |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 6: bench and    | Added standalone validation/execution, full | Complete broad software   |
|            | failure artifacts     | raw timestamp artifacts, exact completion   | regression; acquire and   |
|            |                       | checks, and cancellation/cleanup retention; | review physical cyclic    |
|            |                       | 34 cyclic bench tests and the combined      | captures on the NI host   |
|            |                       | 558-test focused suite passed               |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 6: software     | 223 new tests; 558 focused tests passed;    | Installed-hardware cyclic |
|            | validation complete   | full regression 4,902 passed / 14 skipped / | timing and encoder        |
|            |                       | 26 deselected; independent review,          | alignment qualification   |
|            |                       | formatting, lint, new-interface type        | remain pending; physical  |
|            |                       | checks, RST parsing, and whitespace checks  | acquisition gates stay    |
|            |                       | passed                                      | closed                    |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 7: durable      | Added a full immutable plan manifest,       | Final UI integration and  |
|            | manifests and resume  | atomic attempt journal, exclusive           | broad software            |
|            |                       | ownership, settings/metadata verification,  | regression; pixel content |
|            |                       | safe incomplete-sweep retries, and worker   | is not hashed             |
|            |                       | progress; 90 manifest/coordinator tests     |                           |
|            |                       | passed after Windows and symbolic-path      |                           |
|            |                       | review fixes                                |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 7: Quest        | Added exact installed-setting reports and   | Physical copying          |
|            | software readiness    | opt-in SDK-owned MONO16 copying with        | throughput, trigger       |
|            | and buffer ownership  | checked transfer counts, frame stamps,      | correspondence, image     |
|            |                       | overwrite guards, bounded receipts,         | quality and sustained-run |
|            |                       | retained post-stop draining and             | qualification remain      |
|            |                       | failed-cleanup ownership; 179               | pending                   |
|            |                       | camera-focused tests passed                 |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 7: model worker | Added read-only calibration import,         | Finish UI bridge          |
|            | and frozen setup      | immutable previews, separate asynchronous   | integration and broad     |
|            |                       | acquisition/cancel/status commands,         | software regression       |
|            |                       | conservative ownership recovery, common     |                           |
|            |                       | exposure validation, and a synthetic        |                           |
|            |                       | demonstration calibration; 42               |                           |
|            |                       | service/model-boundary tests passed and 146 |                           |
|            |                       | focused model/coordinator regression tests  |                           |
|            |                       | passed before final UI additions            |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 7: physical     | User explicitly postponed physical-device   | Keep physical execution   |
|            | test decision         | testing until a different computer is       | blocked and the overall   |
|            |                       | available. Added                            | phase-7 acceptance gate   |
|            |                       | ``docs/QUEST_SLAB_QUALIFICATION.rst`` and   | open                      |
|            |                       | ``docs/CONTINUOUS_SLAB_ACQUISITION.rst``    |                           |
|            |                       | with current software scope and             |                           |
|            |                       | commissioning steps                         |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 7: desktop      | Added separate acquisition-selector/menu    | Physical composition and  |
|            | integration and       | setup, worker calibration loading, frozen   | acceptance remain pending |
|            | independent review    | preview/start, received/saved progress,     |                           |
|            |                       | Quest readiness display, safe               |                           |
|            |                       | cancellation/exit, explicit idle recovery   |                           |
|            |                       | and guards against configuration shortcuts; |                           |
|            |                       | 242 focused UI/legacy tests and 276         |                           |
|            |                       | combined phase-specific tests passed.       |                           |
|            |                       | Cross-review fixes cover worker startup,    |                           |
|            |                       | uncertain RPC outcomes, Windows journal     |                           |
|            |                       | flushing, symbolic output paths and Tk menu |                           |
|            |                       | handling                                    |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 7: broad        | Full suite with this checkout on            | Physical composition and  |
|            | software regression   | ``PYTHONPATH``: 5,125 passed / 14 skipped / | acceptance remain pending |
|            |                       | 26 deselected, 1,064 warnings, 577.90       |                           |
|            |                       | seconds. A final 219-test targeted run also |                           |
|            |                       | passed after explicit type declarations and |                           |
|            |                       | two additional manifest byte-limit tests;   |                           |
|            |                       | new-module lint/types, repository hooks and |                           |
|            |                       | both RST guides pass                        |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 7: final        | Final legacy camera/model, manifest,        | Keep the overall phase-7  |
|            | software verification | service and UI recheck: 453 passed / 4      | checkbox open for         |
|            |                       | deselected (66.15 seconds). This includes   | physical ASI/NI/Quest     |
|            |                       | both byte-limit cases added after broad     | composition and           |
|            |                       | collection, for 225 new tests in phase 7.   | installed-device          |
|            |                       | New-module type checks and changed legacy   | qualification             |
|            |                       | interfaces have no new type errors;         |                           |
|            |                       | unchanged legacy typing debt remains.       |                           |
|            |                       | Restored the test-generated GUI             |                           |
|            |                       | configuration rewrite                       |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 8: composed     | Added immutable timing/calibration schemas  | Integrate exported        |
|            | calibrated geometry   | and one composed mapping for optics, signed | source-bound profiles and |
|            |                       | motion, rows/heights, saved flips,          | final end-to-end          |
|            |                       | grouped-row timing and registration; 109    | landmarks; physical       |
|            |                       | geometry tests passed                       | timing/PSF evidence       |
|            |                       |                                             | remains open              |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 8: bounded      | Added center-based Cartesian grids, inverse | Complete corrected output |
|            | reconstruction        | mapping, one-pass linear/nearest sampling,  | integration and broad     |
|            |                       | validity masks, adaptive chunks,            | software regression       |
|            |                       | cancellation and memory/voxel limits; 65    |                           |
|            |                       | resampling tests passed                     |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 8: checked      | Added exclusive source ownership, immutable | Complete                  |
|            | offline source access | manifest/attempt validation, explicit       | acquisition-to-export     |
|            |                       | missing-coverage policy and bounded raw     | tests; raw pixel contents |
|            |                       | mmap region reads; 26 reader tests passed   | remain unhashed           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 8: calibrated   | Added typed single-resolution XML/HDF5 with | Final wrapper integration |
|            | BDV export            | complete calibrated affine placement,       | and independent reopening |
|            |                       | uint16/float32 preservation, masks, source  | tests; Fiji/BigDataViewer |
|            |                       | identities and robust cancellation/failure  | validation awaits a Java  |
|            |                       | publication; 70 tests, formatting, lint and | runtime                   |
|            |                       | type checks passed; independent review      |                           |
|            |                       | confirmed current BDV 10.6.4 format         |                           |
|            |                       | conventions                                 |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 8: offline      | Added                                       | Recheck after final       |
|            | workflow              | ``docs/CONTINUOUS_SLAB_RECONSTRUCTION.rst`` | orchestration integration |
|            | documentation         | covering source-bound profiles,             |                           |
|            |                       | row-relative illumination, exact grouped    |                           |
|            |                       | timing, raw/corrected exports, masks,       |                           |
|            |                       | memory/volume limits, partial outputs and   |                           |
|            |                       | physical/viewer acceptance; linked the      |                           |
|            |                       | commissioning guide. Both RST guides parse  |                           |
|            |                       | without warnings, the example profile loads |                           |
|            |                       | successfully, and CLI help matches          |                           |
|            |                       | documented options                          |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 8: component    | Combined geometry/resampling/reader/BDV     | Finish real               |
|            | integration           | run: 270 passed. Production-module          | acquisition-to-export     |
|            | checkpoint            | repository hooks passed after review fixes; | integration/fault tests,  |
|            |                       | physical and Java/Fiji validation remain    | final review, and broad   |
|            |                       | explicitly separate                         | software regression       |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 8: complete     | Combined phase-8 run: 331 passed, including | Final broad regression;   |
|            | offline export        | 41 saved-data integration tests and 20      | physical moving-bead/PSF  |
|            | integration           | memory/cancellation/publication tests.      | and Java/Fiji acceptance  |
|            |                       | Independent review, all new-file lint/type  | remain pending            |
|            |                       | checks, repository hooks, JSON/CLI examples |                           |
|            |                       | and RST validation passed                   |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 8: final        | Full non-hardware/non-integration suite:    | Phase-8 software is       |
|            | software verification | 5,458 passed / 14 skipped / 26 deselected,  | complete; keep the        |
|            |                       | 1,058 warnings, 588.64 seconds. All 331     | overall checkbox open for |
|            |                       | phase-8 tests are included. All new-file    | physical                  |
|            |                       | lint/types, repository hooks and whitespace | moving-bead/PSF/overlap   |
|            |                       | checks pass; restored test-generated GUI    | measurements and actual   |
|            |                       | configuration                               | Fiji/BDV loading          |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 9: geometry and | Added signed serpentine traversal, three    | Physical reverse          |
|            | motion scheduling     | execution orders, explicit                  | endpoints, backlash,      |
|            |                       | simultaneous-view groups and shared         | overlap and PSF           |
|            |                       | covering trajectories with travel-limit     | qualification remains     |
|            |                       | checks; 50 new planning tests pass. Added   | postponed                 |
|            |                       | retained synthetic positions and bounded    |                           |
|            |                       | transition totals with 19 new tests         |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 9: simultaneous | Added one shared synthetic motion/DAQ       | One channel per shared    |
|            | acquisition and       | timeline with independent camera            | pass; delayed or          |
|            | persistence           | buffers/writers, atomic group journals,     | interleaved               |
|            |                       | whole-group retry/resume, per-view timing   | camera/channel triggers   |
|            |                       | provenance and scheduling controls. 59      | need a separate event     |
|            |                       | multiview, 31 integration and 12 UI tests   | schedule                  |
|            |                       | pass; a manifest produced by the phase-8    |                           |
|            |                       | commit retains its identity and resumes     |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 9: guarded      | Added same-card XY eligibility and          | Native pixel-saving       |
|            | native raster tooling | reversible ASI multiline staging,           | ASI/NI/camera backend and |
|            |                       | independently identified line/frame         | physical line-event       |
|            |                       | reconciliation, bounded control simulation  | receiver remain           |
|            |                       | and qualification guide. 73 new native      | unimplemented; native     |
|            |                       | tests and 82 existing ASI tests pass        | physical start is blocked |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 9: independent  | All 244 new tests pass together in 5.61     | Complete the broad        |
|            | software review       | seconds. Review fixes cover sequential      | regression with source    |
|            |                       | per-view timing provenance, representable   | frozen                    |
|            |                       | native timing, linear-time candidate checks |                           |
|            |                       | and preservation of shared stage/DAQ fault  |                           |
|            |                       | injection. Formatting, lint, Python 3.9     |                           |
|            |                       | typing, repository hooks and all three      |                           |
|            |                       | updated guides pass                         |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-28 | Phase 9: final        | Full non-hardware/non-integration suite:    | Serpentine and            |
|            | software verification | 5,702 passed / 14 skipped / 26 deselected,  | simultaneous-view         |
|            |                       | 1,068 warnings, 600.40 seconds. Includes    | synthetic acquisition are |
|            |                       | all 244 new phase-9 tests. Restored the     | complete. Keep the        |
|            |                       | test-generated GUI configuration rewrite;   | overall phase-9 checkbox  |
|            |                       | final repository hooks and whitespace       | open for native           |
|            |                       | checks pass                                 | pixel-saving backend      |
|            |                       |                                             | integration and physical  |
|            |                       |                                             | reverse/multiview/native  |
|            |                       |                                             | qualification             |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-29 | Phase 10: vendor      | Read the supplied Yooka v5.0.0 manual,      | Installed two-Apollo      |
|            | interface research    | inspected vendor FocalPoint SDK 5.0.0       | logical-stream assembly   |
|            |                       | bindings/source, and verified Harvesters    | and version compatibility |
|            |                       | 1.4.3 and compatible GenICam public         | require acquisition-host  |
|            |                       | interfaces. SDK archives stayed outside the | validation                |
|            |                       | repository; no binaries or devices were     |                           |
|            |                       | operated                                    |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-29 | Phase 10: transport   | Added optional GenTL consumer, checked      | Initial scope is unpacked |
|            | and camera interfaces | full-image leases, loss/underrun reporting  | 8/10/12-bit, 1x1 binning, |
|            |                       | and confirmed DMA shutdown, plus counted    | normal area acquisition   |
|            |                       | shared camera startup and a                 | and one common legacy     |
|            |                       | CameraBase-compatible Yooka adapter. 53     | exposure                  |
|            |                       | transport and 49 camera/factory tests pass; |                           |
|            |                       | Virtual Devices does not load the SDK       |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-29 | Phase 10: readiness   | Added both-bank readback fingerprints,      | External trigger          |
|            | and throughput        | camera-neutral slab/UI reports,             | acceptance, actual        |
|            |                       | exact-format payload/host/storage/memory    | throughput and physical   |
|            |                       | budgeting and bounded sustained-run         | readiness remain          |
|            |                       | evidence checks. 67 readiness/UI and 121    | unqualified               |
|            |                       | throughput tests pass; selector cleanup     |                           |
|            |                       | faults retain application ownership         |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-29 | Phase 10: interface   | Added five idle-exposure lifecycle          | Broad regression running  |
|            | and saved-data        | regressions and seven tests using the real  | with source frozen;       |
|            | integration           | adapter/transport contracts through owned   | physical testing remains  |
|            |                       | copies and reopened indexed Zarr. Combined  | postponed                 |
|            |                       | focused/related run: 428 passed, 22         |                           |
|            |                       | warnings, 4.75 seconds. New-file Python 3.9 |                           |
|            |                       | types, formatting, lint, repository hooks   |                           |
|            |                       | and both new RST guides pass                |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-11-29 | Phase 10: final       | Source-frozen broad run with this checkout  | Physical                  |
|            | software regression   | on PYTHONPATH and hardware/integration      | Yooka/dual-Apollo,        |
|            |                       | markers excluded: 6,004 passed, 14 skipped, | electrical, sustained     |
|            |                       | 26 deselected, 1,080 warnings in 594.78     | storage and image-quality |
|            |                       | seconds. Includes all 302 new tests.        | qualification remains     |
|            |                       | Independent interface/readiness/transport   | postponed; physical slab  |
|            |                       | reviews completed; restored the             | execution was disabled at |
|            |                       | test-generated GUI configuration rewrite    | this checkpoint           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-12-02 | Installed encoder     | Support individual unlabeled Tiger SCAN     | Readback guards are       |
|            | hardware fixes,       | replies, restore selectors before slow-axis | required; do not force    |
|            | ``e8c8ad59e``         | positions, validate exact firmware pulse    | SCANR F or generalize     |
|            |                       | budgets before start, and accept integral   | endpoint geometry to      |
|            |                       | NI floating-point counter readbacks. Finite | untested firmware         |
|            |                       | forward/reverse encoder tests established   |                           |
|            |                       | installed endpoint behavior                 |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-12-02 | Bounded NI reads,     | A zero-timeout counter read failed during   | GUI abort handling still  |
|            | ``4530ae0bb``         | sustained acquisition. Added a bounded 10   | needs motor-stop          |
|            |                       | ms allowance per counter while retaining    | verification; SCAN idle   |
|            |                       | fatal error handling; 928 DAQ/ASI software  | alone did not stop motion |
|            |                       | tests passed                                | in the failed bench       |
|            |                       |                                             | attempt                   |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-12-02 | Saved zero            | Saved card-1 X backlash/overshoot zero;     | Cold-boot retention,      |
|            | corrections and       | public/internal readbacks stayed zero.      | model-owned physical      |
|            | sustained hardware    | Forward and reverse each matched 600        | backend, production       |
|            | repeats               | encoder/trigger/exposure/camera/saved       | writer/manifests, GUI     |
|            |                       | frames with every saved page checksum       | acceptance, independent   |
|            |                       | verified, no host stop and no sampled       | inhibition and optical    |
|            |                       | return excursion outside the commanded      | qualification remain      |
|            |                       | segment                                     | open; keep failed         |
|            |                       |                                             | attempts separate         |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-12-02 | PR hardware-results   | Documented installed wiring,                | Existing X11 input-grab   |
|            | update and regression | endpoint/counter fixes, saved corrections,  | and local ``Mesoscale``   |
|            |                       | passing/failed acquisitions and ordered GUI | configuration failures    |
|            |                       | integration work. Fresh focused run: 928    | remain; physical GUI      |
|            |                       | passed. Broad run: 6,035 passed / 7 failed  | execution remained        |
|            |                       | / 8 skipped / 26 deselected; all seven      | disabled at this earlier  |
|            |                       | failures reproduce on original PR head      | checkpoint                |
|            |                       | ``1a97760bb``                               |                           |
+------------+-----------------------+---------------------------------------------+---------------------------+
| 2026-12-02 | Physical GUI backend  | Connected installed Tiger/NI/Quest encoder  | Fix the post-recovery     |
|            | and verified recovery | profile to Window → Continuous Slab with    | Quest restart failure and |
|            |                       | explicit scope-only confirmation, nominal   | repeat reverse/longer GUI |
|            |                       | 100 ms cadence, verified motor              | acceptance and final      |
|            |                       | stop/restore, ownership guards, exposure    | regression; visual        |
|            |                       | reconciliation and production indexed       | acceptance awaits         |
|            |                       | writing. Forward 10-frame GUI run matched   | unlocked desktop;         |
|            |                       | all counts/checksums; an injected           | illumination/optics/other |
|            |                       | camera-restore fault exercised retained     | physical modes remain     |
|            |                       | ownership and explicit recovery             | open                      |
+------------+-----------------------+---------------------------------------------+---------------------------+
