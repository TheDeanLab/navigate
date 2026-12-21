.. _slab_instrument_configuration:

Continuous Slab instrument configuration
========================================

Continuous Slab reads a versioned instrument profile from
``microscopes.<name>.continuous_slab`` in :file:`configuration.yaml`. The profile
connects existing Navigate camera and stage instances to declared NI signals.
It does not open a second camera or stage connection. Physical acquisition has
no implicit bench-profile fallback.

The implementation supports the ASI motion adapter, Hamamatsu DCAM
capture adapter and the existing NI encoder executors. The
:ref:`Zaber motion adapter <zaber_slab_motion>` supports motion-only commissioning;
its encoder-to-frame event path remains blocked pending implementation and PXI
qualification. Additional stage and
camera adapters can be registered through the interfaces described below.
A configuration entry does not implement or qualify a missing device driver.
USB image-delivery troubleshooting is outside this change.

Configure an instrument
-----------------------

1. Open the Navigate configuration assistant and select the microscope. Configure
   its physical camera, stage and NI DAQ first; slab roles reference these existing
   devices. Keep unrelated illumination and actuator outputs disabled for
   scope-only commissioning.
2. Select :guilabel:`Slab setup…`. Load a previously saved profile, or explicitly
   load the commissioning example. The example contains the tested installation's
   serial numbers and wiring; these are not defaults for another instrument.
3. Select a field, edit its value below the table, and select
   :guilabel:`Apply field`. Set the camera identity, logical stage axes, NI device
   identities, signal routes and operating limits. The existing stage device's
   ``axes_mapping`` supplies the physical motor-axis names.
   Mapping and list entries are also editable as YAML: select
   ``timing / operating points`` to add a qualified timing point, or
   ``motion / axis max span um`` to add an axis limit. Set ``native`` to ``null``
   to disable native row timing, or replace it with a complete routing mapping
   to enable it. Validate the complete draft after structural edits.
4. Select :guilabel:`Validate and show wiring`. This validates configuration
   without touching hardware. Device detection cannot verify cable connections.
5. Select :guilabel:`Use profile`, then save the microscope configuration and
   reopen Navigate with that configuration. Saving validates before writing and
   replaces the file atomically, preserving an existing file's permissions.
6. Import the matching slab calibration in
   :menuselection:`Window --> Continuous Slab`. Choose scope-only output and a
   configured spacing/interval/exposure combination, then preview. Selection uses
   the mechanical spacing after calibration and encoder-grid rounding; two
   timing points can share a cadence when their spacings differ. Indistinguishable
   timing points are rejected when the profile is loaded.
7. Check :guilabel:`Readiness` for the resolved camera, axes, NI terminals,
   requested interval, achievable interval and any blockers. Changes to the
   instrument, microscope bindings or connected NI names require a new preview.

The complete commissioning example is
:file:`src/navigate/config/slab_instrument_example.yml`. It is a standalone
profile: place its contents under the microscope's ``continuous_slab`` key,
or import it through the configuration assistant. Back up an existing
configuration before a manual edit. Do not replace the entire microscope
configuration with this profile.

Simulate two interleaved cameras
--------------------------------

Use this example to test the two optical paths, saved pixels and tile positions
without connecting devices. It runs the **navigate** acquisition service from
the command line. The desktop controls and physical camera driver still use
the single-camera workflow.

1. Activate the development environment. From a writable folder, run one or
   more of these commands. Each run needs a new output directory.

   .. code-block:: console

      python -m navigate.tools.simulate_dual_slab pair
      python -m navigate.tools.simulate_dual_slab reverse --reverse
      python -m navigate.tools.simulate_dual_slab left-illumination --mode path_a
      python -m navigate.tools.simulate_dual_slab right-illumination --mode path_b

2. Check the printed camera schedule. The example uses 1 ms exposure,
   1.4 µm per encoder pulse and 37.5 frames per second per camera.
   Use :code:`--rate 10` or :code:`--rate 25` for slower virtual motion.
   These are simulated operating points. They do not establish camera or
   disk throughput.
3. Check the final status and :file:`slab_manifest.json`. Two rows at two
   heights give four stage passes. Interleaving saves eight camera sweeps,
   with one indexed Zarr image stream per camera per pass. Each camera has
   its own trigger, exposure, transfer and saved-frame counts. A failed member
   invalidates the pair for that pass. A resume retries both together.
