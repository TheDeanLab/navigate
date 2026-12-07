Emergent HZ-21000-G software-trigger integration plan
=====================================================

Review date is 2026-12-07. Target repository is
``/home/mindspan/Documents/git/navigate``. The dedicated branch is
``codex/emergent-hz21000-software-trigger``, created from clean ``develop`` at
``5bbe9a58a6611d2244c9cc7abdf1b9b92dbf3b56``.

This document specifies the implementation and its acceptance criteria. The
operator has connected and powered the camera and authorized software-triggered
camera tests. SDK configuration will follow the operator's meeting. As of this
review, the Zeus endpoint ``0000:81:00.0`` (``1e5e:1000``) remains unbound and
``/opt/EVT`` is absent. Camera discovery, firmware readback and imaging are pending.
The invoice identifies camera serial ``02017643`` and Zeus serial ``02017637``.

Intended result and architecture
--------------------------------

Implement ordinary single-image acquisition, Live, finite software-triggered
recording, idle exposure/ROI/depth changes, and repeatable stop/restart through
**navigate**'s existing controls. Initial qualification uses one real camera with
synthetic auxiliary devices. Physical external triggering is a future phase after
the additional hardware is available.

The proposed class is ``EmergentHZ21000GCamera(CameraBase, SharedCameraDevice)``
in ``src/navigate/model/devices/camera/emergent.py``. A small transport module in
``src/navigate/model/devices/APIs/emergent/`` owns vendor handles and buffers.
Keep camera policy, shared-memory slot selection and **navigate** configuration
in the adapter. Keep SDK-specific nodes, error codes and frame lifetimes in the
transport. Reuse the shared connection factory, format/capability objects,
software-trigger hooks, image writers and controller event flow.

Use classic eSDK through a small header-compiled binding to its C facade,
``libEmergentCameraC.so``. Static inspection of the downloaded package found
an incompatible frame declaration in its bundled ``EVT_Py`` example; the exact
evidence is recorded below. Treat that example as reference material. Emergent
recommends eSDK Pro for new
applications, and Pro uses a C++ client/server and processing-pipeline runtime.
The proposed choice follows **navigate**'s existing direct camera ownership and
Python model process. Keep vendor headers/libraries external and confirm their
distribution terms and supported threading contract. Pro's reduced-resolution
RGBA preview API cannot supply the quantitative image arrays this integration
requires. Sources are `Vendor Quick Start`_, `SDK examples`_, `Pro architecture`_
and `Pro Camera API`_.

Existing integration points
---------------------------

The following references were checked at the reviewed revision.

* ``config/configuration_database.py:1`` registers camera names and modules.
  Add ``"Emergent HZ-21000-G": ("EmergentHZ21000G", "emergent")``.
* ``model/device_startup_functions.py:480`` resolves the camera class. Its
  shared-camera path at line 534 passes a counted ``CameraConnectionLease``.
  Implement ``connection_spec(hardware)`` and ``connect(...)`` for that factory.
* ``model/devices/camera/shared_connection.py`` supplies connection identity,
  compatible-owner leases, last-owner cleanup and failed-close retention.
  The SDK transport additionally enforces one active acquisition owner.
* ``model/microscope.py:390`` attaches a real camera to ``SyntheticDAQ`` and
  selects ``Software``. ``configure_camera()`` at line 483 applies idle settings
  before buffer allocation and acquisition preparation.
* ``model/model.py:2226`` calls the DAQ from the signal thread.
  ``model/devices/daq/synthetic.py:122`` calls ``camera.generate_new_frame()``.
  The data thread calls ``get_new_frame()`` at ``model/model.py:1896`` and passes
  completed shared-buffer indices to saving, processing and display.
* ``model/devices/camera/format.py`` defines ``CameraImageFormat``,
  ``CameraSettingCapability`` and ``CameraExposureTiming``. The existing
  pipeline allocates buffers by confirmed shape and dtype.
