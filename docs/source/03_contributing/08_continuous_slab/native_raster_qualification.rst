.. _native_raster_qualification:

Continuous Slab: native raster qualification
==================================================

**navigate** now includes an opt-in native raster acquisition backend for the
installed Tiger X/Y, Quest and NI scope-only setup. It shares one camera
acquisition and one Tiger start across multiple rows, while writing each row
to its existing indexed raw Zarr destination. The independent-row path remains
the default. Scope-only hardware qualification is described below; a
geometry-eligible preview alone does not establish electrical readiness.

Installed native mode and wiring
--------------------------------

In :menuselection:`Window --> Continuous Slab`, select :guilabel:`Native raster`
under :guilabel:`Row execution` on the Scheduling tab. Native execution accepts
one camera/channel and partitions uniformly spaced rows into batches of 2–8.
The instrument's ``motion.max_frames`` sets the total frame budget per batch.
Choose :guilabel:`One direction`; either initial fast direction is supported
by the software, but alternating native lines are not enabled. Overscan and
padded frames must be zero. The original qualification used the nominal
100 ms scope profile (1.400 µm at 13.75 µm/s, or 101.818182 ms), 10 ms exposure,
scope-only illumination, unwired AO0, and a Tiger Z travel window within 2 mm.

Larger batches and streaming buffers
------------------------------------

The original 600-frame ceiling was a commissioning limit, not a camera memory
limit. Native batches now use the configured frame budget. Compatible series
that exceed the row or frame budget are divided into consecutive batches without
splitting rows or leaving a single-row batch. For example, 13 rows become
batches of seven and six with an eight-row budget. The frame budget must fit
at least two complete rows; incompatible schedules are rejected before motion.

The physical GUI uses a 32-frame camera ring and a shared 16-frame staging pool,
with writer capacity 16 and a combined pixel-buffer ceiling of 1 GiB. Increasing
strip length does not allocate the complete stack in memory. The NI output
regenerates a single-frame waveform while counting a finite total. Frame records,
hash evidence and disk usage still grow with the acquisition length.

At 1.4 micrometers per frame, a 300 mm strip contains about 214,286 intervals.
Software planning tests cover this scale; they do not qualify a physical stage
for that travel. Each batch must stay below 2**32 encoder events. The current
100 kHz boundary timestamp counter also rejects rollover (about 11.9 hours), so
multi-hour batches need a shorter batch budget or further timestamp handling.
The stage's actual limits, measured timing and available storage remain binding.

The 75 Hz Quest 2 operating point uses 1 ms exposure, 1.4 micrometer spacing and
105 micrometers/s stage speed. Select it only in an instrument profile qualified
for that camera transport, storage and motion configuration; larger buffers do
not make 75 Hz valid for every instrument.

Larger-batch GUI qualification, 2026-12-11
------------------------------------------

A real GUI acquisition on the frame-grabber ORCA-Quest 2, ASI Tiger and NI
system completed two rows at three heights with 1,000 frames per row. The
75 Hz, 1 ms request produced 6,000 full-resolution 4096 by 2304 uint16 images
in three native batches of 2,000 frames. Camera exposure readback was 1.0008 ms.
Every row had exactly 1,000 encoder, trigger, exposure, camera and saved-frame
counts. All three batches ended naturally without a host-issued stop.

All 6,000 saved images were reopened and matched their capture hashes. Saved
row, height, frame ordinal, destination and planned-coordinate metadata passed
the independent audit. Raw pixels occupied 113,246,208,000 bytes. Wall time,
including positioning and returns, was 298.57 seconds.

Z targets were -34,808, -34,404 and -34,000 micrometers, with only downward Z
commands. Observed Z ranged from -34,808 to -33,999.9 micrometers. This tests
808 micrometers of travel, not the full planned 1.5 mm volume. The local profile
allows a 1,500 micrometer planned span plus the adapter's 1 micrometer readback
reserve. No laser emission-enable commands were issued; emission was already
disabled and remained disabled. This run does not qualify real illumination.

The local frame budget is 20,000, but the largest physically tested batch in
this run was 2,000. Thirteen-row partitioning and 300 mm geometry were checked
in software; full-volume, multi-hour and 300 mm physical scans remain untested.

Row-SYNC wiring
---------------

