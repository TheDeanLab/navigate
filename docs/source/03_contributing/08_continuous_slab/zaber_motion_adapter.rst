.. _zaber_slab_motion:

Zaber continuous-slab adapter
===============================

The Zaber adapter implements ``SlabStageAdapter`` and ``SlabMotionSession`` using
the already connected :ref:`Zaber stage <zaber_stages>` device. It targets the X-MCC controller with
referenced linear motors and firmware 7.25 or later. It does not open COM4 a
second time, home the motors, or change acceleration, live servo tuning, saved
speed, encoder output, or manual-input settings.

Supported scope
-----------------

The adapter prepares and executes one finite row at a time, in either direction.
It uses a finite ``move abs <position> <velocity>`` command with no acceleration
operand. Position and speed are converted through the Motion Library into native
integer units. Requested speeds must fit the configured quantization tolerance
and must not exceed the saved maximum speed.

Preparation validates the controller and peripheral serial numbers, homing state,
warnings, travel limits, calibrated role mapping and unchanged configuration.
When an :ref:`approved servo profile <zaber_servo_profiles>` is configured,
preflight also compares the initial LIVE tuning, startup preset contents and
selection, identities, firmware and acceleration against that profile. Merely
remaining unchanged during a session does not establish correct initial tuning.
The confirmed context includes the profile checksum, load description, verification
time and observed values. These checks never apply tuning. Existing configurations
without a profile retain their previous motion-only commissioning behavior.
Profile verification also precedes preparation, arming and each new motion,
including a successful return. If the profile file becomes unavailable, confirmed
stop and cleanup can still release ownership after checking unchanged hardware
settings; a file error alone must not trap the controller in recovery.
Manual knobs and pre-existing firmware triggers must already be disabled.
The caller must reserve the controller against external software. The shared
connection rejects ordinary moves, stops and close operations from other
**navigate** stage wrappers while a slab owns it. Background position monitoring
skips the reserved connection.

Travel checks include approach, run-in, run-out, row/height positioning and
success-only return. The adapter intersects the hardware, configured and
calibrated limits. It observes commanded and actual encoder positions separately,
checks a configured following-error limit, and requires stable encoder readings
within endpoint tolerance for the configured observation time. Controller IDLE
alone does not complete a sweep.

Initial slow/height positions may be at a travel limit when the planned move is
inward. These axes do not return to their initial positions. Commanded
destinations and the fast-axis return still require the configured endpoint
clearance.

No controller setting needs restoring after these commands. ``restore`` verifies
the saved configuration and live tuning instead of writing them back. A changed
setting, failed stop or failed confirmation keeps the motion owner retained for
recovery. A successful fast-axis return occurs only when the coordinator invokes
``finalize_position(success=True)`` after durable data close; an aborted sweep
does not automatically return. Cancellation during an already-started success
return allows that bounded return to finish.

Stop cleanup uses a fresh settling deadline and ignores a cancellation already
requested by the acquisition. If natural-completion validation fails, recovery
switches to an explicit abort stop. Abort confirmation requires acknowledged
stops, finite current positions, IDLE and stable encoder readings. Persistent
warnings, following error or a position outside the scan window are recorded in
the cleanup evidence rather than repeatedly blocking confirmation of a stopped
motor. They still invalidate acquisition; warnings are not cleared and an aborted
sweep never returns automatically. Communication failure, nonfinite readback,
continuing motion, identity changes or changed settings retain ownership.

Ordinary position reporting continues to raise on failed reads so acquisition
cannot silently use stale coordinates. The microscope stop operation reports a
failed position refresh in its error list after attempting every stage stop.

Fixed height and a future third vendor
------------------------------------------

For the present stack, output 1 maps to logical ``x`` and output 2 to ``y``.
Use ``stage.axes: {fast: x, slow: y, height: z}`` and explicitly declare
``stage.fixed_height_um`` in calibrated stage coordinates. The height coordinate
is recorded as fixed, with no physical height readback. Every planned height must
equal it. Swapping the fast and slow roles supports Y scans without remapping
the physical motors.

Omitting ``fixed_height_um`` requires three actual motor roles. The current Zaber
implementation can bind them on the same fully mapped controller. The generic
``SlabStageAdapter.resolve_stage`` extension also permits a future composite
adapter to bind X/Y and an independently controlled height motor. That composite
adapter must implement ownership and recovery for both vendors; the current
implementation does not silently coordinate unrelated controllers.