* ``config/device_schema.py:319`` reads literal ``SettingSpec`` schemas through
  AST inspection. Camera selection and configuration must work before the SDK
  is loaded. The GUI already consumes ``supported_trigger_sources``.

Paths in this section are relative to ``src/navigate/``. Prodrive's newer camera
adapter provides the shared-ownership and checked-buffer precedent. Hamamatsu
provides the existing software-trigger hook. Reuse their contracts and applicable
helpers while implementing Emergent's own SDK semantics.

1. Establish the installed SDK contract
---------------------------------------

Downloaded package review
~~~~~~~~~~~~~~~~~~~~~~~~~

On 2026-12-07 the authenticated vendor download delivered
``eSDK_4_06_01_eCap_2_14_02_Ubuntu_24_04_6_8_0_x64.zip`` (98,720,965 bytes),
although the website labels the selection 4.06.02. The archive's SHA-256 is
``ae0ae3299c67a0cdb73a24581ba52a67535e16337396f27881ff27924297eb95``.
``Release_Notes.txt:1`` identifies installer 4.06.01.21402, and
``eSDK/include/esdk.h:9`` identifies SDK 4.06.01. ZIP integrity validation passed;
the DEB was extracted for inspection without installation or SDK execution.
The original and extraction are under
``/home/mindspan/Downloads/emergent-2026-12-07/``; the extracted vendor root is
``extracted/opt/EVT/``. Paths below refer to that root.

The current C header ``eSDK/include/EmergentCameraC.h:62`` declares a 64-bit
``frame_id``. The bundled Python CFFI declaration in
``eSDK/Examples/EVT_Py/EVT_Py/_eSDK_cffi/_eSDK_cffi_loader.py:96`` still uses
``unsigned short``. Hardware-free compiler assertions established the native
header layout; the Python declaration has a different layout on this x86-64 host:

=============================== ========== ==============
Layout item                     C header   Python example
=============================== ========== ==============
Frame size (bytes)               344        336
``frame_id`` byte offset         40         36
``imagePtr`` byte offset         48         40
``privateData`` byte offset      88         80
=============================== ========== ==============

This undersizes the Python allocation and shifts pointer fields. Do not run the
unmodified Python acquisition example. Build a minimal optional CFFI API-mode
binding or compiled shim against ``EmergentCameraC.h`` so the compiler determines
layouts. Verify all exposed structures, field offsets, handle types and loaded
SDK identity before frame operations. An ABI mismatch must fail before opening
a camera. Preserve vendor files unchanged.

The Python example has no packaging metadata; its import is
``from EVT_Py import EVT_Py``. Its README says tested with Python 3.10 and lists
cffi/Pillow, with numba for GPU examples. Its CPU transport uses cffi and the
standard library. Its loader resolves
``EMERGENT_DIR/eSDK/lib/libEmergentCameraC.so``. It omits UInt32 increments,
feature attributes, general string values and SDK version access, and reduces
all nonzero results to string-only exceptions. The C facade supplies these
functions and numerical statuses. The Navigate binding should expose them
directly, with optional build dependencies and lazy connection-time loading.
This avoids making the example's import tree or private members a dependency.

Installation and hardware qualification
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The package's Zeus path is ``install_eSdk.sh -i EVT`` and module ``evt_nic``
(driver source 3.1.1, PCI driver name ``evt_nic_driver``). Static inspection found
two prerequisites for this host: its current ``/proc/cmdline`` includes
``iommu=pt``, explicitly unsupported for EVT NICs by ``eSDK/doc/readme.txt:102``;
and Secure Boot is enabled, while the EVT install path builds/loads an unsigned
module without DKMS or signing. Resolve translated-IOMMU compatibility with the
workstation's other devices and trusted module signing before driver loading.
Installation remains a separate operator setup step. The package describes the
Emergent NIC transport as GVSP; establish the actual path during commissioning.

After the operator configures Emergent software, record the original installer
path and SHA-256, eSDK version, kernel, NIC module/version/signer, firmware,
actual camera serial/model, link speed and relevant camera XML identity. Verify
the target camera by its string serial, preserving its leading zero.

