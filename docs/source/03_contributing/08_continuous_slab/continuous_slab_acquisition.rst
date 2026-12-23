Continuous Slab: software commissioning
=======================================

Physical acquisition now requires a microscope-specific instrument profile. See
:doc:`instrument_configuration` for setup, device interfaces and the explicit
commissioning example. Historical launch examples below must include that
profile; there is no implicit bench-wiring fallback.


The separate Continuous Slab mode in **navigate** previews calibrated fast
sweeps, slow-axis rows, and physical sample heights. It provides deterministic
simulation and a restricted physical encoder profile for the installed
Tiger/NI/Quest setup. The physical profile uses scope-only output across rows and heights;
other physical acquisition modes remain unavailable. Software tests do not
establish camera, stage, optical or storage performance. Hardware acceptance
results and remaining work are recorded in
:doc:`implementation_history`.

Try a small synthetic slab
--------------------------

1. Open Continuous Slab from the Window menu, or choose Continuous Slab in the
   acquisition selector and press Acquire.
2. Import a calibration JSON file. For a software demonstration, use
   ``docs/examples/synthetic_slab_calibration.json``. Its 64 by 64 pixel images,
   axis directions, travel limits, and encoder scale are invented demonstration
   values, not a microscope calibration.
3. Select the calibrated fast, slow, and height roles. Bounds are in the common
   specimen X/Y/Z coordinate system; they are not raw motor coordinates. The
   default 0 to 100 micrometer box works with the demonstration calibration.
4. Select automatic height coverage, explicit absolute height positions, or a
   start/end/step range. Range endpoints are included. Set overlap for both slow
   rows and heights. Optional focus values must match the planner's height
   schedule and require a calibrated focus role.
5. Choose spacing measured along mechanical travel or normal to a selected
   detection plane. Multiple views require an explicit spacing-reference view
   when using normal spacing. Specify channel labels, frame rate, and the common
   exposure used for every channel in this initial implementation. Channel
   labels in synthetic mode do not switch physical lasers or filters.
6. On Scheduling, choose one-direction or alternate-row travel, acquisition
   order, and any simultaneous view groups. Leave groups blank for separate
   camera passes. The scheduling options are described in the next section.
7. Keep the backend set to synthetic. Select encoder or cyclic timing, then
   enter a new output folder name. Preview checks coverage, travel limits, frame
   timing, and buffer budgets without creating that folder or moving hardware.
8. Review the number of motion passes, camera sweeps, raw frames and bytes,
   imaging-time estimate, and
   imaging versus approach/departure travel. The estimate excludes acceleration,
   return moves, height changes, readout draining, and disk overhead. At most
   200 sweep rows are shown; the complete plan is preserved in the manifest.
9. Acquire the frozen preview. Changing a setting requires another preview.
   Progress identifies the current height, row and sweep, with separate received
   and saved frame counts. Cancel requests cleanup and preserves partial data.

Setup is saved with the experiment under ``ContinuousSlab``. Reopening setup
does not reuse execution permission: preview again before acquiring. Acquisition
runs on a model worker, so setup/status handling and cancellation do not depend
on the legacy per-frame image loop. This path saves raw sweeps. Completed sources
can be processed separately using the offline
:doc:`reconstruction and calibrated export workflow <continuous_slab_reconstruction>`.
The Camera tab shows received raw thumbnails during acquisition. See
:doc:`gui_image_feedback` for display controls and their relationship to saved
data. Automatic reconstruction during acquisition remains separate work.

Run the installed scope-only encoder profile
--------------------------------------------

This profile is specific to Quest serial 000473, full-frame 4096 by 2304
MONO16 USB3 readout, physical Tiger X mapped to Navigate Z, PXIe-6738
``PXI1Slot4`` waveform outputs and PXIe-6612 ``PXI1Slot3`` feedback counters.
It does not control a laser, galvo or focus actuator. The independent inhibit
request is not a qualified physical illumination gate, so illumination TTL
must go only to the oscilloscope for this profile.

