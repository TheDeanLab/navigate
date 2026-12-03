.. _prodrive_yooka:

Prodrive Yooka 21F
==================

**navigate** provides a Yooka 21F camera adapter using the standard GenTL
transport interface and the installed Prodrive producer. Software tests exercise
the camera interface, buffer ownership, frame-loss handling and saved images.
Physical camera, dual-Apollo, electrical and sustained-throughput qualification
remain pending. Continuous Slab physical execution remains disabled.

The adapter follows the existing camera interface for exposure, region of
interest (ROI), image format, acquisition and shutdown. It uses the existing
frame-receipt and owned-copy interfaces when explicit frame identities are
requested. Ordinary acquisition continues to use the shared image-ring interface.

Installation on the acquisition computer
----------------------------------------

1. Obtain the matching Apollo driver, firmware and GenTL producer from Prodrive.
   Follow the vendor installation instructions for the acquisition computer's
   Windows or Linux environment. A downloaded package is not evidence of an
   installed or qualified version.
2. Confirm camera operation in the vendor application, including both Apollo
   cards when required by the selected camera mode. The producer must expose
   one logical device/stream delivering a complete image. **navigate** does not
   concatenate independent card images or infer missing frame halves.
3. Install the optional Python consumer in the same environment as **navigate**.
   From a repository checkout, use:

   .. code-block:: console

      python -m pip install -e ".[prodrive]"

   The optional dependency is Harvesters 1.4.3; a compatible ``genicam`` runtime
   is also required. The vendor producer and drivers are separate installations.
   The FocalPoint SDK is not imported by this adapter.
4. Configure the exact camera serial and installed producer path. Do not use a
   device's discovery-list index as its persistent identity. Existing microscope
   definitions referring to the same serial share one counted connection.
5. Leave other devices virtual until commissioning. ``navigate -sh`` simulates
   the camera too and does not load the optional SDK or producer.

Configuration
-------------

This fragment belongs under the existing microscope's camera configuration.
Replace the example serial and path with the installed values. Select the
external trigger source matching the instrument wiring.

.. code-block:: yaml

   camera:
     hardware:
       type: prodrive.ProdriveYooka21F
       serial_number: "REPLACE_WITH_CAMERA_SERIAL"
       cti_path: "C:/vendor/a25fg-gentl-producer.cti"
       trigger_source: Line0
       producer_buffers: 8
       max_buffer_bytes: 536870912
       ready_timeout_s: 5.0
     flip_x: false
     flip_y: false
     pixel_size_in_microns: 4.5

``Line0`` uses the camera's external trigger input; ``LinkTrigger0`` uses CLHS
trigger messaging and needs separately verified routing. The adapter disables
AcquisitionStart triggering and configures FrameStart for the selected source.
It checks the camera's reported active/idle states during start and stop.

``producer_buffers`` limits SDK-owned images; its default is at most eight and
does not exceed the supplied application ring length. ``max_buffer_bytes``
checks the combined SDK and supplied application rings before the producer is
started. It does not include operating-system, writer, display or processing
memory. A large existing application ring can exceed this limit even when the
SDK ring is small. Choose the budget deliberately on the acquisition computer.

Current acquisition limits
--------------------------

* Normal, global-shutter area acquisition and 1x1 binning.
* Unpacked ``Mono8`` in ``uint8``, and ``Mono10``/``Mono12`` in ``uint16``.
  Raw intensities remain right-aligned; the adapter does not stretch them to
  fill the storage type. Packed ``Mono10p``/``Mono12p`` are rejected by capture.
* Camera-supported horizontal ROI and centered vertical ROI. Arbitrary vertical
  offsets and rolling Light-Sheet modes are unavailable.
* Timed exposure with one common confirmed exposure for all selected channels
  in a legacy acquisition. Yooka locks exposure while active. Different channel
  exposures are rejected before capture; acquire those settings separately.
* Legacy pacing uses the current camera-reported frame-rate upper bound as a
  conservative additional period. It is not a measurement of readout time or
  accepted external-trigger cadence.

For receipt acquisition, pixels stay in an SDK-owned buffer until copied into
the caller's owned storage. A failed queue or stop retains ownership. Uncopied
receipts must be consumed before stop; stopping the SDK can flush its pending
tail and is never proof that all expected frames arrived. Missing/duplicate IDs,
incomplete buffers and observed underruns invalidate acquisition. Frame IDs are
relative to the first observed ID; independent trigger counts must detect a
missing prefix or tail. No undocumented rollover is assumed.

Continuous Slab readiness reports installed identity, pixel layout, both
trigger banks, timing settings and buffer requirements. A successful software
check never enables physical slab acquisition. A failed selector restoration
retains ownership and requires recovery instead of reporting an idle camera.

The complete commissioning checklist is available in
:doc:`Yooka slab qualification </03_contributing/08_continuous_slab/yooka_slab_qualification>`.
