.. _emergent_hz21000:

Emergent HZ-21000-G
===================

**navigate** supports the monochrome HZ-21000-G through classic Emergent eSDK
4.06.01 and the Zeus NIC. The adapter uses the standard camera controls,
shared-camera connection factory and SyntheticDAQ software-trigger hook.
Software tests cover acquisition, settings, ownership, failures and saved images.
Physical software-triggered Mono8/Mono10 capture, saved Single, bounded Live,
Stop and reopen were exercised on 2026-12-07 with an HZ-21000GM reporting firmware
3.49. Spatial row ordering, deterministic timing and maximum throughput remain
subject to commissioning.

Install the optional binding
----------------------------

1. Install the vendor SDK and the correct NIC driver separately. On Ubuntu,
   the Zeus module is ``evt_nic``. Resolve IOMMU and Secure Boot requirements
   before loading it. The reviewed package explicitly excludes ``iommu=pt``;
   its installer does not sign the kernel module. Keep other workstation
   devices' requirements in mind when changing boot configuration.
2. Confirm the installed release. The package downloaded on 2026-12-07 identifies
   SDK 4.06.01 and installer 4.06.01.21402 despite a 4.06.02 website label.
   This adapter requires matching 4.06.01 headers and runtime. A different release
   needs a reviewed rebuild and tests before widening this version check.
3. In the **navigate** Python environment, install the optional dependency and
   build the binding. On Linux, the build also needs a C++ compiler and the
   development headers for that Python interpreter. Keep its output outside Git:

   .. code-block:: console

      python -m pip install -e ".[emergent]"
      python -m navigate.model.devices.APIs.emergent.build --sdk-root /opt/EVT --output /path/to/local/emergent-binding

   Use the resulting ``_navigate_emergent*.so`` as ``binding_path`` below. The
   extension links to the libraries under the selected SDK root. It uses the
   compiler's structure layouts and checks compiled/runtime versions before
   discovery. Building the extension performs no acquisition.

   Rebuild the extension after binding-definition changes; commissioning added
   the vendor missing-node and converted-monochrome format constants.

   Do not substitute the vendor's unmodified ``EVT_Py`` example: the downloaded
   example declares a 16-bit frame identifier while its current C header declares
   64 bits, shifting image pointers. **navigate** uses the C facade
   ``libEmergentCameraC.so`` and does not import that example.

Camera-only commissioning profile
----------------------------------

Create a separate profile with ``NAVIGATE_HOME=/path/to/emergent-test-profile``.
Use the configurator to create a microscope with virtual DAQ, stage, lasers,
shutter, filter wheel, galvos, remote focus and zoom. Then select
:guilabel:`Emergent HZ-21000-G` for its camera. Keep the serial as a quoted string
and select the exact compiled extension. Use the serial returned by SDK discovery;
the commissioned camera reports ``2017643`` although its invoice prints
``02017643``. Its firmware model string is ``HZ-21000GM``. This fragment belongs under that
microscope:

.. code-block:: yaml

   camera:
     hardware:
       type: emergent.EmergentHZ21000G
       serial_number: "REPLACE_WITH_CAMERA_SERIAL"
       binding_path: /path/to/local/emergent-binding/_navigate_emergent.cpython-312-x86_64-linux-gnu.so
     pixel_size_in_microns: 4.5
     frame_rate_limit_hz: 0
     sdk_buffer_count: 4
     capture_timeout_margin: 2.0
     frame_counter_bits: 64
     flip_x: false
     flip_y: false

Launch normally with the same ``NAVIGATE_HOME``. ``navigate -sh`` replaces the
camera too, so use it only for a separate fully simulated check. Select Normal,
Software, 1x1 binning and a small legal ROI for commissioning. The camera must
already use an unpacked Mono8 or Mono10 format, with ShortExposureMode disabled.
No physical auxiliary device needs to operate for these camera tests.

The SDK receive pool defaults to four frames plus one conversion target, with a
2 GB upper bound. Navigate's destination ring is separate. A 5120 x 4096 Mono8
image is 20 MiB; Mono10 in uint16 is 40 MiB. Set ``experiment.yml`` -> ``CameraParameters`` ->
``databuffer_size`` to a small
application ring (e.g. sixteen slots) deliberately instead of allocating the hundred-slot default
without considering its approximately 3.91 GiB Mono10 cost.

Supported behavior and limits
-----------------------------

* Single, Live and finite acquisition use one outstanding software command.
  The adapter selects AcquisitionStart triggering, MultiFrame with a count of
  one, Software source and PTP Off. A successful command is not counted as a
  delivered frame. Missing frames fail after exposure plus the configured margin;
  ambiguous commands are never retried automatically.
* Mono8 becomes uint8; unpacked Mono10 becomes right-aligned uint16 with ten
  meaningful bits. When the SDK supplies a row-reorder handle, vendor conversion
  returns left-aligned Mono16; the adapter validates its six low bits and shifts
  back after row reordering. Without a reorder handle, validated unpacked native
  pixels are copied directly, avoiding the Mono10 rescaling round trip.
  Packed formats, binning beyond 1x1 and rolling-shutter modes are rejected.
  External reception and stable frame receipts are available for commissioning;
  physical trigger acceptance must be verified independently.