1. Start **navigate** with the real camera, ASI stage and **NI DAQ** configured.
   A configuration that uses real camera/stage devices but ``daq.hardware.type:
   Synthetic`` cannot run this profile. Do not start in Virtual Devices mode.
   Close separate bench scripts and other device-control applications first.
   Leave manual controls neutral. Preview reads the Tiger manual-input
   assignments without changing them; these assignments do not indicate whether
   a joystick is physically connected. Before each independent sweep or native
   raster pass, **navigate** records the assignments for the selected fast, slow
   and height motors, sets them to zero, and verifies the readbacks before moving
   or arming the camera. It restores the exact original assignments after device
   cleanup and any successful position return. Inputs already disabled remain
   disabled. These temporary changes are never saved to controller flash. See
   `ASI JOYSTICK documentation <https://docs.asiimaging.com/commands/joystick>`_.
   Failed restoration retains device ownership for :guilabel:`Recover` and
   attempts to disable all selected inputs again until restoration can be
   verified. Software ownership cannot exclude changes from another controller
   interface or external inputs.
2. Open Window -> Continuous Slab. Load the installed commissioning calibration,
   including the current slow/height coordinates. Do not use the synthetic
   demonstration calibration: its image dimensions and axis scale differ.
3. Choose one view and channel, encoder timing, mechanical pitch 1.400
   micrometers, 10 Hz and 10 ms exposure. Leave focus commands blank. Set
   specimen bounds and slow overlap to cover multiple rows. Choose automatic
   heights, an absolute height list, or a start/end/step range. Each fast sweep
   must contain at least two frames and stay within the instrument's configured
   frame budget. Forward, reverse and Alternate rows traversal
   use the same checked per-sweep acquisition path.
   The installed roles are Navigate ``z`` -> Tiger X (fast), ``y`` -> Tiger Y
   (rows), and ``z2`` -> Tiger Z (heights). Height entries are absolute
   coordinates in micrometers, not offsets from the current position.
4. Select ``physical`` and check the scope-only wiring confirmation. The
   nominal 100 ms setting is explicitly normalized in the frozen preview to
   the installed 13.75 micrometers/s speed: approximately 101.8 ms per encoder
   event. Other requested rates/exposures are rejected.
5. Choose a new output folder and Preview. Review the complete travel envelope,
   frame count, installed cadence and Readiness report. The backend verifies
   camera format, axis mapping, all-controller idle state, saved zero X
   corrections and encoder calibration before enabling acquisition. It does
   not change settings during preview or save temporary settings to flash.
6. Acquire the frozen preview. The camera uses external positive-edge triggers;
   exposure activity comes from Timing Output 1. The production writer saves
   indexed Zarr frames and manifests. The backend records measured encoder,
   trigger and exposure counts alongside camera and saved-frame counts.
   ``hardware-evidence.json`` adds hardware/session details without rewriting
   the immutable initial manifest.

The December 2 GUI tests completed forward and reverse 2 by 2 slabs, plus
alternating rows with 800 micrometer row spacing and 500 micrometer height
spacing. Encoder, trigger, exposure, camera and saved counts matched, and all
saved pixel checksums passed. An earlier run was interrupted by another person
using the stage, so reserve exclusive use before acquisition. These are
scope-only acquisition checks; optical overlap and focus remain unqualified.

Physical row and height transitions
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Preflight checks **every sweep** against the current Advanced Stage travel limits
before motion. Physical previews snapshot these bounds into the plan; historical
bounds in an imported calibration do not override them. Tiger X and Y can use their configured travel ranges. Only
physical Tiger Z has the additional 2 mm excursion cap: the current Z position
and every planned height must fit within a 1,999 micrometer span, leaving a
0.5 micrometer readback guard at each end. This is an excursion limit, not a
cumulative-distance allowance. The frozen window is checked again before each
height transition and during its measured motion. A new run uses its current
position and requested heights. Define absolute Z limits in Advanced Stage
parameters; there is no second absolute window to maintain in the calibration.
The separate excursion cap remains enforced even when manual stage limits are
disabled.

