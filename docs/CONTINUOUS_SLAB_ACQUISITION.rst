Continuous Slab: software commissioning
=======================================

The separate Continuous Slab mode in **navigate** previews calibrated fast
sweeps, slow-axis rows, and physical sample heights. The current desktop path
acquires and saves deterministic synthetic data. Physical ASI/NI/Quest execution
remains disabled while instrument qualification is postponed to the microscope
computer. A synthetic run does not establish camera, stage, or storage speed.
Composing the physical sweep backend with the installed ASI ownership, NI
resource/waveform profiles, and Quest capture adapter remains part of the open
instrument gate. A passing camera settings report alone cannot enable it.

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
6. Keep the backend set to synthetic. Select encoder or cyclic timing, then
   enter a new output folder name. Preview checks coverage, travel limits, frame
   timing, and buffer budgets without creating that folder or moving hardware.
7. Review the number of sweeps, raw frames and bytes, imaging-time estimate, and
   imaging versus approach/departure travel. The estimate excludes acceleration,
   return moves, height changes, readout draining, and disk overhead. At most
   200 sweep rows are shown; the complete plan is preserved in the manifest.
8. Acquire the frozen preview. Changing a setting requires another preview.
   Progress identifies the current height, row and sweep, with separate received
   and saved frame counts. Cancel requests cleanup and preserves partial data.

Setup is saved with the experiment under ``ContinuousSlab``. Reopening setup
does not reuse execution permission: preview again before acquiring. Acquisition
runs on a model worker, so setup/status handling and cancellation do not depend
on the legacy per-frame image loop. This path saves raw sweeps. Completed sources
can be processed separately using the offline
`reconstruction and calibrated export workflow <CONTINUOUS_SLAB_RECONSTRUCTION.rst>`_.
Live image display and automatic reconstruction during acquisition remain
separate work.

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

Choosing the physical backend can inspect the connected Quest camera's actual
readbacks, including timing and exposure, without changing settings. Readiness
reports retain missing readings and qualification blockers. They do not unlock
physical acquisition or replace the electrical and sustained-run evidence
described in ``QUEST_SLAB_QUALIFICATION.rst``.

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
for a cleanly stopped incomplete sweep. It does not hash all pixel contents or
provide detection of arbitrary pixel corruption.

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

The installed Quest/CoaXPress frame grabber, ASI scan firmware, NI routes and
waveforms, camera busy intervals, first/last-frame correspondence, SDK buffer
copy rate, and sustained disk throughput all require physical testing. Begin
with electrical captures and one short sweep, then compare a bead volume against
a stationary reference, verify overlapping rows/heights, and finally run a
representative sustained slab. Keep those results separate from synthetic and
mocked software test results.