* ROI limits/increments are read from the camera. Exposure is seconds in
  **navigate** and integer microseconds in the SDK, rounded to a legal increment
  and read back. Exposure changes require idle acquisition; channels in one
  capture must share the confirmed exposure.
* Payload shape, stride and byte count are checked before copying into the
  application ring. A native-copy optimization is used only when the SDK reports
  no line-reorder handle; otherwise the vendor conversion is retained.
  Buffer-overwrite warnings and failed requeues prevent publishing a slot.
* Frame IDs are checked for duplicates and gaps. The ABI has a 64-bit field;
  set ``frame_counter_bits`` to 16 only if commissioning establishes that wire
  counter behavior. Timestamp units are not inferred or published.
* Stop cancels pending trigger waits before worker joins. Teardown stops and
  drains acquisition, releases original allocations, then closes the stream.
  Uncertain cleanup retains ownership until it succeeds. A faulted connection
  must be closed/reopened before further acquisition.
* ``frame_rate_limit_hz`` is optional. Omit it to preserve the camera's saved
  rate, set it to zero for the highest legal rate, or use a positive integer cap
  in Hz. The adapter updates this rate after idle exposure, ROI or format changes.
  Camera limits still apply; a long exposure lowers the maximum legal rate. Both
  the rate limit and resulting exposure limit are checked, because firmware may
  advertise a rate that would shorten the requested exposure.
* The GUI readout field is a minimum-frame-period estimate for the current ROI
  and format, probed at minimum exposure while idle. It is not a measured sensor
  readout time. A saved 10 Hz rate previously appeared here as 100 ms; that limiter
  now belongs to acquisition pacing. Pacing respects both the configured rate and
  exposure plus the estimated minimum period.
* Software timing is not deterministic external synchronization. The Emergent
  adapter opts into lower-delay SyntheticDAQ pacing; other cameras retain the
  legacy minimum 10 ms delay. Waveform settling and frame-period margins still
  apply. Measure throughput separately with saving enabled.

Qualification after driver setup
---------------------------------

Close other camera clients. Record the exact Navigate revision, module and SDK
versions, camera serial/firmware, ROI, format and exposure. Start with one command,
then 100 paced commands and require exactly 100 frames. Verify a spatial target
or camera test pattern for correct HZ row order and Mono10 bit alignment. Test
exposure/ROI changes, pending-read Stop, repeated reopen, Single save/readback and
bounded Live/finite recording. Repeat full-frame Mono8 and Mono10 while recording
counts, memory and errors. These results are separate from fake-SDK software tests.

The implementation plan in
``docs/superpowers/plans/2026-12-07-emergent-camera-integration.rst`` records the
reviewed vendor sources and hardware acceptance criteria.

Initial hardware results (2026-12-07)
-------------------------------------

At 1 ms exposure and a configured 10 Hz frame rate, 100 software triggers each
produced 100 consecutive frames at 640 x 480 in Mono8 and Mono10. Three full-frame
5120 x 4096 test-pattern images in each format passed range checks. Mono10
normalization produced values within 0--1023. These were paced CPU-memory tests,
not a maximum-throughput benchmark.

The headless acquisition model saved a Single image, delivered twelve Live
frames across an eight-slot ring, stopped in approximately 0.36 seconds and
released the camera for a subsequent open. All auxiliary devices were synthetic.
The TIFF writer's shaped-axes metadata warning remains; pixel readback passed,
but downstream multidimensional metadata compatibility was not established.


Software-trigger throughput (2026-12-07)
-----------------------------------------

The original 10 Hz setting caused a misleading 100 ms readout display. Separating
that rate limiter from the minimum-period estimate and removing the opt-in
SyntheticDAQ sleep floor improved the supported software-trigger path. Native
copying, when no reorder handle is supplied, also removed the expensive Mono10
conversion round trip.

On firmware 3.49, at full 5120 x 4096 resolution and 100 microseconds exposure,
the headless **navigate** Live model delivered approximately 298 fps in Mono8 and
134 fps in unpacked Mono10 over separate 15-second runs. At 640 x 480 it delivered
approximately 1,520 and 1,475 fps respectively. An additional 30 ms exposure run
delivered approximately 31 fps with a 33 Hz camera limiter. Synthetic auxiliary
waveform delays were zero for these camera-only runs. These measurements exclude
GUI rendering and disk saving; Stop completed in 0.24--0.35 seconds. One outstanding
command may be cancelled at Stop and is reported separately from delivered frames.

A separate sequential adapter/DAQ benchmark delivered 12,000 of 12,000 frames
with consecutive IDs and no capture failures across both formats and ROI sizes.
Its full-frame DAQ rates improved from approximately 88 to 298 fps (Mono8) and
24 to 128 fps (Mono10). Full-frame native-copy and vendor-converted test-pattern
images matched exactly for both supported formats when the reorder handle was null.