Explicit motion policies
--------------------------

``stage.adapter_settings`` requires these entries:

.. list-table:: Zaber settings
   :header-rows: 1
   :widths: 35 65

   * - Key
     - Meaning
   * - ``controller_serial_number``
     - Controller identity, for example ``157208``.
   * - ``peripheral_serial_numbers``
     - Logical-axis identities, for example ``{x: '157460', y: '157459'}``.
   * - ``run_in_s``
     - Positive approach and departure time at the requested scan speed.
   * - ``settle_time_s`` / ``settle_timeout_s``
     - Stable observation interval and bounded settlement allowance.
   * - ``position_tolerance_um``
     - Maximum commanded/encoder error from a required endpoint.
   * - ``stationary_tolerance_um``
     - Maximum encoder change within the stable observation interval.
   * - ``following_error_limit_um``
     - Maximum command-to-encoder error during motion; also bounds the extra
       excursion allowed around planned travel.
   * - ``speed_tolerance_ppm``
     - Permitted native velocity rounding error in parts per million.

Choose these policies from measurements for the mounted load and direction;
there are no automatic qualification defaults. The adapter checks that run-in is
long enough for the read-back acceleration/deceleration and ramp time, but that
kinematic bound does not establish settled constant velocity. In particular, the
three-second analysis boundary used in earlier bench plots is not a universally
validated run-in time.

The common ``motion`` section still supplies return/row/height speeds, extra
margin, frame budgets and physical excursion policies. For Zaber,
``motion.axis_max_span_um`` keys are controller output numbers written as strings,
such as ``'1'`` and ``'2'``. ``motion.acceleration_ms`` remains an ASI profile field;
the Zaber adapter never applies it or derives an acceleration write from it.

Encoder observations and remaining acquisition work
-----------------------------------------------------

Without an explicit frame-source configuration, the adapter reports
``supports_encoder_frame_events=False`` and the physical acquisition backend
rejects it before preparing DAQ tasks or arming a camera. The opt-in NI source
described in :ref:`zaber_slab_frames` adds finite position events. Native raster
remains unsupported. A supplied scale or terminal name is a declaration, not
verified output calibration. Internal position units are not the external
quadrature-output scale.

The PXI connection and terminated Y wiring are now available. Bench count tests
on December 10, 2026 used Y only, with three 120 ohm differential terminations,
T8 minimum output spacing of 6,400 ns and 1 microsecond NI A/B filters. At
interpolation 100, the nominal output is 0.2 micrometres per X4 count
(5,000 counts/mm). The NI linear encoder distance per full A/B cycle is
0.8 micrometres; it is not the distance per X4 count.

Three forward/reverse pairs at each speed gave these results:

.. list-table:: Y count observations on the floating table
   :header-rows: 1

   * - Speed
     - Commanded travel
     - NI and scope net counts
   * - 14 micrometres/second
     - 56 micrometres
     - +280 / -280 (nominal +280 / -280)
   * - 1,400 micrometres/second
     - 2,800 micrometres
     - +13,998 / -13,998 (nominal +14,000 / -14,000)

NI and scope agreed on all twelve passes, and each round trip returned zero net
counts. The faster traversals consistently differed by 0.4 micrometres from
nominal travel. The cause remains unresolved; this is not established NI-specific
count loss and is not a calibrated scale correction. Scope and NI used independent
clocks. Common-clock endpoint comparisons and additional lengths/speeds remain
necessary before image-spacing qualification.

Seven stationary holds at each output scale remained within one NI count without
accumulating drift. Boundary recrossings persisted: one fine-scale hold contained
88,616 sampled edges in eight seconds with zero scope net counts, while the
ten-second NI record ended at +1. Different record windows prevent a synchronized
endpoint comparison. Coarse-profile median internal position standard deviation
changed from 9.22 to 8.09 nm after relocation, but the largest peak-to-peak span
increased from 88 to 171 nm. These observations do not isolate a table-vibration
effect. Internal position sampling at four milliseconds does not resolve
high-frequency vibration.