With :guilabel:`Independent rows`, each sweep finishes, drains, closes its
writer, validates counts, and completes cleanup before another row or height
can begin. Between sweeps the NI outputs
are closed and the camera is stopped. Row/height moves use at most 0.1 mm/s,
verify motor idle and settling within 0.3 micrometers, and reject measured travel
outside the commanded segment by more than 0.5 micrometers. Their speed,
backlash and overshoot settings are read first; corrections are temporarily
zeroed, including internal encoder readback, then restored after confirmed
stop. Tiger Z speed restoration allows one installed encoder speed quantum
(0.00015 mm/s). No settings are saved to controller flash.

For independent rows, Cancel also interrupts positioning between sweeps. A cancellation before NI
task creation completes an empty drain without waiting for nonexistent outputs;
unmeasured counters remain explicitly unknown. Cleanup stops any moving
owned axis, restores retained settings only after confirmed stop, and prevents
the next sweep if cleanup fails. Recover hardware retries that cleanup without
starting a move. After a successful sweep, X returns to its pre-sweep position;
Y and Z remain at the last acquired row and height. Cancel does not automatically
return any axis. Alternate rows changes fast acquisition direction but still
uses these conservative dark returns, rather than native continuous rastering.

Each session in ``hardware-evidence.json`` identifies its sweep, capture stream,
row, height, saved position index and per-sweep NI frame budget. It includes
measured Y/Z positions before arming and transition samples/settings. Each
sweep retains its own raw array, validity mask and frame records; the destination
position index distinguishes physical row/height pairs.

The installed scope profile enables a 5.12 microsecond hardware input filter
on the encoder trigger and all three feedback counters. The requested width is
saved as ``input_filter_ns`` in the NI program; acquisition refuses a mismatched
driver readback. These are **filtered event counts**, not raw electrical edge
counts. Other encoder programs keep filtering disabled by default. Before
changing the wiring, speed or pulse widths, verify both high and low durations
at the receivers: filtering can suppress valid pulses as well as glitches.
The filter adds trigger latency and does not repair missing source pulses or
camera USB delivery failures.

For simultaneous electrical diagnosis, tee illumination TTL to scope CH1,
encoder to CH2, camera external trigger to CH3 and camera exposure-active to
CH4, keeping the existing DAQ/camera connections intact. Change connections
only while acquisition is stopped. The commissioned direct BNC inputs use 1x
attenuation, DC coupling and 1 megohm termination. A short waveform capture
does not establish the integrity of an entire sweep.

Natural completion requires motor non-busy and stable position, the stationary
counter tail, camera draining and durable writer completion. A normal completed
sweep does not require a host-issued scan-stop command. Serial position samples
verify the return segment and settled endpoint; they are not independent
high-bandwidth position metrology. Approach and return moves temporarily cap
Tiger X speed at 0.1 mm/s (or retain a lower existing speed), with speed
readbacks checked before motion and after restoration. Their deadlines include
travel time. The existing excursion limits remain enforced; a failed move
retains ownership and its pending speed restoration for explicit recovery.
This does not change scan speed, backlash, overshoot or flash settings.

Configure a separate scope-only launch profile
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Copy the working microscope configuration and its companion experiment, GUI,
waveform, REST API and multi-position files into a separate profile directory.
Merge this fragment into that configuration, replacing ``YourMicroscope`` with
the existing microscope name and retaining its other camera and ASI stage
settings:

.. code-block:: yaml

   microscopes:
     YourMicroscope:
       camera:
         hardware:
           type: hamamatsu.HamamatsuOrcaQuest2
           serial_number: "000473"
         reinitialize_on_restart: true
       daq:
         hardware:
           type: NI
           name: daq
         trigger_source: /PXI1Slot4/PFI4
         master_trigger_out_line: PXI1Slot4/port1/line3
         camera_trigger_out_line: PXI1Slot4/port0/line0
         laser_port_switcher: ""
         laser_switch_state: false
         sample_rate: 100000

``reinitialize_on_restart`` belongs directly under ``camera``, alongside
``hardware``. It enables the installed single-camera Quest USB restart
workaround before arming another capture; putting it inside ``hardware`` does
not enable that behavior. The quoted camera serial preserves leading zeroes.

