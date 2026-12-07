.. _yooka_slab_qualification:

Continuous Slab: Yooka 21F qualification
========================================

Physical testing is postponed. **navigate** currently supplies an optional
Yooka camera adapter, installed-setting checks, deterministic transport/camera
tests and throughput accounting. These do not qualify a physical slab backend
or establish a sustainable frame rate. The earlier ASI, NI, Quest and native
raster acceptance gates remain separate.

Evidence used for implementation
--------------------------------

The Yooka Camera User Manual v5.0.0 (23 June 2026) defines the camera feature
names, trigger banks, global-shutter modes, centered vertical ROI, state machine
and pixel formats. Its authoritative pixel-format tables use ``Mono10p`` and
``Mono12p``; older test-pattern captions using ``Packed`` are not aliases.

The vendor-supplied FocalPoint SDK 5.0.0 Python bindings and source were inspected
without installing or executing its binaries. Its acquisition construction uses
one producer stream; consumer-side two-card image assembly was not established.
The initial adapter uses the documented Harvesters 1.4.3 synchronous GenTL
interface, retains each fetched buffer until copying, records incomplete-buffer
callbacks, and independently checks stream shutdown. See the primary
`Harvesters source <https://github.com/genicam/harvesters/blob/1.4.3/src/harvesters/core.py>`_
and `Harvesters documentation <https://harvesters.readthedocs.io/en/latest/>`_.

Vendor SDK archives, firmware and confidential release notes are not included
in the repository. Record the installed versions when commissioning; package
versions inspected during development are not an installed-hardware inventory.

Complete-image and timing contract
----------------------------------

The initial capture path accepts one complete logical stream, one image
component, unpacked monochrome data and exact payload/shape/offset agreement.
It rejects multipart, partial, padded and packed images. Determine whether the
installed dual-Apollo producer exposes this contract before enabling acquisition.
Do not identify half-frames as separate camera views.

Capture uses bounded producer buffers in Continuous mode. The wrapper waits for
the camera's Active state before returning from initialization. Legacy channels
must share one exposure set while idle. Stop confirms producer DMA has stopped
before SDK buffer cleanup and verifies the camera returns to Idle. Cleanup
failure retains the shared connection; an alias cannot silently reopen it.

The slab readiness report reads the installed camera and transport. It checks
full-chip 5120 by 4096 geometry, 1x1 binning, actual pixel/payload format, timed
exposure, external rising FrameStart triggering, and independently confirmed
AcquisitionStart triggering disabled. Reading the second bank temporarily
changes only the selector and restores it. A restoration failure blocks further
work. A settings fingerprint includes both banks and the producer payload source.

The live ``AcquisitionFrameRate`` maximum is used only as a software ceiling.
``external_trigger_min_interval_ns`` remains unknown. A camera model, global
shutter, internal-rate ceiling or successful start command cannot establish
external trigger acceptance, exposure overlap or first/last-frame correspondence.

Throughput and buffer accounting
--------------------------------

``YookaThroughputBudget`` in ``navigate.tools.yooka_throughput`` separates wire
packing, host pixels and stored pixels. Rates use exact rational arithmetic.
Frame/padding sizes, period, number of cameras, independent ring/pool capacities
and selected memory limit are explicit inputs. Writer entries retain owned-pool
leases rather than allocating a second pool. Reported ring, owned-pool and writer
headroom are separate bounds and cannot be added to claim combined stall time.

For illustration, full-chip Mono8 at a requested 1000 frames/s is
20,971,520,000 image bytes/s per camera before transport/filesystem overhead.
One stable copy alone requires reading and writing that payload; camera DMA,
writers, display and processing add further traffic. This calculation is not a
supported acquisition rate. Unpacked Mono10/Mono12 transfer and store 16 bits
per pixel even though only 10 or 12 bits are meaningful. The budget calculator
also describes packed ``p`` formats, but the initial capture adapter does not
accept them.

Readiness budgets account for the producer ring and owned pool. If an application
also supplies a separate legacy image ring while using receipts, add its memory
and any writer/display/processing workspaces to the host budget. The camera
wrapper separately checks its supplied application ring plus SDK allocations.
Neither check represents total process or system memory consumption.

``YookaThroughputEvidence`` holds bounded per-stream accounting with capture and
storage observation windows, expected/encoder/launch/camera/received/written
counts, loss flags, buffer high-water marks, checkpoint and cleanup results.
``evaluate_yooka_throughput`` binds evidence to the selected budget fingerprint
and checks rate requirements. The separate readiness report fingerprints the
installed camera settings and transport identity.
Unknown counters remain unknown. Even a passing physical-labelled record has
``physical_ready: false``: this numerical check does not inspect oscilloscope
traces, verify pixel content, or certify the full instrument.

Required acceptance on the acquisition computer
-----------------------------------------------

1. Record camera identity, firmware, both Apollo cards/slots/links, producer and
   driver versions, Python consumer/runtime versions, cabling, cooling and the
   complete logical-stream topology. Confirm failures of either link/card are
   observable rather than producing plausible partial images.
2. Start with vendor test patterns at a modest rate. Verify every pixel across
   link boundaries, dimensions, offsets, bit alignment, endian handling and
   pattern progression for each accepted format. Compare against the vendor
   application without running competing consumers simultaneously.
3. Measure accepted triggers, exposure timing, minimum external period, overlap,
   readiness and endpoint behavior using the actual NI routes and pulse widths.
   Inject early/busy triggers and verify independent counters expose rejection.
4. Exercise one short calibrated sweep, then multiple slow rows, heights and
   camera groups. Compare saved identities/counts with independent launch and
   encoder evidence. A frame's ordinal alone does not establish its trigger.
5. Measure sustained rates using the actual writer/storage path and format.
   Record capture time, final storage drain time, allocation high-water marks,
   CPU/memory bandwidth and all independent loss counters. Exceed buffer/queue
   capacity deliberately and verify failed data remain incomplete and owned
   buffers cannot be reused prematurely.
6. Exercise cancellation, dropped/duplicate frames, incomplete transport buffers,
   missing final frames, link loss, writer stalls and failed cleanup. Confirm
   illumination stops, data drain is explicit and retries use new attempt IDs.
7. Compare moving beads with a stationary reference and inspect slow-row,
   height and multiview overlaps. Global shutter removes rolling-row skew but
   does not remove motion blur during an exposure. Bind the measured illumination
   window and placement to reconstruction calibration.

Keep the raw captures, reports and failed attempts with the instrument's
qualification record. Software unit tests and a saved throughput report must
never be used as substitutes for these measurements.