One additional row-boundary connection is needed:

1. With acquisition stopped, connect Tiger **SYNC** to **USER 1** on the
   BNC-2110 attached to **PXIe-6363 Connector 0** (``PXI1Slot2``).
2. Jumper that breakout's **USER 1** spring terminal to **P0.0 / DIO 0**.
   USER 1 is not internally connected to P0.0. Its BNC shield supplies digital
   ground. Connector 1 has different digital line assignments.
3. Keep ENC÷N, camera trigger and exposure feedback on their existing
   PXIe-6738/PXIe-6612 connections. Keep illumination TTL on the oscilloscope.
4. Check the SYNC waveform against encoder and trigger signals before accepting
   a hardware run. The receiver requires low idle, a rising row start and a
   falling marker near the final encoder pulse. Exact cumulative encoder,
   trigger and exposure counts are required at every subsequent rising marker
   and after the final stopped drain. A connector label alone does not establish
   its timing or polarity.
5. Confirm the row-SYNC wiring checkbox, preview, then acquire into a new folder.

See the `BNC-2110 installation guide`_ (USER connectors, pages 9–10) and
`PXIe-6363 specifications`_ (Connector 0 pinout). The controller inventory does
not include PLogic; this setup uses the operator-confirmed external SYNC
connector rather than programming a PLogic output.

The PXIe-6363 captures both SYNC edges and exports the event on ``PXI_Trig0``.
PXIe-6612 counters 3–5 latch the existing encoder, trigger and exposure inputs;
counter 6 latches its 100 kHz timebase. Boundary timestamps have 10 µs ticks,
their own arm origin, and no claimed synchronization to camera timestamps.
Counters 0–2 still provide independent total counts. Missing/duplicate edges,
counter rollover and wrong per-row counts fail the batch. The falling SYNC
edge can precede the last delayed trigger/exposure feedback. Its encoder
count must be within one edge of the planned row total, with each downstream
feedback count at most one edge behind its source. This tolerance never
replaces the exact counts required at the next rising edge and final stop.
This is input monitoring, not an independent hardware illumination inhibit;
real illumination remains outside this profile.

Camera receipts keep their original SDK slot/generation for copying. Global
camera sequence numbers map provisionally to row-local frame ordinals; the
entire batch must pass its independent boundary and total-count checks before
any member is accepted. Group metadata records global sequence offsets and
does not claim simultaneous triggers. Cancel or a missing boundary invalidates
every row in that batch. Previously completed batches remain available. Physical
resume is disabled; use a new run folder after verified cleanup.

Each native batch drains and closes every row writer before the guarded final
X return. The tested Tiger firmware returns Y to the first native row; Z
remains at the batch height. Hardware evidence records actual final positions.
Camera stop/recovery uses the same retained SDK operation as independent-row
acquisition. A cleanup failure
blocks further acquisition until Recover verifies release.

Software-controlled serpentine sweeps remain separate from this native
optimization: the former retain a complete arm, acquire, drain and validation
boundary around every sweep or camera group. Native motion would advance to
the next line without waiting for a Python receiver or writer.

2026-12-03 hardware qualification
---------------------------------

The real :menuselection:`Window --> Continuous Slab` controls were exercised
with the Quest camera, Tiger X/Y and all three NI cards. Runs used the
100 ms nominal profile, disk writing to indexed raw Zarr, and scope-only
illumination. Completed acquisitions included:

.. list-table:: Completed native GUI acquisitions
   :header-rows: 1

   * - Direction / case
     - Rows × heights
     - Frames per row
     - Matching total counts
   * - Forward, short
     - 2 × 1
     - 10
     - 20
   * - Reverse, longer
     - 2 × 1
     - 50
     - 100
   * - Forward, longer
     - 2 × 1
     - 50
     - 100
   * - Reverse after Cancel
     - 2 × 1
     - 10
     - 20
   * - Forward after Recover
     - 2 × 1
     - 10
     - 20
   * - Reverse after Recover (final source)
     - 2 × 1
     - 10
     - 20
   * - Forward, multiple heights
     - 3 × 2
     - 10
     - 60
   * - Reverse, multiple heights
     - 3 × 2
     - 10
     - 60