These DAQ fields allow the real NI device wrapper to initialize. The physical
slab backend uses its fixed, preflight-checked routes: camera TTL on
``PXI1Slot4/port0/line0``, scope TTL on ``port0/line1`` and the three
``PXI1Slot3`` counters described in the commissioning plan. The configuration's
``camera_trigger_out_line`` selects the normal acquisition output; slab still
uses its own preflight-checked program. The example selects the same camera
line for both modes. For normal acquisition, jumper SCB-68A Connector 0 terminal
6 (P1.3) to 40 (PFI4), leaving the encoder on PFI0 (terminal 4). The camera stays
on terminal 2 with digital ground on 36. Stop normal acquisition before opening
a physical slab session; both modes require exclusive ownership of the NI tasks.

In this separate profile, leave unused laser, shutter, galvo, remote-focus and
filter-wheel devices Synthetic. Laser power and on/off interfaces must also be
Synthetic; remove real laser ``software_control`` entries, including Vortran,
so application startup cannot open or configure those devices. Keep the ASI
stage real with its installed axis mapping. The scope-only confirmation in the
slab window records wiring intent; it does not convert real configured laser
hardware into synthetic devices.

Launch with the ordinary alternate-configuration options (all files below must
already exist):

.. code-block:: bash

   SLAB_PROFILE="$HOME/.navigate/scope-only-encoder"
   navigate \
     --config-file "$SLAB_PROFILE/configuration.yaml" \
     --experiment-file "$SLAB_PROFILE/experiment.yml" \
     --gui-config-file "$SLAB_PROFILE/gui_configuration.yml" \
     --waveform-constants-file "$SLAB_PROFILE/waveform_constants.yml" \
     --waveform-templates-file "$SLAB_PROFILE/waveform_templates.yml" \
     --rest-api-file "$SLAB_PROFILE/rest_api_config.yml" \
     --multi-positions-file "$SLAB_PROFILE/multi_positions.yml"

Run this from the environment containing the reviewed **navigate** checkout.
Do not add ``--synthetic-hardware``: that would replace the camera, stage and NI
DAQ as well. This launch keeps the regular microscope configuration available
for its existing workflow.

Stop and recover
----------------

If Cancel arrives during the monitored X return after a fully saved sweep,
that bounded return and speed restoration finish before cancellation is honored
between sweeps. This preserves the completed sweep and avoids abandoning a
moving stage. The usual position, timeout and excursion guards remain active.

Cancel, Stop acquisition and Stop stages all request the same coordinated slab
cleanup. Because the inhibit-request wire is unconnected in this profile,
setting that line alone cannot suppress pulses. The backend closes the NI output
tasks and confirms task closure and successful safe-value writes before
reporting outputs inhibited. It then requests motion stop, while accepted camera
readouts are drained when possible. A failure to confirm NI task cleanup
remains an error and does not skip the independent stage-stop attempt. SCAN idle alone is not
proof that the motor stopped. Cleanup checks actual motor state and position
stability, and may use HALT under exclusive controller ownership when stopping
requires escalation. HALT affects the controller's axes, not just the fast
scan axis.

The native camera-stop and final-receipt operation has a five-second wait
limit. If it is still running, the application retains that one operation,
its buffers and device ownership. Recovery waits for the same operation;
it does not launch a second stop or access the camera concurrently. A late
completion must be acknowledged through recovery before resources are released.
This contains a blocked call; it does not repair the underlying USB driver.
Other vendor operations are not covered by a universal shutdown time limit.

If cleanup cannot be verified, the window retains acquisition ownership and
shows **Recovery required**. Do not start a second controller application to
continue an acquisition whose stop is unconfirmed. Resolve the reported device
condition, then choose **Recover hardware**. Recovery retries and verifies
cleanup on the model worker; it does not clear a lock without checking the
devices, restart capture, or automatically return an uncertain stage position.
If recovery succeeds, Preview again and use a new output folder. Failed runs
retain their partial data and failure reason. ``hardware-recovery.json`` records
the latest recovery outcome and device evidence separately from the original
failed attempt. If that record cannot be saved, ownership remains held and
Recover hardware can be retried after resolving the storage problem.