4. Inspect :file:`visualization/neuroglancer` or open
   :file:`visualization/bigstitcher/dataset.xml` in BigStitcher. Both projects
   read the same saved pixels. Each records the error bound from approximating
   grouped sensor rows with a straight line. Exact row-group timing remains in
   the source for reconstruction.

The example reads :file:`src/navigate/config/slab_instrument_dual_example.yml`.
Keep this version-2 example separate from the installed microscope profile.
Its camera identifiers, timing, signal routes and reduced image dimensions
are for simulation. No NI tasks, laser commands or stage motion are issued.
Path A illuminates from the left and detects from the right. Path B uses the
opposite arms. Their nominal row angles are +135° and +45° respectively.
Measure each arm's pixel vectors, center, orientation and sensor timing before
using these assumptions for physical reconstruction.

For a custom simulation, start with :func:`navigate.tools.simulate_dual_slab.example_settings`.
Set :code:`path_mode` to :code:`path_a`, :code:`path_b` or :code:`interleaved`,
then pass the settings to :code:`SlabAcquisitionService.preview`. Start the
service with the returned :code:`preview["normalized_settings"]`. The mode
selects the views and shared motion automatically. For normal pitch, specify
the reference view in :code:`request.spacing_view`. If the arms have different
inclinations, the same mechanical step can give different plane spacings.

One encoder event starts a pair. The second trigger follows by the configured
fraction of the realized encoder period. Each camera also has its own trigger
delay and latency. A single active camera retains its intrinsic delay and
receives no second-camera phase. The planner checks the last rolling row of
each exposure against the next window, including the next encoder period,
and reserves travel until the final integration ends.

Each sensor row's position uses the signed scan velocity multiplied by the
time from the encoder edge to the row exposure midpoint. With equal camera
timings and half-period separation, the second path moves +0.7 µm along X
in a forward pass and −0.7 µm in reverse. The original encoder positions
remain unchanged. Each optical transform uses its own calibrated row and
column vectors, independent of the scan direction.

Configuration ownership
-----------------------

* Instrument configuration stores device references, wiring, transport adapter,
  permitted motion and commissioned timing points.
* Slab calibration stores encoder resolution, geometry, pixel size, axis
  directions and the fast/row/height roles. Its roles and encoder scale must
  agree with the instrument. Coordinate transforms are not inferred from motor
  letters.
* Experiment settings store bounds, direction, interval, exposure, row/height
  placement and the output directory.
* Acquisition metadata stores independent requested and resolved instrument
  snapshots, fingerprints, microscope bindings, the selected timing point and
  runtime device evidence. Existing receipt timestamp provenance is retained.

Device bindings and signals
---------------------------

``stage.axes`` names Navigate's logical ``fast``, ``slow`` and ``height`` axes.
By default all three must resolve to one shared stage adapter. An adapter that
declares ``supports_fixed_height`` may accept an explicit ``stage.fixed_height_um``
and resolve only fast/slow motors. The height role remains a calibrated geometric
coordinate; it is not a synthetic motor readback. Plans that request height motion
must be rejected. A future composite adapter can override ``resolve_stage`` to
bind a separate height stage from another vendor. The ASI implementation
checks the actual motor mapping, encoder capability and encoder scale. Native
raster additionally requires compatible same-card fast/row axes.

``camera`` declares an adapter, transport identifier, serial number, image
shape, data type, external-trigger polarity, exposure-active output settings,
and adapter-specific format checks. The current Hamamatsu implementation uses
DCAM and verifies the actual camera serial and image format. Capture must
confirm owned image copies before arming receipts.

``daq.devices`` maps logical device aliases to expected model and serial number.
The configured NI name is a display/reference value. Connection resolution uses
model and serial, rejects simulation and ambiguity, and updates every route if
NI names change. Device identities are checked again before the executor's first
output write. No NI reset is used for discovery.

``daq.program`` uses aliases in encoder terminals, output lines, independent
monitor counters, the inhibit-request line and optional timing-engine AO.
``native`` declares the separate row-SYNC input, event-export terminal, shared
backplane clock, four latch counters and timestamp source. Counter roles are
resolved by name, independently of their order in the configuration.

The current NI implementation produces positive digital pulses and observes
rising encoder/feedback edges. Native row identity uses high/low SYNC transitions
and a 100 kHz timebase. Arbitrary signal polarities, alternate electrical
standards and different native latch-clock implementations require adapter
support and qualification; changing a terminal name does not provide them.