For each completed run, encoder, camera-trigger, exposure-active, camera and
saved-image counts matched. The native batch ended without a host-issued
stop. Reopened pixels matched the SHA-256 hashes made during SDK buffer
copying, and row/height identities, frame ordinals and planned coordinates
matched the frozen plan. Return-position checks used a 0.3 µm final-error
limit and a 0.5 µm limit for travel outside the commanded segment; measured
values are retained in each run's hardware evidence.

Cancellation during active forward and reverse capture stopped and drained the
partial batch without accepting incomplete rows. Cancel during the final X
return was exercised in both fast directions: the completed 40-frame batch
remained valid, the guarded return finished, and the second height did not
start. Subsequent acquisition did not require restarting **navigate**.

A controlled, one-shot camera-restoration exception exercised the GUI's
retained-cleanup state and :guilabel:`Recover` action. Recovery released the
retained ownership before permitting another acquisition. This tests recovery
classification and sequencing; it does not reproduce a USB SDK deadlock.
The final-source check cancelled forward capture after 13 saved frames,
verified that both partial rows remained invalid, recovered, and completed a
20-frame reverse run in the same GUI/model process. No USB image-delivery
failure occurred in these completed native acquisitions.

Scope connections were CH1 illumination TTL, CH2 camera Timing Output 1,
CH3 ENC÷N and CH4 SYNC, with direct BNC cables and 1 MΩ inputs. A capture with
10 µs sample spacing showed ten encoder and ten exposure-active pulses in the
first row. SYNC fell with the final encoder pulse, before delayed exposure
feedback. Falling-edge latches of ``(10, 9, 9)`` were followed by exact
``(10, 10, 10)`` counts at the next row start. This is why the receiver verifies
the drained counts separately instead of treating SYNC as an exposure gate.

The first commissioning attempt used that incorrect gate assumption and was
rejected as incomplete. It also exposed a restoration problem: this Tiger
rounds a literal ``SCANV T=0.03631`` write down to ``0.03630``. Native preparation
now snapshots zero inside the staged scan and lets the outer session restore
the saved value using the existing verified decimal-rounding workaround,
matching independent-row acquisition. A subsequent cleanup-failure test
exposed grouped device labels being classified as writer ownership; recovery
now recognizes the camera/shared suffix while still refusing to clear writer
failures. Failed attempts and the manual restoration record are retained;
they are not counted as successful hardware qualification.

At this checkpoint, slow-axis endpoint commands were rounded to the discovered encoder
grid before staging. The tested Tiger Y resolution is 100,000 counts/mm;
endpoint rounding therefore changes a requested coordinate by at most 0.005 µm.
Interior rows interpolate those commanded endpoints. Hardware evidence keeps
requested and commanded positions plus their maximum difference; pixel records
continue to label their coordinates as planned. This avoids rejecting valid
non-grid geometry because of firmware readback rounding without relaxing
verification of unrelated settings.

The December 4 :doc:`merge_qualification` supersedes that endpoint-only
calculation: eight-row hardware testing required rounding the uniform encoder
increment as well. It records the updated geometry provenance, restoration
checks and physical acceptance results.

The installed Tiger Z reported an upper-limit condition (``RS Z-`` returned
``U``; ``INFO Z`` included ``CMD_LIMIT``). A requested +20 µm height change
was acknowledged but did not move; the backend detected the missing position
confirmation and stopped before arming that height. Positive correction was
also blocked after moving downward. The limit was not overridden. Multi-height
qualification therefore used descending heights. Tested heights were
13,453.3, 13,433.3 and 13,413.3 µm, with a total 60 µm excursion from the
initial 13,473.3 µm position. Software travel-window checks cannot make a
controller-blocked move succeed.

After these tests, on December 3, 2026, the operator reported fixing the Tiger
limit. The upward-height retest below passed; the earlier limit readbacks
describe the original qualification session, not the current controller state.

Post-fix upward-height retest — December 3, 2026
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Acquisition source ``98ca7b43d`` passed forward and reverse native GUI scans
in one GUI/model session, each with three rows at two heights and ten frames
per row. Both runs wrote 60 full-frame images to indexed raw Zarr with
scope-only illumination, nominal 100 ms timing (actual 101.818182 ms) and
10 ms requested exposure. No acquisition code changed for this retest.