Physical resume, multiple views/channels, focus motion, cyclic timing and
simultaneous cameras remain blocked for this installed profile.
They require additional backend work and physical acceptance beyond the
scope-only encoder rows/heights path.

Plan traversals and shared passes
---------------------------------

On Scheduling, :guilabel:`Additional velocity settling (ms)` controls extra
travel at scan speed before imaging for physical ASI scans, in both independent
row and native raster modes. The interface starts at 100 ms unless the experiment
has a saved value. At 105 micrometers/second, 100 ms adds 10.5 micrometers of
settling travel before imaging. Confirm the value on the instrument; the default
does not guarantee that camera triggers will be accepted.
Enter zero to use only the acceleration ramp. Synthetic scans do not apply it.

Changing this value invalidates the preview. Preview again to check the expanded
travel envelope before acquiring. The value is retained with the experiment and
recorded in physical acquisition metadata. It does not change the imaging bounds
or frame count. The instrument profile's extra travel margin reserves clearance;
it does not command this settling travel.

In a December 17, 2026 physical test with a heavier sample mount, 100 ms was
insufficient at 75 Hz. Of 845 encoder events and camera triggers, the camera
accepted 842 images and reported 838 exposure-feedback pulses. Hardware edge
timestamps and camera frame timestamps localized three rejected triggers and
four merged exposure pulses to the first second. The shortest trigger interval
was 7.777 ms; the measured any-row exposure-feedback high duration was 9.295 ms.
This identifies a startup timing transient, not its mechanical cause.

With 1,500 ms additional settling and corrected writer-acknowledgment handling,
the same independent-row setup completed both heights: each had 845 matching
encoder, trigger, exposure, camera and saved-image counts. Minimum trigger
intervals were 11.986 and 11.891 ms. All main-program travel limits remained
enforced; cleanup and Neuroglancer/BigStitcher exports completed. This was a
production Model/service test with scope-only illumination, not a GUI or
illuminated specimen-quality qualification. The tested experiment retained
1,500 ms; other instruments still require their own timing validation.

The Scheduling tab offers three independent choices:

* **Fast traversal:** One direction retains a dark return between rows.
  Alternate rows reverses every other spatial row while preserving the same
  rounded frame-position lattice, including crop and padding. The initial fast
  direction applies to row zero and resets at each height and channel/view
  series. Reverse travel does not reverse the camera's native row-readout order.
* **Acquisition order:** Channel, view, row; View, channel, row; or Row, channel,
  view. Heights remain the outer order. Selected channel and view ordering is
  preserved. Row-major scheduling revisits channels/views at each row; the
  other orders finish a row series before switching the outer selection.
* **Simultaneous view groups:** Enter comma-separated calibrated view names
  sharing one motion pass, for example ``left, right``. Separate additional
  groups with semicolons. Views outside groups remain individual passes.
  Groups must contain at least two distinct selected views and cannot overlap.

Each simultaneous group uses one channel, height, slow position and focus
target. The planner expands the participating views to one common fast
trajectory covering every view, then checks padding, overscan and travel limits
again. This can acquire extra planes. It retains each view's optical origin,
pixel geometry and independent saved frame identity. A group starts motion only
after every camera and receiver is armed; one stage/DAQ timeline launches all
cameras. Every camera drains and validates independently. A fault in any member
invalidates the whole group, including otherwise successful siblings.

Preview distinguishes **motion passes** from **camera sweeps**. Two cameras
sharing four passes produce eight camera sweeps. Frame and byte totals count
all camera images; the imaging-time estimate counts shared passes once. The
camera/staging memory limit applies to all simultaneously armed cameras together.

New scheduling modes retain the simulated stage position between passes.
``run_result.json`` records bounded ``stage_transitions`` totals, including dark
fast travel and slow/height/focus moves. These moves are instantaneous in the
simulator: distance savings do not establish a measured time or speed benefit.
A failed stop leaves the simulated position unconfirmed and blocks reuse.
The original default schedule keeps its earlier simulator behavior and existing
saved manifest identity.