Peak absolute following error ranged from 3.68--4.62 micrometres at the slow speed
and 77.79--93.01 micrometres at the faster speed. Guard travel and acquisition
gating remain necessary; these peaks are not recommended error limits. Acceleration
and the restored load-specific tuning were preserved. Interpolation was returned
to 4 with output disabled after testing; production configuration was not changed.

Remaining instrument qualification:

1. Resolve the Y displacement discrepancy and qualify the other motor's electrical
   levels, polarity, scale and direction. Keep axis/load-specific qualification
   evidence rather than applying Y's results to X.
2. Qualify the finite NI source with actual T8 signals, including stationary
   boundary recrossings, startup, both directions, departure and return. The
   internal electrical checks below establish NI behavior with generated
   quadrature; they do not establish stage displacement or camera timing.
3. Verify first/last image positions, exactly one event per frame, finite pulse
   counts, pulse width, camera exposure feedback and missing/duplicate-event
   detection at approximately 1.4 micrometres and 10 Hz (14 micrometres/second).
4. Repeat at 1 kHz (1.4 millimetres/second), measuring startup delay, following
   error, interval jitter and camera/DAQ limits. Determine an acceptable scan
   window and direction-specific timing error before claiming this rate.
5. Exercise cancellation, inhibit, stop, reconnect and failed-receiver recovery.
   Add native row-boundary synchronization separately if native raster execution
   is needed. Keep acceleration and tuning at the mounted system's saved values.

Keep quadrature A/B filtering separate from the existing ``EncoderProgram``
frame-event input filter used for ASI signals. Filtering event pulses does not
convert quadrature into one event per image. The `Zaber protocol manual
<https://www.zaber.com/protocol-manual>`_ specifies a 10 kHz maximum for firmware
distance triggers. T8 quadrature has a separate throughput limit determined by
interpolation, analog encoder pitch and minimum edge spacing. The NI source
does not use firmware distance triggers. This distinction does not independently
establish what the engineer's quoted limit referred to. No 5 kHz camera
qualification has been performed.

The December 10 recovery also exposed a persistence gap: sixteen Y LIVE parameters
already differed from the verified load-specific profile before an unsuccessful
home attempt, and matched an older startup preset. After explicit restoration,
LIVE and preset 1 matched, startup selected 1, and cautious homing with a temporary
1 mm/s speed cap completed in 128.2 seconds. This motivated the commissioned
profile guard and explicit persistence controls. It did not establish that
**navigate** had written the earlier tuning, nor was a subsequent power-cycle
qualification performed.

These tasks require additional integration and physical qualification. Passing
the motion-session software tests or a motion-only hardware run does not prove
electrical timing, image spacing, optical accuracy or image acquisition.

.. _zaber_slab_frames:

Finite NI frame events (2026-12-10)
-------------------------------------

This opt-in implementation uses the existing physical-sweep interfaces and
shared NI resource lease. It is initially restricted to a nominal rate of at
most 10 Hz. For 1.4 micrometre image spacing, use 14 micrometres/second. An
approved servo profile is mandatory. No encoder, acceleration, tuning, speed,
or startup-preset setting is written by the adapter.

The source operates as follows:

1. A PXIe-6612 counter decodes direction from both quadrature inputs in X1 mode.
   Its terminal-count output reloads the count through the Z-index input at
   the fixed A-high/B-low phase. Retreating across a previous boundary counts
   backwards; it does not produce another forward frame event.
2. A finite counter divides these intermediate events and exports exactly the
   requested frame budget to one reserved PXI trigger line. The first event is
   offset into the image window, after the configured run-in distance. The
   counter stops in hardware after the finite budget, even if motion continues.
3. An independent X4 counter latches position at each frame event. Every
   successive latch must advance by exactly the configured image spacing.
   Missing reloads, duplicate events, wrong first-event offsets, incomplete
   budgets and input-buffer failures invalidate acquisition.
4. The existing NI executor consumes those position events and produces its
   finite camera/illumination waveform. Camera launch, exposure feedback and
   delivered images still require their existing independent checks. The
   position-event signal is not itself the final camera pulse.

The source starts after the other receivers and stops before their tasks are
cleared. Cleanup allows a bounded 100 ms DMA delivery tail for the last position
latches, checking them against the independently observed event count. An
unconfirmed task clear retains the shared NI lease. Acceleration, live tuning
and startup presets remain under the existing Zaber verification guard.