Fresh initial Tiger Z was 9,713.4 µm. Forward acquisition confirmed heights
9,713.4 and 9,733.5 µm; reverse confirmed 9,733.5 and 9,753.5 µm. The two
requested upward steps were 20 µm each, and the total measured excursion was
40.1 µm, within the 2 mm restriction. The copied test configuration and
calibration bounded Z to ±100 µm around the fresh initial position.

Encoder, trigger, exposure-active, camera and written counts were exactly ten
on every row. All 120 reopened images matched their capture hashes; saved
stream identity, row/height indices, frame ordinals and planned coordinates
matched the frozen plans. Every batch completed naturally, with no host SCAN
stop or HALT and no USB image-delivery failure. Sampled X return error and
outside-segment excursion were zero at the controller's readback resolution.
This does not qualify arbitrary heights or continuous position accuracy.

The GUI closed cleanly, all axes reported idle, and original joystick mappings
and motion settings were restored. Z remained at 9,753.5 µm; no additional
return move or controller flash write was requested. Evidence, raw images,
audits and final readbacks are retained under
``/home/mindspan/Downloads/usb4-diagnostics/native-raster-upward-20261203``.

Diagnostics, raw scope captures, source snapshots, GUI status and per-run
pixel/count audits are stored locally under
``/home/mindspan/Downloads/usb4-diagnostics/native-raster-20261203``.
This qualification does not establish optical alignment, mechanical accuracy
beyond controller readback, real illumination safety, or operation on other
controller/camera models. Coordinates remain the planned encoder lattice,
not an optically measured trajectory. Larger row counts and the 600-frame
batch ceiling remain limits enforced by software, not a claim that every
allowed geometry has been exercised on hardware.

Repeated longer upward-height stress test — December 3, 2026
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Acquisition source ``9af761be0`` completed four native slabs in one GUI/model
session: forward, reverse, forward, reverse. Each used three rows at each of
two heights, 100 frames per row, indexed raw Zarr disk writing and scope-only
illumination. The nominal interval remained 100 ms (actual 101.818182 ms),
with 10 ms requested exposure. No acquisition code changed for this test.

.. list-table:: Repeated native GUI matrix
   :header-rows: 1

   * - Run
     - Confirmed Tiger Z heights (µm)
     - Encoder / trigger / exposure / camera / saved
   * - Forward 1
     - 9,753.5 → 9,773.5
     - 600 / 600 / 600 / 600 / 600
   * - Reverse 1
     - 9,773.5 → 9,793.5
     - 600 / 600 / 600 / 600 / 600
   * - Forward 2
     - 9,793.5 → 9,813.5
     - 600 / 600 / 600 / 600 / 600
   * - Reverse 2
     - 9,813.5 → 9,833.5
     - 600 / 600 / 600 / 600 / 600

All five counts matched at 100 per row across 24 rows: 2,400 saved full-frame
4096 × 2304 uint16 images. Every image was reopened and matched its capture
SHA-256. Metadata checks covered stream identity, row/height/frame indices,
view/channel and destination, signed spacing and planned coordinates, actual
cadence, array axes/shape/dtype, and truthful host-receipt timestamp provenance.
The metadata retained ``camera_order_unverified``; this is not optical
frame-order or timing qualification.

Eight native batches completed naturally without a host SCAN stop or HALT.
Seven camera reinitializations succeeded after the initial capture; no USB
image-delivery failure or Recover operation occurred. Four upward transitions
of 20 µm gave a sampled Z span of 80.0 µm, including recorded transition
samples, within the 2 mm restriction. Maximum sampled X return error was
0.1 µm and outside-segment excursion was zero. These are controller readbacks,
not continuous independent position measurements.

The GUI closed cleanly and the original joystick mappings and motion settings
were restored. Z remained at 9,833.5 µm. Disk capacity was bounded by auditing
each of the first three slabs completely before deleting its redundant middle
pixel chunks: 33,294,385,152 bytes reclaimed. First/last images from each row,
all metadata, hashes and logs remain, with explicit ``PIXEL_RETENTION.json``
markers identifying those datasets as partial pixel archives. The final
600-frame reverse slab remains complete. Evidence and per-run audits are under
``/home/mindspan/Downloads/usb4-diagnostics/native-raster-stress-20261203``.

This matrix qualifies longer repeats of the installed three-row profile;
it does not exercise the eight-row/600-frame-per-batch ceilings, indefinite
USB reliability, other instruments or real illumination.