The current desktop simulation uses one common exposure for every view/channel.
The developer multiview backend also supports independent camera readout and
row timing; saved ``synthetic_view_configs`` records those settings per view.
Offline reconstruction uses each view's timing and rejects incomplete timing
provenance. Physical simultaneous cameras and illumination require separate
instrument qualification. Hardware-interleaved channels, alternating view
triggers and nonzero inter-view trigger delays are not supported by this group
contract; their frames must retain their actual distinct specimen positions.

Native raster candidates
------------------------

Preview reports geometric native-raster candidates without enabling physical
execution. A candidate needs a consecutive series with uniform slow spacing,
common fast endpoints, speed, frame counts, height, focus, channel and camera
membership. Raster/serpentine direction must agree with the frozen plan. Changing
schedule order can make an otherwise compatible series nonconsecutive.

The Scheduling tab now offers an opt-in :guilabel:`Native raster` physical
backend for the installed scope profile. It acquires 2–8 rows in one camera
epoch, with independent hardware row boundaries and existing indexed disk
writers. It requires additional Tiger SYNC wiring and explicit confirmation;
the default :guilabel:`Independent rows` does not need that connection. Forward
and reverse scope-only GUI acquisitions with disk writing have passed on the
installed hardware. Serial polling and an expected frame count cannot
substitute for independent line identity. Follow
:doc:`Native raster qualification <native_raster_qualification>` for wiring,
limits and acceptance requirements.

Use measured calibration for the instrument
-------------------------------------------

Calibration schema version 1 stores named axis direction vectors, absolute
travel limits and references, axis roles, and per-view pixel vectors, image
shape, crop and center. Distances are micrometers in one specimen coordinate
system. The direction of increasing sampled coordinates can differ from the
direction of physical specimen motion. Preserve that sign and the diSPIM-like
view orientation in the calibration rather than assigning assumed X/Y/Z roles.

The encoder scale belongs to the calibrated fast axis. Changing that role in
encoder mode requires a corresponding new calibration. A cyclic role change
discards the former fast-axis encoder scale; it does not transfer that scale to
another motor. Geometry and focus changes are validated before execution.

The installed physical backend checks the connected devices without changing
settings during preview. Passing preflight permits only the restricted
scope-only profile described above. It does not establish optical calibration,
independent illumination inhibition or qualification of other instruments;
those acceptance requirements remain in ``QUEST_SLAB_QUALIFICATION.rst``.

Choose lossless compression
---------------------------

Open :menuselection:`Window --> Continuous Slab`, select the :guilabel:`Data`
tab and choose :guilabel:`Compress Zarr images during acquisition`. This
optional setting starts off. It stays with the experiment when you close
the popup. Save the experiment to reuse the setting in a later session.

1. Choose compression before :guilabel:`Preview`. Changing it requires a new
   preview. Leave enough space for the full uncompressed estimate plus
   metadata. Savings depend on the specimen, camera noise and exposure.
2. Run a short test with representative images. For a long strip, check that
   the pending writes stay below capacity and the disk keeps up beyond its
   initial cache. The paired dashboard reports raw and compressed pixel
   rates in MB/s. These count frames acknowledged by the writer. The operating
   system may still have pending disk writes.
3. Keep the same setting if you resume. Choosing a different setting requires
   a new run folder.

The writer uses lossless Blosc LZ4 at level 1 with bitshuffle and one Zarr v2
chunk per full frame. The camera format, frame order and calibration stay
unchanged. The writer stores the compressed byte count and a CRC-32 checksum
of the original pixel bytes in each frame record. It publishes the validity
flag last. Frame records and masks remain independently readable.
Compression supports frames up to 128 MiB each.

For physical interleaved scans with compression, each camera has 32 capture
slots and 64 staging slots. At 4096 × 2304 pixels and 16 bits per pixel the
two cameras use 3.375 GiB of pixel buffers, within a combined 4 GiB budget.
Allow additional memory for the application, codecs and operating system.
These fixed buffers absorb brief stalls. Sustained slow writes can still
stop the scan. If a camera risks overwriting an unread frame, Navigate
stops the run and records the incomplete attempt.

Saved data and resume
---------------------