Compare the installed headers/libraries with the reviewed archive. This
workstation's Navigate environment reports Python 3.12.3, while Navigate's project
metadata still permits Python 3.9.7. Test the optional binding against the project's
supported environments and give a clear connection-time error if unavailable.

Resolve these concrete questions from the installed package and a small SDK
probe before implementing the adapter:

* Compile/link requirements, runtime library search and supported eSDK versions.
  Compare the compiled binding's ABI with the installed headers and inspect
  native dependency resolution before any camera call.
* Camera enumeration/open and typed feature access, including enums, limits,
  increments and units. Determine the exact software-trigger node names.
* Whether frame waits release the GIL and whether trigger/read/stop operations
  can overlap safely. Establish documented buffer drain/free ordering.
* SDK frame completeness, byte length, row stride, counter width, timestamp
  units, unpacked Mono10 alignment and any camera-ready indication.

CFFI permits native calls to run without the Python GIL; that does not establish
SDK thread safety. Begin with finite receive polls serialized with control calls
under one per-connection lock, releasing it between polls so triggers and Stop
can proceed. Bound lock acquisition and test fairness under load. If that cannot
meet the acquisition contract, use one SDK worker with explicit commands and
bounded shutdown. Store vendor distributions outside Git and keep application
code in the Navigate repository.

Acceptance is a reproducible software-triggered SDK capture on serial
``02017643``, with exact settings and buffer-lifetime behavior recorded.

2. Implement transport and connection ownership
-----------------------------------------------

Add lazy SDK loading in ``connect()``. Identify the shared physical connection
by vendor and camera serial, and include canonical SDK identity/version in
compatibility checks. Model and serial mismatch must fail explicitly.
Virtual Devices mode and importing the configurator must succeed without EVT.

The connection owns the SDK camera, stream and a bounded receive pool. Use
counted leases for multiple microscope references and an exclusive active-owner
token for configuration/acquisition. Serialize shared parameter transactions.
Cover partial open, constructor failure, duplicate close, last-owner release,
failed cleanup and subsequent reopen. Track allocated-buffer owners independently
from temporary received-frame wrappers. Classify cleanup results by documented
effect: ``EVT_CameraCloseStream`` stops the stream and ``EVT_ReleaseFrameBuffer``
releases memory even when they return ``EVT_ERROR_DEVICE_LOST_CONNECTION``
(``EmergentCameraAPIs.h:703,738``). Mark these resources released to avoid double
free; retain ownership only where the result leaves cleanup genuinely uncertain.

Wrap the installed equivalents of ``EVT_ListDevices``, ``EVT_CameraOpen``, typed
parameter get/set/range functions, command execution, stream open/close,
allocation/queue/get/release, line conversion and camera close. Use the C facade's
opaque ``Camera_Handle`` and typed feature metadata. Error messages should include
operation, node where applicable, serial and SDK error code. Ordinary poll
timeouts remain distinct from disconnects, corrupt frames and invalid settings.
``EVT_CameraGetFrame`` uses milliseconds and returns ``EVT_ERROR_AGAIN`` for
an ordinary finite empty poll. Never use ``EVT_INFINITE`` during acquisition.
Sources are `Connection API`_, `Frame API`_ and `Error codes`_.

3. Map settings to CameraBase
-----------------------------

Override base defaults with ``supported_sensor_modes=["Normal"]`` and
``supported_trigger_sources=["Software"]``. Expose confirmed capabilities through
the existing settings interface. Reject unsupported modes before starting a
stream. Initial binning is 1x1, with additional choices enabled only after their
SDK nodes, geometry and pixel behavior are implemented and verified.

* Exposure uses seconds in Navigate. Emergent documents ``Exposure`` in integer
  microseconds. Discover its live range/increment, apply deterministic rounding,
  read back the actual value and return confirmed seconds. Establish ordinary
  exposure units by handling ``ShortExposureMode`` if present. Do not substitute
  the Prodrive adapter's ``ExposureTime`` node name. Sources are `Exposure`_ and
  `Short exposure mode`_.