The scope profile requires flat zero-volt AO with no connected actuator. Its
inhibit-request line is not a qualified independent illumination gate. Real
illumination remains blocked. Ordinary laser, shutter, focus, galvo and stage
DAQ resources are checked for conflicts before physical setup and again when
reserving the executor.

Timing and motion policies
--------------------------

The initial timing compiler selects explicit ``timing.operating_points``.
Each point records requested interval, exposure, mechanical encoder spacing and
verified stage speed. It checks the planned encoder divider, camera timing and
DAQ minimum interval. It does not guess a stage's speed quantization or enable
unqualified faster rates.

The commissioning point is nominally 100 ms with 10 ms exposure. Its 1.400 µm
spacing and 13.75 µm/s speed yield approximately 101.818 ms between encoder
positions. Both requested and achievable values are displayed and saved.
Another instrument needs its own validated operating points.

``motion`` supplies approach margins, acceleration, bounded positioning speeds,
height span, physical-axis excursion limits, and frame/row budgets. The current
physical qualification retains a maximum height span of 2 mm, including
positioning and returns. The example
also binds a 2 mm maximum span to physical Tiger Z through
``motion.axis_max_span_um``. That limit follows the motor if its scan role changes.
Absolute axis minimum and maximum positions are defined once in Advanced Stage
parameters. Each physical preview copies the current stage bounds into its
planning calibration, replacing historical bounds from the imported file.
Changing stage bounds invalidates an existing preview; preview again before
starting. Saved plans retain the bounds used for that acquisition so exports
and reconstruction remain reproducible. Synthetic planning continues to use
its calibration file's bounds. A calibration reference is a geometric origin,
not a target, and may remain outside a newly positioned travel window.

The manual Stage Limits Enabled checkbox does not bypass physical slab
preflight or the separate per-run excursion policy. Saving Advanced Stage
parameters preserves the selected enabled/disabled state for ordinary moves.
The ASI adapter retains changed settings through failures and preserves the
bounded return behavior: Cancel
during a successful return finishes that guarded return before another sweep.
No controller flash write is performed by profile loading or acquisition.

Stage and camera extension interfaces
-------------------------------------

:file:`src/navigate/model/slab_device_interfaces.py` defines required abstract
interfaces. An installed implementation registers a stable name using
``register_slab_adapter``; YAML cannot import arbitrary Python code.

A stage implementation supplies:

* ``resolve_stage`` when the default shared-controller binding is insufficient;
* explicit ``supports_encoder_frame_events``, ``supports_native_raster`` and
  ``supports_fixed_height`` capabilities;
* ``SlabStageAdapter.preflight``: identity, encoder scale, axis and travel checks;
* ``create_session`` and ``confirmed_context``;
* a retained ``SlabMotionSession`` with preparation, readiness checks, finite
  start, envelope-checked idle polling, confirmed natural completion, stop,
  settings restoration, guarded success return and ownership release.

Distances passed through the acquisition contract are micrometres; speeds are
micrometres per second. Vendor commands and unit conversions stay inside the
adapter. The ASI implementation is in
:file:`src/navigate/model/devices/stage/slab_asi.py`.

Physik Instrumente and Zaber implementations can implement the same interfaces
without exposing Tiger commands. Encoder output alone is insufficient: finite
motion, position readback, verified stop and restoration are also required.
``supports_native_raster`` defaults to false. A stage that lacks independently
verified row-boundary timing can support independent rows while native raster
remains blocked. No physical PI or Zaber adapter is delivered or qualified by
this configuration change.

A camera implementation supplies ``SlabCameraAdapter`` and a retained
``SlabCameraCapture`` for trigger setup, capture start, confirmed stop and
restoration. Pixels continue through Navigate's existing frame-receipt and
stable-copy interfaces. The capture-stop worker retains device and buffer
ownership while a native SDK call is pending. Camera manufacturers and
frame-grabber transports can implement this interface without changing the
planner, indexed writer or GUI thumbnail path. Actual frame-grabber hardware
still needs its own implementation and qualification.

Validation scope
----------------

