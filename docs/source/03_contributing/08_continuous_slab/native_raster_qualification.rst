.. _native_raster_qualification:

Continuous Slab: native raster qualification
==================================================

**navigate** can identify geometry suitable for ASI multiline raster or
serpentine motion, stage the corresponding controller settings, and test the
line/camera input contract with a deterministic emulator. Physical native
multiline acquisition is not enabled. ``StagedNativeRaster.start()`` always
raises before sending a motion command. A geometry-eligible preview is not
permission to move hardware and does not establish electrical readiness.

Software-controlled serpentine sweeps remain separate from this native
optimization: the former retain a complete arm, acquire, drain and validation
boundary around every sweep or camera group. Native motion would advance to
the next line without waiting for a Python receiver or writer.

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
is sent, including when ``start()`` is called on the staged handle.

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

Physical testing was postponed until the acquisition computer is available.
Before enabling native start, implement and qualify the following together:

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