* Map centered ROI requests to ``Width``, ``Height``, ``OffsetX`` and ``OffsetY``.
  Query each limit/increment, check boundaries and apply changes in the SDK's
  required order. Snapshot dependent values and roll back partial failures.
  Report actual geometry through ``get_camera_geometry()``. Source is
  `Image format features`_.
* Begin with unpacked ``Mono8`` as uint8 and ``Mono10`` as right-aligned uint16
  with 10 meaningful bits, intersected with the camera's enumerated choices.
  Expose depth through ``CameraSettingCapability`` and return
  ``CameraImageFormat``. Packed formats require a separate tested decoder.
* Use idle transactions for ROI/depth changes and verify all affected readbacks
  before accepting them. Failed restoration invalidates the connection for
  capture until recovery succeeds. Test same-shape dtype changes through the
  existing shared-memory rebuild path.
* Implement exposure confirmation using ``CameraExposureTiming(actual, actual)``
  for area capture. Set ``requires_idle_exposure`` if the installed firmware
  locks exposure while armed, allowing the existing preparation logic to reject
  incompatible multi-channel exposures. Measure or conservatively derive pacing
  from verified device information and label the source.

The product specification lists 5120 x 4096 pixels, global shutter, 4.5 micrometre
pixels and Mono8/Mono10/Mono10Packed. These guide implementation defaults while
runtime discovery establishes the connected unit's capabilities. Source is the
`HZ-21000-G product page`_.

4. Implement one software command per image
-------------------------------------------

Configure the vendor's AS-B recipe with ``AcquisitionMode=MultiFrame``,
``TriggerMode=On``, ``TriggerSource=Software``, ``AcquisitionFrameCount=1`` and
PTP disabled, using the installed enum values and readbacks. Explicitly select
and read back ``TriggerSelector=AcquisitionStart`` for this AS-B mode if exposed;
reject incompatible firmware semantics. The bundled AcquisitionControl example
also demonstrates a different ``FrameStart`` selection with per-frame rearming,
so do not inherit a saved selector or copy its acquisition loop blindly. Open
the host stream, allocate and queue ZERO_COPY receive buffers, then arm with
``AcquisitionStart``. The vendor describes continued arming until ``AcquisitionStop``.
Verify repeated triggers on this firmware. Sources are `Software trigger modes`_
and `AcquisitionStart`_.

``initialize_image_series()`` validates the Navigate destination ring, prepares
SDK buffers and resets capture-local state. ``generate_new_frame()`` reserves
one pending exposure and executes ``TriggerSoftware`` only when armed. The
signal thread may wait for completion of the previous request using a bounded
condition wait that releases the shared lock. ``get_new_frame()`` receives and
copies completed frames on the data thread, then clears that pending request.

Use finite native waits and a capture deadline based on exposure plus measured
transport margin. Never hold the control lock while waiting indefinitely for a
frame that requires the signal thread to issue a command. Stop, acquisition
failure and partial-start cleanup must wake waiters. The current Stop path joins
the signal thread before resuming a paused data thread. Add a nonblocking
``CameraBase.request_acquisition_stop()`` hook with a default no-op, implemented
by Emergent to cancel pending trigger waits and prevent further commands. Call
it for active cameras before the model joins signal/data threads. Keep final
SDK cleanup in ``close_image_series()`` after native operations are quiescent.
Treat cancellation as a normal stop outcome. Review the settings-change join
path as well, preserving its drain/restart behavior. Test a pending request with
a paused, absent or not-yet-started receiver so Stop cannot depend on delivery.

An early trigger may be ignored by the camera. A successful command return is
only a submitted request. Track requested, delivered and failed counts, avoid
automatic reissue of ambiguous commands, and report an expired request as an
acquisition failure. Test zero frames before the first command and exactly one
complete frame per command.

SyntheticDAQ's current 10 ms minimum sleep already limits this route to roughly
100 trigger cycles/s before other work. Qualification starts at modest rates.
Record achieved rates independently of the vendor's maximum frame-rate figures.

