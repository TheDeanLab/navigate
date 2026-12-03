.. _ni_cyclic_qualification:

NI cyclic execution and encoder monitoring
==========================================

The cyclic backend in **navigate** accepts one scan-start pulse and generates a
fixed number of complete analog and digital waveform cycles. One frame is loaded
once and repeated from onboard memory. Digital camera and illumination outputs
use the analog-output sample clock. Both tasks have finite sample budgets;
neither a software callback nor the stage endpoint stops each frame.

This is an opt-in engineering backend. The physical slab coordinator remains
disabled until its electrical, stage-endpoint, camera-copy, and resource-handoff
requirements are qualified. A successful execution report is not permission to
enable microscope acquisition.

What the encoder monitor establishes
------------------------------------

The encoder pulse train is observed independently of output timing. A dedicated
buffered counter counts its local 20 MHz timebase and records that cumulative
count on each encoder edge. Its hardware arm trigger is wired to the same
scan-start event as the output task. Independent counters also observe raw
encoder events, physical frame-launch feedback, and optionally camera exposure
feedback. The expected number of encoder events may differ from the number of
camera frames.

The recorded ticks are elapsed counts from the monitor's recognized arm trigger.
They are not a measurement of the first analog sample's absolute time. The
configuration must explicitly declare the expected first encoder edge, interval,
phase tolerance, and interval tolerance. Measure arm recognition, output start,
input synchronization, and timebase error before choosing those limits.

Monitoring rejects missing or extra events, duplicate or regressing timestamps,
interval disagreement, accumulated phase drift, incomplete buffer draining, and
driver errors. Matching totals cannot hide a changing interval. A valid timing
report requires finalization with matching independent counts and a bounded
elapsed arm lifetime. A partial poll remains incomplete.

At completion the timestamp task is stopped before its final bounded drain. It
is explicitly committed and has read auto-start disabled, preserving unread
samples without restarting capture. An edge arriving during stop must be drained
and reconciled. A stop or stopped-buffer read failure invalidates the attempt.
The monitored epoch ends at confirmed timestamp-task stop; later specimen motion
is outside that captured interval.

This monitor does not observe quadrature direction, absolute stage position, or
image delivery. A pulse train consistent with the requested timing does not prove
the stage moved in the correct direction. Do not convert a valid timing report
into calibrated image coordinates without the separate stage and geometry
qualification.

Limits and resource ownership
-----------------------------

* The first physical implementation uses one PXIe-6363 or PXIe-6738 output
  engine, with active-high camera and illumination patterns on that device's
  waveform digital port. Cross-board analog synchronization is not implemented.
* The timestamp monitor uses a supported counter device and its local
  ``20MHzTimebase``. Unsupported routes, unavailable properties, coerced timing,
  or changed readbacks fail explicitly. The configured sample-clock rate for the
  monitor is an expected encoder rate limit, not a measured encoder frequency.
* At a nominal 20 MHz, a 32-bit counter wraps after 214.7483648 seconds. The
  implementation conservatively limits the complete arm lifetime to less than
  half that range, including waiting for start and draining. This excludes a
  hidden full wrap and leaves margin for oscillator error. Split longer sweeps
  before arming; do not reset timestamps silently.
* Input buffering and each host read are bounded. Counter data may transfer to
  host memory; this is independent of the onboard-only output regeneration.
  Select capacity and polling cadence for the highest encoder rate and host
  load. Buffer overflow or a late host cannot produce a valid result.
* The application factory shares the phase-5 exclusive ownership rules. Encoder
  and cyclic sessions cannot coexist, and independently configured NI outputs
  cannot share the requested devices until their handoff is qualified.
* Failed native task release retains unresolved ownership. NI may discard its
  Python handle even when native release fails; a subsequent no-op close is not
  recovery. Keep the independent physical inhibit engaged and resolve the driver
  state externally before another run.

Use the wiring and fault-inhibition requirements in
``docs/source/03_contributing/08_continuous_slab/ni_encoder_qualification.rst`` as the common bench baseline. This development
Mac cannot operate the native NI-DAQmx runtime; no physical qualification has
been performed here. The quoted NI equipment is not an installed inventory.

Run one standalone attempt
--------------------------

Close **navigate** and other owners of the selected NI devices. Begin with test
loads and observation instruments. Wire the independent inhibit, scan-start
fanout, encoder input, and feedback inputs explicitly. Confirm that the intended
inhibit level blocks illumination before using actual illumination hardware.

Create ``cyclic-program.json`` from the versioned ``CyclicProgram`` schema in
``src/navigate/model/devices/daq/cyclic_program.py``. Include the complete waveform,
camera minimum interval, frame count, monitor routes, expected encoder count and
timing, tolerances, and maximum arm lifetime. Preserve the exact wiring revision.

