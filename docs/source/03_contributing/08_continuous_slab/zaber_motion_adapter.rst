.. _zaber_slab_motion:

Zaber continuous-slab motion adapter
========================================

The Zaber adapter implements ``SlabStageAdapter`` and ``SlabMotionSession`` using
the already connected :ref:`Zaber stage <zaber_stages>` device. It targets the X-MCC controller with
referenced linear motors and firmware 7.25 or later. It does not open COM4 a
second time, home the motors, or change acceleration, live servo tuning, saved
speed, encoder output, or manual-input settings.

Supported scope
---------------

The adapter prepares and executes one finite row at a time, in either direction.
It uses a finite ``move abs <position> <velocity>`` command with no acceleration
operand. Position and speed are converted through the Motion Library into native
integer units. Requested speeds must fit the configured quantization tolerance
and must not exceed the saved maximum speed.

Preparation validates the controller and peripheral serial numbers, homing state,
warnings, travel limits, calibrated role mapping and unchanged configuration.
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
------------------------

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

Encoder and PXI work still required
------------------------------------------

The motion adapter deliberately reports ``supports_encoder_frame_events=False``
and ``supports_native_raster=False``. The physical acquisition backend rejects
it before preparing DAQ tasks or arming the camera. A supplied encoder scale or
terminal name is a declaration, not verified output calibration. Internal
nanometre position units are not the external quadrature-output scale.

When the PXI connection and appropriate receiver wiring are available:

1. Measure the encoder output electrical levels, polarity, scale and direction
   with the scope and NI counters. Check both axes and both travel directions.
2. Implement a hardware position-event source that divides encoder positions to
   the requested image spacing and gates a finite scan window. Exclude approach,
   startup, departure, return and reversal edges. Host polling must not generate
   acquisition triggers. Raw A/B transitions do not satisfy the PR's one-event-
   per-frame contract.
3. Verify first/last image positions, exactly one event per frame, finite pulse
   counts, pulse width, camera exposure feedback and missing/duplicate-event
   detection at approximately 1.4 micrometres and 10 Hz (14 micrometres/second).
4. Repeat at 1 kHz (1.4 millimetres/second), measuring startup delay, following
   error, interval jitter and camera/DAQ limits. Determine an acceptable scan
   window and direction-specific timing error before claiming this rate.
5. Exercise cancellation, inhibit, stop, reconnect and failed-receiver recovery.
   Add native row-boundary synchronization separately if native raster execution
   is needed. Keep acceleration and tuning at the mounted system's saved values.

These tasks require additional integration and physical qualification. Passing
the motion-session software tests or a motion-only hardware run does not prove
electrical timing, image spacing, optical accuracy or image acquisition.

Motion-only adapter check
-------------------------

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