Software coverage includes profile validation, device rename/identity changes,
NI resource conflicts, frozen previews, configuration editor round trips and
an alternative stage/camera implementation with no ASI or DCAM attributes.
Existing motion, stop, recovery, native row accounting and writer tests remain
separate from physical acceptance. Native execution partitions compatible rows
into batches of 2–8 within ``motion.max_frames``. The historical 600-frame
commissioning ceiling is no longer hard-coded. Larger budgets still require
physical acceptance at the selected rate and storage destination. See
:doc:`native_raster_qualification` for buffering and long-strip limits.


Physical qualification, 2026-12-03
----------------------------------

The configuration implementation completed real GUI acquisitions using the
existing ASI Tiger, ORCA-Quest 2 and three NI boards. The four directional runs
used two rows at two heights, nominal 100 ms intervals, 10 ms exposure, disk
writing and scope-only illumination. Each forward/reverse pair ran in one
Navigate process. A two-row, one-height run then verified recovery.

.. list-table:: Physical configuration results
   :header-rows: 1
   :widths: 24 16 16 24 20

   * - Execution
     - Direction
     - Saved frames
     - Counts per row
     - Pixel/metadata audit
   * - Independent rows
     - Forward
     - 32
     - 8/8/8/8/8
     - Passed
   * - Independent rows
     - Reverse
     - 32
     - 8/8/8/8/8
     - Passed
   * - Native raster
     - Forward
     - 80
     - 20/20/20/20/20
     - Passed
   * - Native raster
     - Reverse
     - 80
     - 20/20/20/20/20
     - Passed

   * - Native after recovery
     - Reverse
     - 16
     - 8/8/8/8/8
     - Passed

Counts are encoder / camera trigger / exposure / camera receipt / disk frame.
All 240 saved full-resolution frames were reopened and compared with their
captured SHA-256 checksums. Profile fingerprints, resolved device identities,
logical and physical axes, interval, direction, row/height identity and planned
positions were checked independently. Native row-SYNC transitions and latched
boundary counts were also checked. All five successful acquisitions completed
naturally without a host-issued scan stop. Maximum return-position error was
0.1 µm, with no sampled excursion outside the commanded return segment. Live
image feedback remained visible and responsive.

A separate native forward acquisition was cancelled while receiving frames.
An intentional one-shot camera-setting restoration failure, injected only after
confirmed camera stop, exercised retained ownership and the GUI Recover control.
Recovery completed, and the following 16-frame reverse run passed without
restarting Navigate. The automation initially waited for a shorter status
sentence; an independent GUI-state check confirmed recovery and the subsequent
successful acquisition verified that device ownership had been released.

Testing paused when acquisition preflight reported Y busy and a subsequent fresh
position read placed Z approximately 10 mm away from its last verified position.
The harness rejected further motion. The user confirmed another person had moved
the stage and authorized resuming. Native tests used a separate, freshly measured
reference with downward 20 µm height steps because Z was at its upper limit.
Observed Z span was 80.5 µm through the first phase, including preliminary runs,
and 40 µm through the two native runs. The operator's intervening reposition is
recorded separately from software-commanded motion. At completion the original
joystick mappings, speeds, backlash, overshoot and SCANV T setting were restored
and the application was closed. Z still reported its upper-limit indication;
this qualification used downward height changes, not an upward limit-clearance
test.

Evidence is retained under
:file:`/home/mindspan/Downloads/usb4-diagnostics/instrument-configuration-20261203-163852`,
with resumed tests in :file:`phase2-after-user-stage-move`. Records include full
configuration snapshots, GUI events, command history, per-frame hashes, count
reconciliation and independent audit reports. Bulk pixel chunks were removed
only after complete successful audits; each pruned run retains sample frames and
an explicit :file:`PIXEL_RETENTION.json` notice. Refused attempts are retained
separately.

Software validation
-------------------

The focused configuration, DAQ, physical-adapter, coordinator and GUI suite passed
826 tests. A further combined GUI run passed 61 tests after correcting a test
fixture that opened a second Tk application while another test held a modal
grab. The documentation build passed with warnings treated as errors.

The broad non-hardware run reported 6,338 passed, 11 skipped, 22 hardware tests
deselected and three failures. The editor fixture failure was corrected and
rechecked as described above. The existing synthetic-galvo test depends on a
``Mesoscale`` configuration absent from this workstation's custom setup; it
passed when rerun against the bundled configuration. The OME metadata integration
test could not launch its external Java validator because ``java`` is not
installed. That external validation remains unperformed in this environment.