Software validation
~~~~~~~~~~~~~~~~~~~

The final targeted backend, NI boundary receiver, service and ASI regression
run passed 125 tests. The GUI controller/view run passed 50 tests, including
native selection, preview invalidation, persistence and control locking. The
broader non-hardware run passed 5,069 tests, skipped nine and deselected 22
hardware tests; it initially had two environment-dependent failures. The OME
XML validator passed when the existing Java runtime was added to PATH. The
legacy synthetic-galvo test still assumes a microscope named ``Mesoscale``,
which is absent from this workstation's configuration. That unrelated test
was not changed. Sphinx documentation is built with warnings treated as
errors. Mocked device tests establish software behavior only; the GUI results
above are the separate physical evidence.

Current software interfaces
---------------------------

``native_raster_candidates(plan)`` examines consecutive execution groups in
their immutable acquisition order. It does not reorder channels or views to
manufacture an eligible run. A candidate needs at least two uniformly spaced
slow positions, unchanged physical height/focus/channel, the same view members,
and common fast endpoints, speed, frame count and travel margins. Raster keeps
the first direction; serpentine reverses exact endpoints on odd lines. Original
sweep identities remain attached to every line and view.

The candidate's ``to_dict()`` reports geometry eligibility and its reason, the
line count, at most 32 line groups, and the number omitted. The program summary
always states ``execution: staged_only`` and the candidate states
``physical_execution_enabled: false``. Full program provenance is available
separately; no per-frame preview list is allocated.

``compile_native_raster(plan, line_groups)`` explicitly compiles a selected
consecutive series. It raises when the settings cannot be represented. It
preserves the planned accepted frames per line rather than inferring the ASI
controller's inclusion of endpoint pulses.

``stage_native_raster(controller, fast_caps, slow_caps, program)`` uses an
already connected shared controller. It requires two distinct, same-card
Tiger XY motor axes, discovered managed-scan support and explicit, consistent
ENC_INT_2 wiring for the fast axis. It checks fresh capabilities, stationary
axes, fast and slow travel envelopes, encoder limits, and command readback.
It does not change flash settings or close the shared connection. Both axes
remain reserved against competing motion/configuration writers until
``restore()`` succeeds. Failed restoration retains ownership; retry with the
same handle or ``controller.restore_scan(fast_axis)`` after resolving the fault.

Native configuration follows the `ASI SCAN command`_ with ``SCAN Y/Z``
selectors, ``SCAN F`` pattern,
``SCANR`` fast boundaries/divider, and ``SCANV`` slow boundaries/line count.
``SCANV T`` remains zero. The slow-axis speed/acceleration settings are read
for a conservative travel-envelope check and are preserved. No start command
is sent by staging. Calling ``start()`` without explicit receiver readiness
still raises. The physical adapter passes readiness only after the shared
camera, finite waveform and row-boundary receiver have been armed.

The `ASI scan-module documentation`_ requires ``SCANV X=0 Y=0 Z=1`` for
ENC_INT_2 Z-stage operation. The initial native implementation therefore
rejects Z-stage and cross-card combinations. Neither the logical name of
**navigate**'s Z axis nor a claimed firmware module bypasses this restriction.
The existing independent-sweep path remains the appropriate architecture for
those instruments pending a separately qualified design.

Exercise the control contract without devices
---------------------------------------------

``NativeRasterLineLedger`` accepts independently identified start/end edges,
encoder counts, accepted launches, per-camera receipts and writer
acknowledgements. A camera receipt supplies its original line and accepted
trigger ordinal. The ledger never determines a line from host elapsed time,
image arrival order alone, or serial ``SCAN X?`` state. Readout may finish
after its line gate closes; it retains the original sweep identity.

The ledger rejects missing, duplicated or reordered edges, triggers outside
their line gate, camera gaps, unknown lines/cameras, forged write
acknowledgements, and owned-buffer exhaustion. It allows accepted writes to
drain after a fault while further launches remain inhibited. Final success
requires independently confirmed line-edge counts, stopped motion, camera
drain and exact per-camera received/written counts.