The vendor advertises 542 fps at 8 bit and 400 fps at 10 bit. This firmware reported
542 Hz for Mono8, 279 Hz for unpacked Mono10 and 372 Hz for Mono10Packed. Packed
mode was inspected only and remains unsupported by this adapter. The 400-versus-372
limit discrepancy remains unresolved. The CPU-copy, one-command-at-a-time path
does not establish maximum camera/NIC throughput or deterministic synchronization.

SyntheticDAQ uses the generic cached ``CameraBase.minimum_frame_interval`` and
``software_trigger_minimum_delay`` capabilities. Drivers confirm their period
before arming and may explicitly lower the compatibility floor when supported.
The slowest active camera and waveform duration govern shared pacing; a 5% margin
applies to the camera period. Other drivers retain the 10 ms default floor.


On revision ``ac96a5465``, eight acquisition cycles with changes to format, ROI
and exposure delivered 80 of 80 frames. Two camera closes/reopens succeeded.
Three deliberate cancellations during 800 ms exposures completed cleanup in
approximately one second, followed by a successful new capture. A finite
64-frame Mono10 acquisition at 640 x 480 and 1 ms exposure, with a simulated
stage, saved and read back a uint16 TIFF stack of shape (64, 480, 640), with values
within the ten-bit range. The initial headless fixture's stale per-microscope
image dimensions caused a MIP error; aligning its metadata dimensions fixed that
fixture error. The separate Single TIFF shaped-axes warning remains.


External triggering and slab commissioning
------------------------------------------

Select :guilabel:`External` for DAQ-driven timed exposures. The Emergent adapter
selects vendor mode AS-D1: AcquisitionStart, MultiFrame, one frame per trigger,
Hardware source, GPI_4 rising edge and Internal exposure end. PTP is disabled,
trigger delay is zero, and ``external_trigger_debounce_count`` defaults to 50.
The debounce value is a camera filter count, not a pulse width in microseconds.
Qualify it against the measured DAQ pulse. Exposure duration remains controlled
by **navigate**. Software mode retains its one-command/one-frame behavior.

The official `GPIO connector diagram and pinout
<https://docs.emergentvisiontec.com/cameras/gpio-ports-schematics>`_ show the
12-pin connector looking into the back of the camera. For the illustrated
vendor breakout, red/pin 12 is GPI_4 (0--5 V TTL input), green/pin 9 is GND,
and pink/pin 7 is GPO_0 (TTL output). These colors are not universal cable
assignments. GND is also available on pin 8; some power breakouts reserve pin 9
for the supply return. Identify exposed wires by continuity with the cable
disconnected from the camera, DAQ and power before wiring. Do not connect 12 V supply conductors
or pin 10 (DNC) to a DAQ input/output. The optoisolated return ISO_GND is not
the TTL return. The Eros 8-pin and line-scan connector assignments differ.

Use `AS-D1 hardware triggers
<https://docs.emergentvisiontec.com/cameras/trigger-modes-for-area-scan-cameras>`_
for internal exposure duration. AS-D2 pulse-width exposure is not implemented.

The physical slab pipeline can select ``adapter: emergent`` and
``transport: emergent-esdk``. Its initial Emergent path requires full-frame
Mono10 with zero offsets, 1x1 binning and its existing uint16 storage contract.
Replace only the camera section of a separately commissioned instrument profile:

.. code-block:: yaml

   camera:
     adapter: emergent
     serial_number: "REPLACE_WITH_SDK_SERIAL"
     transport: emergent-esdk
     shape: [4096, 5120]
     dtype: uint16
     trigger_polarity: positive
     exposure_output: {source: GPO_0, polarity: positive}
     adapter_settings: {PixelFormat: Mono10, OffsetX: 0, OffsetY: 0}

The adapter uses the existing camera connection, snapshots camera/trigger/GPIO
settings, configures active-high GPO_0 exposure feedback, and arms owned receipt
buffers before the slab executor enables DAQ pulses. Stop must release the SDK
pool before restoration. Late frames during native stop are reported as an
integrity issue. Restoration failure keeps the connection blocked.

Receipt sequences count delivered frames with checked SDK frame-ID continuity.
The first delivered frame is sequence zero; it does not establish acceptance of
the first DAQ pulse. Timestamps are host receipt-poll times, not exposure times.
The slab executor must compare independent position, launch, exposure-feedback
and received-frame counts. Rate limits and software tests are not physical
cadence qualification.

Normal NI acquisition uses its configured counter output; slab uses the digital
camera-pulse line declared by the instrument profile. These need not be the same
physical terminal. Confirm each route and use one output driver at a time; do
not tie two DAQ outputs together. Existing software-only profiles retain their
SyntheticDAQ configuration until a separate physical profile is commissioned.

On 2026-12-08, the HZ-21000GM accepted the new External/Software and GPO_0 node
settings while idle, with exact restoration afterward. This is configuration
validation only. External image capture, exposure/trigger correspondence and
slab motion remain unqualified. NI discovery subsequently recovered with Zeus
loaded; physical wiring and acquisition qualification are still pending.