5. Validate and transfer frames
-------------------------------

Use SDK-owned receive buffers and copy complete images into Navigate-owned
shared memory before requeueing the native buffer. Implement ``get_new_frame()``
with completed ring-slot indices, bounded empty polls, and explicit fatal errors.
Validate width, height, format, padding, stride, payload size and writable target
dtype. Test native little-endian alignment and the entire Mono10 numerical range.
``bufferSize`` is valid payload bytes, not allocated capacity; there is no generic
completeness flag in this frame structure. Check the receive result and payload
contract explicitly.

Qualify HZ-21000 line ordering. The installed SDK documents model-specific line
reordering and passes a camera reorder handle into ``EVT_FrameConvert``; the
Python conversion example does this even for monochrome frames. Determine which
reordering the Zeus/firmware path already performs, then apply vendor conversion
exactly once as needed, preserving pixel depth. Allocate any conversion target
as a separate DEFAULT buffer and include it in the memory budget. A structured
test pattern or known spatial target must verify row ordering in addition to
shape and dtype.

Check requeue status before publishing a completed Navigate slot. The header
documents ``EVT_ERROR_BADFD`` from ``EVT_CameraQueueFrame`` as a warning that
new data overwrote the received frame. Discard the suspect destination and report
lost integrity. Establish whether that warning also confirms requeue before
attempting recovery, so the same native buffer is not returned twice.

Track delivered frame identifiers using the actual installed SDK's counter
width, including wraparound, duplicate frames and gaps. Label timestamp units
and origin only when established. The downloaded C header has a 64-bit frame ID;
the public structure page and bundled Python declaration still describe 16 bits.
Keep the ABI field width separate from the camera/wire counter's actual rollover
semantics. Timestamp fields have different meanings. Sources are the downloaded
headers and `Frame structures`_.

Keep native pool capacity independent of Navigate's destination-ring capacity.
A full Mono8 frame is 20 MiB, and a uint16 Mono10 image is 40 MiB. The existing
100-slot default can allocate about 3.91 GiB for the Mono10 destination ring
alone. Start commissioning with a supported small ROI and explicitly budget both
rings. Proposed initial settings are four SDK buffers and sixteen Navigate
slots, subject to vendor minimums and measured memory use.
The packaged Linux IOMMU instructions specify up to 2 GB for the SDK ringbuffer;
this is separate from Navigate's shared-memory destination ring.

``close_image_series()`` stops accepting commands, completes or cancels the
bounded receive path according to the SDK. Follow the installed example's normal
order: AcquisitionStop, bounded drain to ``EVT_ERROR_AGAIN``, release the original
allocated buffers, then close the host stream. Drain must also terminate on a
deadline or fatal error; the sample's unbounded loop is not suitable for failure
handling. Implement explicit partial-start/disconnection paths according to the
documented resource effects. Cleanup is repeatable after normal capture and
partial failure.
``close_camera()`` releases its lease. SDK memory can only be freed after DMA and
receiver access are resolved.

Frame receipts are optional for normal Single/Live acquisition. Keep their base
capability unavailable in this phase. Exact stable-copy receipts and continuous
slab qualification can be implemented when those acquisition modes are requested.

6. Complete normal entry points and error handling
--------------------------------------------------

Add the registry entry, a literal connection/settings schema and a documented
camera-only example configuration. Use ``NAVIGATE_HOME`` with an isolated test
profile and the normal launch path. Select the real Emergent camera and synthetic
DAQ, stage, lasers, shutter, filter wheel, galvos, remote focus and zoom.
Global Virtual Devices mode substitutes every physical device, including the
camera, so it is suitable for a separate SDK-free regression check.