From the repository root in the Navigate Python environment, validate without
opening hardware::

   PYTHONPATH=src python -m navigate.tools.ni_cyclic_bench cyclic-program.json --output new-cyclic-run

Explicitly enable physical bench execution::

   PYTHONPATH=src python -m navigate.tools.ni_cyclic_bench cyclic-program.json --output new-cyclic-run --wiring-revision bench-v1 --enable-outputs

In Windows PowerShell, first set ``$env:PYTHONPATH = "src"``, then start each
command at ``python`` without the leading ``PYTHONPATH=src`` assignment.

Wait for ``ARMED`` before supplying the single start pulse and the encoder train.
The pulse source is controlled independently; this tool does not move an ASI
stage or configure a camera or laser. Use a new output directory for every run.
Optional ``--timeout`` and ``--poll-interval`` settings control host waiting and
monitoring only. The deadline includes waiting for start and must fit the declared
maximum arm lifetime. NI native stop and clear operations have no Python timeout;
the host deadline does not establish bounded physical shutdown.

The saved ``program.json`` and ``execution.json`` bind the run to the waveform,
wiring revision, installed device identities, and task readbacks. The final
status includes counters, generated sample totals, monitoring quality, raw ticks,
the observed ``arm_elapsed_ns`` and final ``drained`` evidence, and cleanup
status. Successful execution requires both finite output tasks to
finish their exact budgets and all configured feedback and timing evidence to
agree. Camera feedback may arrive after digital generation finishes.

Cancelled and failed attempts retain their artifacts. Unresolved cleanup raises
``BenchCleanupError`` and retains the same executor. Interactive cleanup retries
cannot change a failed run into a successful one. Native handle loss requires
external recovery; no automatic device reset is attempted. Every execution report
retains ``electrically_qualified: false``.

Required physical measurements
------------------------------

1. **Start alignment and clock accuracy.** Capture the physical start input,
   first analog sample or a recognizable analog marker, camera output, and
   encoder edges on one measurement clock. Measure the monitor's recognized arm
   offset, tick-rate error, output-start delay, and their variation. Declare
   tolerances before the acceptance run, including measurement uncertainty.
2. **Finite endpoints.** Run one cycle, two cycles, and a representative full
   sweep. Verify exactly the requested number of complete waveforms and camera
   and illumination pulses, followed by the declared safe terminal values. Inject
   additional start edges during output and after completion; no additional cycle
   or timestamp epoch may begin without an explicit new session.
3. **Motion monitoring.** Supply a nominal encoder train, then separately omit an
   edge, add an edge, change the first-edge phase, vary intervals, and accumulate
   small interval errors into excessive phase drift. Confirm failures are
   retained even if later edges return to the expected schedule. Repeat with an
   encoder count different from the frame count.
4. **Readout and storage independence.** Observe camera exposure feedback at the
   intended full-frame mode and exposure settings. Camera acceptance is separate
   from transfer and storage; reconcile those through the frame ledger and writer
   before using a specimen. Verify camera-trigger widths and pulse phase within
   each cycle.
5. **Host load and buffer limits.** Run under representative CPU, memory, bus, and
   storage load. Observe one waveform upload and one task start, while draining
   encoder timestamps. Deliberately exceed buffer capacity and the arm deadline;
   the result must fail rather than silently lose or wrap observations.
6. **Fault inhibition.** Reuse the phase-5 cancellation, host-hang, process-exit,
   clock-loss, link-loss, and power-loss captures. Measure independent physical
   inhibition and dark hold. Successful software cleanup is not proof of physical
   darkness after a stalled clock or host failure.

Archive raw instrument captures, instrument settings and calibration, wiring,
program and execution manifests, extraction notes, measurement uncertainty, and
reviewed results. The phase-5 encoder evidence checker expects a retriggered
source-to-waveform correspondence; do not feed cyclic observations into it or
reuse its qualification result for this timing mode. There is no automatic
physical enable token in the cyclic execution report.

References
----------

* `NI X Series User Manual <https://download.ni.com/support/manuals/370784k.pdf>`_:
  buffered edge counting, hardware arm triggers, input synchronization, and
  counter sample clocks.
* `NI 6612 User Manual <https://download.ni.com/support/manuals/374008b.pdf>`_:
  buffered counter inputs and the local 20 MHz counter source.
* `NI 6612 Specifications <https://download.ni.com/support/manuals/374074b.pdf>`_:
  counter width, timebases, and electrical limits.
* `NI Python stream readers <https://nidaqmx-python.readthedocs.io/en/stable/stream_readers.html>`_:
  bounded unsigned counter reads.
* `NI-DAQmx task start and stopped-buffer reads <https://www.ni.com/docs/en-US/bundle/ni-daqmx/page/startfunction.html>`_:
  explicitly committed tasks with read auto-start disabled retain readable
  samples after stopping.

This standalone procedure stays outside the published Sphinx table of contents
until the physical mode is qualified.