For the 20 micrometre analog encoder pitch on the commissioned LDQ stack, a T8
output interpolation of 2000 gives a full A/B cycle of 0.04 micrometres and an
X4 count of 0.01 micrometres. These are digital output increments, not claims
of mechanical accuracy. The NI source emits an intermediate event every seven
cycles and divides by five: 35 cycles, or 140 X4 counts, per image. A 6400 ns
T8 minimum edge interval and 1000 ns NI A/B filters retain the previously
commissioned filter margin. The source verifies the scale against the
controller's internal interpolation and native position conversion.

The first event has up to one A/B cycle of phase uncertainty relative to the
host-read encoder anchor. This does not accumulate between frames. A separate
anchor tolerance also bounds encoder drift before starting motion; a changed
anchor blocks the scan. Before anchoring, the position and stationary tolerances
are tightened to half the remaining anchor margin after allowing one A/B cycle
(0.03 micrometres for the example below). This waits out the approach transient
without changing servo tuning. The evidence records the anchor, direction, cycle size
and every latched X4 count. Absolute image registration still needs comparison
against an independent stage-position measurement.

Configuration and wiring
~~~~~~~~~~~~~~~~~~~~~~~~~~

Keep the existing terminated Y wiring: A+ to PXIe-6612 PFI23, B+ to PFI21, and
encoder ground to NI digital ground. The analog encoder remains connected to
the Zaber controller. Do not connect the physical encoder index to the NI
source's Z input; the NI reload uses an internal signal. Camera/illumination
outputs and feedback wiring need separate confirmation before enabling a real
acquisition. A synthetic camera does not qualify the physical camera adapter.

After separately configuring and verifying the T8 output, add this mapping to
the stage adapter settings in the instrument profile:

.. code-block:: yaml

    frame_trigger:
      encoder_port: 2
      interpolation: 2000
      output_width_ns: 6400

Set ``stage.encoder_output`` to ``T8``, ``stage.encoder_counts_per_mm`` to
``100000``, and the calibration's ``encoder_step_um`` to ``0.01``. Select Y as
the fast axis for the presently wired stack. Configure the NI source under
``daq.program`` using declared device aliases:

.. code-block:: yaml

    quadrature_source:
      encoder_counter: counter/ctr4
      position_counter: counter/ctr5
      pulse_counter: counter/ctr0
      pulse_counter_partner: counter/ctr1
      a_terminal: /counter/PFI23
      b_terminal: /counter/PFI21
      output_terminal: /counter/PXI_Trig1
      cycle_um: 0.04
      spacing_um: 1.4
      pulse_divisor: 5
      input_filter_ns: 1000
      anchor_tolerance_um: 0.1
      first_distance_um: null
      direction: 1

The runtime binds ``first_distance_um`` and ``direction`` after positioning;
leave the profile anchor null. The AO encoder input and independent position
monitor must both select ``PXI_Trig1`` on their own boards. The four source
counters, including the finite counter's adjacent partner, cannot also serve
as feedback counters. Device identities are resolved by model and serial number,
not solely by slot names. Retain the complete camera, exposure-feedback,
illumination-inhibit and motion policies required by the existing slab profile.
Set ``native`` to null.

At this interpolation and edge width the calculated sustained T8 limit is
1562.5 micrometres/second. Approach and return moves must also stay below that
limit while the output is enabled. Begin commissioning with 500 micrometres/
second approach/return speed, preserving margin for actual velocity transients;
the 14 micrometres/second scan speed is unchanged. The adapter rejects an
incompatible configured return speed. It does not reduce hardware acceleration
or modify the controller's saved maximum speed to compensate.

Electrical checks and limits
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

On December 10, 2026, controller 157208 and the loaded Y stage (peripheral
157459) drove the terminated T8 A/B inputs on PXIe-6612 serial 44885443. A
PXIe-6363, serial 44718255, independently timestamped the exported PXI events.
The source used the configuration above, 14 micrometres/second, 500 micrometres/
second approach/return, a 140 micrometre image window and 47 micrometre run-in
and run-out distances. The test used real motion and real NI counters; it did
not drive camera, AO, DO or illumination outputs or capture new scope traces.