Harden ``Model.run_data_process()`` around frame retrieval and processing. The
current loop can raise before reaching ``end_acquisition()`` and the final
``"stop"`` pipe message. On failure, stop further signal submission, preserve
the original error, release pause/wait state, finish cleanup and notify the GUI.
Extend ``test/model/test_camera_stop_notification.py`` for exceptions during
reads, processing and cleanup, with exactly-once notification in that path.
Test the pre-join cancellation hook with existing backends retaining its no-op
default, and cover both data-thread and synchronous acquisition paths.
Make timeout advice reflect the selected trigger source. Apply corresponding
cleanup coverage to the secondary-camera data loop if that entry point is exposed
to this adapter. Preserve the existing controller/model thread boundary.

Use existing writers and display controls for normalized uint8/uint16 frames.
Document the SDK installation, software-trigger configuration, supported
capabilities and practical rate limits in reStructuredText under the camera
hardware documentation, with a visible toctree entry.

7. Test and qualify in increasing scope
---------------------------------------

Automated tests use a fake SDK and normal test-profile isolation. Add focused
tests under ``test/model/devices/APIs/emergent/`` and
``test/model/devices/camera/test_emergent.py``, then extend existing startup,
shared-camera, buffer-format, synthetic-DAQ and stop-notification tests.

Required cases include missing SDK, incompatible native layouts, explicit serial/model
selection, owner conflicts, all software-mode readbacks, exposure units and
rounding, ROI increments and rollback, unsupported saved settings, dtype changes,
early/rejected/ambiguous triggers, finite receive timeouts, corrupt/short frames,
padding, line reordering, frame-counter wrap/gaps, ring wrap, overwrite warnings,
requeue failure, documented disconnect cleanup, partial start,
stop while waiting and repeated reopen. A fake-SDK pipeline test must reach the
camera through ``start_device()``, trigger through SyntheticDAQ, and save/read
back exact image values through an existing writer.

Physical tests are marked ``pytest.mark.hardware`` and selected explicitly after
the SDK setup. Close other acquisition clients before each test. Snapshot and
restore affected camera settings where safely supported.

1. Vendor SDK discovers the configured serial and reads its firmware/capabilities.
2. Small ROI, Mono8, single software trigger, then 100 paced commands. Require
   100 complete images, no unexpected pre-trigger images and no sequence gaps.
3. Verify exposure readback and changes, legal ROI boundaries, idle format changes,
   stop during a pending read, and repeated start/stop/restart.
4. Run Navigate Single and save/readback, then bounded Live start/stop cycles and
   a finite saved sequence through its normal controls.
5. Repeat full-frame Mono8 and unpacked Mono10. Verify array/file dtype, geometry,
   meaningful bit depth, counts and pixel equality. Use an identified camera test
   pattern or spatial target to verify row order and numerical alignment.
6. Measure sustainable software-trigger rate and memory use with saving enabled.
   A failure is recorded with its settings and counts before changing one factor.

Run focused tests first, then the practical non-hardware suite with
``PYTHONPATH=src pytest -p no:cov -o addopts= -m 'not hardware'``. Format changed
Python with Black, build affected Sphinx documentation and run ``git diff --check``.
The current local ``.venv`` lacks pytest and Sphinx, so prepare the declared dev
and docs environment before implementation validation.

Delivery sequence and evidence
------------------------------

Keep reviewable commits in this order: optional SDK connection and fake-SDK
tests; camera settings and ownership; software trigger and buffer lifecycle;
normal acquisition/error-path integration; documentation and hardware results.
Record any SDK-driven design change before expanding the implementation.

Continue the dated camera record in the microscope-systems repository with
exact tested Navigate commit or uncommitted state, SDK and module versions,
camera/NIC serials, firmware, configuration hashes, ROI, pixel format, exposure,
trigger count, delivered count, duration, errors and saved-file hashes. Keep
portable instructions, instrument snapshots and dated observations distinct.

Completion requires correct Single/Live/finite recording on this camera, verified
software triggering, working idle controls, responsive stop/restart, clear
failures, passing relevant automated tests and reproducible installation notes.
The remaining SDK-dependent decisions are the installed binary's ABI agreement,
exact firmware node capabilities, line-order behavior, safe concurrency/cleanup,
and measured timing. Stream close/reopen without closing the camera is an explicit
regression case: this package's release notes describe a related RoCE fix.

