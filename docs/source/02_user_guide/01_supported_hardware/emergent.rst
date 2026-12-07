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
  meaningful bits. The vendor conversion returns left-aligned Mono16; the
  adapter validates its six low bits and shifts back after row reordering.
  Packed formats, binning beyond 1x1, rolling-shutter modes and
  external triggering are rejected. Frame receipts and continuous slab capture
  are not advertised.
* ROI limits/increments are read from the camera. Exposure is seconds in
  **navigate** and integer microseconds in the SDK, rounded to a legal increment
  and read back. Exposure changes require idle acquisition; channels in one
  capture must share the confirmed exposure.
* The vendor conversion uses the camera's HZ line-reorder handle. Payload shape,
  stride and byte count are checked before copying into the application ring.
  Buffer-overwrite warnings and failed requeues prevent publishing a slot.
* Frame IDs are checked for duplicates and gaps. The ABI has a 64-bit field;
  set ``frame_counter_bits`` to 16 only if commissioning establishes that wire
  counter behavior. Timestamp units are not inferred or published.
* Stop cancels pending trigger waits before worker joins. Teardown stops and
  drains acquisition, releases original allocations, then closes the stream.
  Uncertain cleanup retains ownership until it succeeds. A faulted connection
  must be closed/reopened before further acquisition.
* Software timing is not deterministic external synchronization. SyntheticDAQ
  adds a minimum 10 ms delay; throughput must be measured with saving enabled.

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