Each run directory contains an immutable ``slab_manifest.json`` with the full
plan, calibration, options, acquisition identity and settings context. A separate
``slab_journal.json`` records attempt reservation and outcomes atomically. Each
sweep/attempt has its own raw Zarr data, validity mask, frame records, and
checkpoint; a failed attempt is never overwritten by a retry.

To resume a synthetic run, choose its existing folder, select resume, and
preview the same calibration, geometry, timing, channels and exposure. Resume
retains the acquisition identity and validates the stored plan/settings,
metadata hashes, masks, frame records, and pixel-chunk structure. It skips only
fully checkpointed, execution-complete sweeps and uses a new attempt identifier
for a cleanly stopped incomplete sweep. For compressed data, resume also
decodes and checks every completed frame against its checksum before new
motion. This can take time on large acquisitions. Uncompressed data retain
the original file-size checks without per-frame checksums.

For simultaneous views, the journal reserves and completes all members in one
atomic update. A retry repeats the entire group with a new shared attempt ID.
Resume skips a completed group only when every member is verified; partial or
inconsistent group history blocks resume. Earlier default-schedule manifests
retain their original immutable identity and can still be reopened and resumed.

Only one worker may own a run directory. An active or stale ``.slab-owner`` file,
an interrupted attempt, or unresolved device/writer cleanup blocks automatic
resume. Do not remove an owner file while another process might still be
writing. An interrupted run needs separate inspection and recovery; the UI
does not offer a forced takeover. Cleanup failures keep acquisition controls
locked and prevent shutdown from closing still-owned devices.

Manifest and journal files are flushed before atomic replacement. On platforms
supporting directory synchronization, the containing directory is flushed too.
Windows retains file synchronization and atomic replacement but has no matching
directory-fsync guarantee through this implementation's Python interface.

Validation still required on the microscope computer
----------------------------------------------------

The December 2 installed USB3 GUI tests verified counted forward/reverse
acquisition, saved-frame checksums and coordinated cancel/recovery. Repeat these
checks after changing hardware, drivers or timing. This does not establish
optical first/last-frame correspondence or independent illumination inhibition.
CoaXPress/frame-grabber operation remains a separate target. Begin additional
qualification with electrical captures and one short sweep, then compare a bead volume against
a stationary reference, verify overlapping rows/heights, and finally run a
representative sustained slab. Keep those results separate from synthetic and
mocked software test results.

Review follow-up behavior
-------------------------

A blank acquisition ID remains automatic in the editable and persisted GUI
settings; only the frozen preview receives the generated identity. An explicit
user ID remains unchanged. The main acquisition mode is restored after the
slab releases ownership. Exit while recovery is already required reports the
refusal immediately and does not queue a hidden exit after recovery.

A Yooka preview with a failed selector rollback retains that camera's exact
restoration snapshot. Recover retries it on the model worker and releases the
owner only after verified restoration. It cannot use a previous acquisition's
backend to declare an unrelated camera safe. Unknown cleanup remains blocked.
Ordinary ASI ``scanr``/``scanv`` callers retain their programmed pattern and line
count when starting through the stage wrapper; speed dictionaries accept both
logical axes and their mapped physical controller names, rejecting collisions.

Legacy Hamamatsu captures may retry after a failed stop/release, while strict
receipt arming remains blocked until both operations succeed. Yooka receipt
batches are bounded by available producer buffers; failed copies release their
leases, and failed releases remain available for cleanup retry. NI ownership
bookkeeping uses one short shared lock and never takes locks from task weakref
callbacks.

The December 3 :doc:`return-cancel hardware requalification
<continuous_slab_return_cancel_qualification>` exercised the installed
Tiger/NI/Quest path at source ``3a23bf405``. Forward/reverse moving-return
cancellation and controlled capture Cancel/Recover were followed by complete
new scans in the same application session. All 956 saved frames matched their
independent counts and recorded checksums. One isolated Y-busy preflight refusal
remains unexplained and is retained in that report. Yooka-specific behavior,
actual failed SDK stops and other unexercised review branches still rely on
their software regression coverage; this installed-hardware test does not
qualify those branches.