Sources reviewed on 2026-12-07
------------------------------

Downloaded source: `Emergent eSDK download`_. The archive identity and extraction
root are recorded in section 1. Specific local evidence under ``eSDK/``:

* ``include/EmergentCameraC.h``: C facade, frame layout, version/feature access,
  ``EVT_GetLinesReorderHandle`` and ``EVT_FrameConvert``.
* ``include/EmergentCameraAPIs.h:86,703,738,753,763``: line ordering, cleanup
  guarantees, overwrite warning and finite receive semantics.
* ``include/EmergentCamera.h:239,269``: HZ-21000 reordering and NIC stream factors.
* ``include/emergentframebase.h:38``: valid payload length.
* ``Examples/EVT_Py/EVT_Py/_eSDK_cffi/``: example binding and library resolution.
* ``Examples/EVT_Py/examples/EVT_Py_convert.py:68``: monochrome conversion.
* ``Examples/EVT_BenchmarkHS/EVT_BenchmarkHS.cpp:124,251,451``: stream/buffer
  preparation, repeated software commands and normal drain/free/close order.
* ``Examples/EVT_AcquisitionControl/EVT_AcquisitionControl.cpp:115,132,231``:
  exposure UInt32 limits/increments and alternative selector/rearm semantics.

.. _Emergent eSDK download: https://emergentvisiontec.com/software/esdk/
.. _Vendor Quick Start: https://docs.emergentvisiontec.com/software/quick-start-guide-overview
.. _SDK examples: https://docs.emergentvisiontec.com/software/example-code
.. _Pro architecture: https://docs.emergentvisiontec.com/software/esdk-pro-programmers-guide-overview
.. _Pro Camera API: https://docs.emergentvisiontec.com/software/esdk-pro-camera-class
.. _Connection API: https://docs.emergentvisiontec.com/software/camera-control-and-connection-functions
.. _Frame API: https://docs.emergentvisiontec.com/software/image-and-frame-handling-functions
.. _Error codes: https://docs.emergentvisiontec.com/software/error-codes
.. _Exposure: https://docs.emergentvisiontec.com/camera-features/exposure
.. _Short exposure mode: https://docs.emergentvisiontec.com/camera-features/shortexposuremode
.. _Image format features: https://docs.emergentvisiontec.com/camera-features/image-format-control-features
.. _HZ-21000-G product page: https://www.emergentvisiontec.com/products/zenith-hz-100gige-cameras-rdma-area-scan/hz-21000-g/
.. _Software trigger modes: https://docs.emergentvisiontec.com/cameras/trigger-modes-for-area-scan-cameras
.. _AcquisitionStart: https://docs.emergentvisiontec.com/camera-features/acquisitionstart
.. _Frame structures: https://docs.emergentvisiontec.com/software/structures

Software implementation status (2026-12-07)
-------------------------------------------

The operator authorized implementation and software tests, with physical camera
qualification deferred until SDK/driver setup is resolved. The dedicated branch
now contains the optional header-compiled C facade binding, serialized transport,
``EmergentHZ21000GCamera`` registry/schema integration, finite software-trigger
sequencing, checked conversion/copy/requeue, and cancellation before worker joins.
The primary and synchronous data paths finalize failed acquisition before GUI
stop notification. Secondary receive failures stop further submissions.

Settings changes use the existing idle transactions and shared-camera leases.
The settings-update signal join retains its drain/restart behavior: the receiver
continues servicing the one pending exposure, and its deadline bounds a missing
frame. The nonblocking cancellation hook is reserved for stopping a capture.

The user-facing guide is
``docs/source/02_user_guide/01_supported_hardware/emergent.rst``. Fake-SDK tests
cover threaded and synchronous production, settings rollback, original-error
preservation, buffer overlap/layout checks, counter wrap/gaps, row conversion,
missing frames, native statuses, shared ownership and saved TIFF values. Software
validation results and exact delivered revisions belong in the dated
microscope-systems record. The physical acceptance steps above remain pending.