Eight complete sweeps (four per direction) produced 808 events, 808 independent
position latches and exactly 140 X4 counts for all 800 inter-frame intervals.
Two cancellation runs each stopped at ten events, with no additional events
during stage stopping. Ten three-second stationary holds at the run-in position
produced zero frame events; raw position varied by one or two X4 counts
(0.01--0.02 micrometres peak to peak). These holds do not qualify reversal at
an image boundary.

.. list-table:: Measured finite-source behavior
   :header-rows: 1

   * - Measurement
     - Forward
     - Reverse
   * - Mean frame interval
     - 99.809 ms
     - 99.836 ms
   * - Minimum / maximum interval
     - 93.159 / 104.147 ms
     - 92.590 / 103.652 ms
   * - Maximum absolute following error in the image window
     - 0.372 micrometres
     - 0.341 micrometres
   * - Maximum absolute following error over the complete move
     - 3.401 micrometres
     - 3.408 micrometres

Following errors are asynchronous controller readbacks, whereas frame intervals
are NI hardware timestamps. Position-triggered frames remain equally spaced
while their time intervals vary with actual stage velocity. The first latch
was -0.028 to +0.026 micrometres from its nominal relative NI anchor, within
the one-cycle allowance. This is not independent absolute image registration.

The real-input tests caught two issues before qualification: anchoring during
the approach's settling tail, and a terminal-count reload offset. An initial
internal-PXI stimulus passed, but the filtered physical PFI path produced
120 rather than 140 X4 counts per frame; the independent position guard rejected
it. The corrected filtered-PFI reload is ``2**32 - cycles_per_tick - 1``.
The results above use that correction. Internal stimulus results are not a
substitute for this physical input qualification.

Full controller configuration, live tuning, startup values and acceleration
matched their pre-test snapshots. Temporary encoder-output and knob settings
were restored. X and Y finished homed, idle and warning-free at their original
commanded positions, 25000 and 42500 micrometres. The application configuration
was unchanged.

Before enabling a physical acquisition, qualify the camera pulse width and
polarity, launch and exposure feedback, delivered-image counts, independent
inhibit behavior, first/last image registration and boundary reversals on the
actual wiring. Repeat for X once its encoder is wired. Higher rates, native
multirow execution and the eventual third physical axis remain unqualified.
The current application profile remains motion-only; this opt-in source does
not silently convert a synthetic camera into physical imaging evidence.

Motion-only adapter check
---------------------------

On December 4, 2026, the adapter completed eight finite motion sessions on
controller 157208 with peripherals 157460 and 157459: each motor, both directions,
at 14 and 1400 micrometres/second. Each session used the preparation, readiness,
start, encoder-settling, natural-stop, verification, success-return and release
interfaces. Full controller configuration and live tuning matched before and
after. Both motors returned to their original commanded positions, 124110 and
272110 micrometres, with no warnings, and the serial connection closed.

The commissioning harness temporarily disabled and restored the manual knobs.
It used a three-second run-in choice, 0.6 micrometre endpoint tolerance, a
0.15 micrometre stationary tolerance observed for 0.5 seconds, and a ten-second
settlement allowance. These are the policies exercised in that check, not a
qualification of frame timing or recommended defaults for another load.

The opt-in test is
:file:`test/model/devices/stages/test_slab_zaber_hardware.py`. It requires exclusive
access, the identified stack and a clear 4.5 mm envelope on either side of each
starting position. For an authorized repeat, select a new report path:

.. code-block:: powershell

    $env:PYTHONPATH = "src"
    $env:NAVIGATE_ZABER_SLAB_PORT = "COM4"
    $env:NAVIGATE_ZABER_SLAB_DISABLE_KNOBS = "1"
    $env:NAVIGATE_ZABER_SLAB_REPORT = ".cache/zaber-slab/repeat-motion.json"
    pytest -p no:cov -o addopts= -m hardware -s test/model/devices/stages/test_slab_zaber_hardware.py

Omit ``NAVIGATE_ZABER_SLAB_DISABLE_KNOBS`` if knobs are already disabled. Ordinary
test runs exclude hardware; neither this test nor the adapter opens NI tasks or
arms a camera.

The vendor's `X-MCC manual <https://www.zaber.com/manuals/X-MCC>`_ describes the
encoder-output options. The `Zaber Trigger API
<https://software.zaber.com/motion-library/api/py/ascii/trigger/>`_ provides
firmware event primitives, but their suitability for this finite frame-event
contract still requires implementation and measurement.