``simulate_native_raster`` in ``navigate.model.synthetic_raster`` performs one
virtual motion start for a complete program. It models camera busy/readout
time, writer delay, camera-ring and owned-buffer limits, and a bounded dark
turnaround. Fault injection covers missing/wrong/duplicate line edges, missing
line ends, dropped/duplicate camera frames, wrongly identified camera lines
and cross-line launches. The simulator bounds total frames and retained
diagnostic addresses. It performs no device IO and writes no image pixels;
its result is control/identity evidence, not a measured camera or acquisition
throughput result.

For example, after constructing a geometry-eligible candidate:

.. code-block:: python

   from navigate.model.devices.APIs.asi.native_raster import native_raster_candidates
   from navigate.model.synthetic_raster import simulate_native_raster

   candidate = next(item for item in native_raster_candidates(plan) if item.eligible)
   program = candidate.program
   # Supply one camera identity per view, in the program's member order.
   result = simulate_native_raster(
       program,
       ("left-camera",),
       camera_busy_ns=1_000_000,
       readout_ns=1_000_000,
       writer_latency_ns=100_000,
       turnaround_ns=1_000_000,
       buffer_capacity=8,
       camera_ring_capacity=8,
   )
   print(result.to_dict())

Required physical integration and acceptance
--------------------------------------------

The integrated backend must be qualified against the following measurements.
Software tests and successful NI task configuration are not substitutes for
these electrical and moving-image checks:

1. **Installed identity and geometry.** Record controller/card/axis identifiers,
   firmware builds, encoder scale and wiring, shared ownership, travel limits,
   acceleration, settling and backlash. Confirm that the installed hardware
   supports the selected multiline pattern and both intended directions.
2. **Independent line identity.** Capture each line's start and end boundaries
   on hardware. Record the counter's arm baseline, width, rollover handling,
   timestamps and clock relationship. Detect a missing or duplicated edge
   without shifting subsequent frame destinations. A serial state query has
   no documented per-line identity counter and cannot supply this evidence.
3. **Endpoint pulses and dark gating.** Measure first/last accepted pixel pulses,
   the exact per-line count, and whether any encoder events appear during
   acceleration, retrace or slow-axis motion. Verify that camera/laser launches
   are inhibited outside valid line gates. ENC_INT_2 pixel-clock behavior does
   not establish the timing accuracy or physical routing of a separate SYNC
   signal; capture both at the intended speed.
4. **Every camera and the DAQ.** Arm all participating cameras and DAQ tasks
   before motion. Establish a physical relationship between each accepted
   trigger and camera frame identity. Confirm independent readiness, exposure,
   readout completion, no busy-trigger loss, and final draining for each camera.
   A shared launch does not make camera ring counters interchangeable.
5. **Continuous resource budget.** Preload the complete finite native trigger
   schedule or qualify a hardware line-retriggered design. Demonstrate the
   minimum dark turnaround and bounds on all unread camera images, owned
   frames, writer queues and pending line metadata. Software must stop and
   mark affected data incomplete when a bound is exceeded; the stage cannot
   wait safely for a full writer queue between native lines.
6. **Fault handling and persistence.** Inhibit new illumination/exposures before
   stopping motion, retain and drain owned frames, independently reconcile
   every camera/line, and publish completion only after durable writer
   checkpoints. Define native batch interruption/retry manifests before
   connecting this contract to the production indexed writer. Do not silently
   retry a partially acquired native line under the original identities.
7. **Image quality and sustained runs.** Compare forward/reverse moving beads
   with stationary references, including overlaps across slow rows, views and
   physical heights. Measure residual placement and point-spread-function
   broadening after composed reconstruction. Confirm long-run counts and disk
   throughput at the actual camera format and data volume.

The existing :doc:`encoder qualification procedure <ni_encoder_qualification>`,
:doc:`cyclic qualification procedure <ni_cyclic_qualification>` and
:doc:`Quest slab procedure <quest_slab_qualification>` remain applicable. Native
line qualification adds to those measurements; it does not replace them.

.. _ASI scan-module documentation: https://docs.asiimaging.com/scan_module
.. _ASI SCAN command: https://docs.asiimaging.com/commands/scan
.. _BNC-2110 installation guide: https://download.ni.com/support/manuals/372121f.pdf
.. _PXIe-6363 specifications: https://www.ni.com/docs/en-US/bundle/pxie-6363-specs/page/specs.html
