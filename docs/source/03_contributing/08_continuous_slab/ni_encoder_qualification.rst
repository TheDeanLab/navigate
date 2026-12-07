.. _ni_encoder_qualification:

NI encoder-triggered electrical qualification
=============================================

This procedure evaluates one installed National Instruments (NI) configuration
for the continuous slab mode in **navigate**. It keeps electrical measurements
separate from software tests. Passing the evidence checker does not enable the
physical sweep coordinator, qualify ASI encoder endpoints, establish camera
buffer ownership, or demonstrate sustained image-storage throughput.

The standalone runner prepares an encoder-triggered waveform. An external pulse
generator supplies test triggers under the operator's control. The runner does
not move an ASI stage or configure a camera or laser. Its execution record is not
electrical qualification evidence.

Current local availability
--------------------------

On 2026-11-28 the development checkout used macOS arm64 with the ``nidaqmx``
Python package version 1.7.0. A read-only driver-version query reported
``DaqNotSupportedError`` for ``darwin``. No native DAQ task was created. Software
tests and evidence checks can run here; electrical measurements require a host
with a supported NI-DAQmx runtime and the actual installed devices.

The supplied quote lists a PXIe-1083 chassis, PXIe-6363, PXIe-6612, PXIe-6738,
SCB-68A connector blocks, and cables. A quote is not an installed inventory.
Record the actual device names, serial numbers, slots, driver version, cables,
connectors, and terminal assignments before measuring them.

Prepare the bench configuration
-------------------------------

Close **navigate** and other applications using the selected NI devices before
standalone execution. The in-application factory requires dedicated waveform,
counter, and inhibit devices: it rejects devices with independently configured
laser, shutter, stage, galvo, or focus ownership. Production resource handoff is
not part of this bench procedure.

1. Start with test loads and observation instruments connected to the intended
   output terminals. Record the wiring diagram and the independently controlled
   illumination inhibit. Choose the intended active and inactive levels.
2. Record every analog channel, voltage range, channel order, sample rate, frame
   length, camera pulse, illumination pulse, counter, trigger edge, input filter,
   and route. Include the exact waveform data or its SHA-256 hash.
3. Verify NI task routing and read back the configured timing and regeneration
   settings. Reserve enough analog, digital, counter, and trigger resources.
   Ordinary regeneration can still transfer samples from host memory. Onboard
   regeneration requires the complete waveform to fit the relevant FIFO, the
   device's first-in-first-out sample memory.
4. Declare acceptance limits before collecting evidence. Include the shortest
   permitted source interval, full waveform duration, positive rearm margin,
   launch delay, camera delay and skew, camera pulse-width bounds, analog error,
   illumination-off voltage, shutdown latency, and dark observation duration.
   These values depend on the configured device and camera mode; the checker
   supplies no camera-rate or laser-off defaults.
5. Use one capture clock for the observed signals, or document and apply a
   measured clock alignment. Record the uncertainty of every timestamp. Capture
   before the first source edge and after the last output has returned inactive.

Observe the raw source, an actual accepted analog-output launch, the physical
camera-trigger output, and the camera's exposure output where available. An
independent counter triggered from the raw source is not evidence that the
analog-output task accepted that event. Observe illumination and analog waveform
shape as well. Keep instrument identity, calibration, thresholds, sample rate,
measurement uncertainty, and probe assignments with the raw attachments.

The proposed NI path uses a single analog-output acceptance engine and clocks
the digital waveform from the analog sample clock. This reduces the opportunity
for camera and illumination tasks to accept different source events. The actual
wiring, first-sample alignment, and last-frame behavior still require measurement.

Run the standalone waveform
---------------------------

Create ``program.json`` using the explicit versioned ``EncoderProgram`` schema
in ``src/navigate/model/devices/daq/encoder_program.py``. Validate without
opening output tasks first::

   PYTHONPATH=src python -m navigate.tools.ni_encoder_bench run program.json --output new-run-dir --timeout 30 --poll-interval 0.01

Run these commands from the repository root in the Navigate Python environment.
The examples use a POSIX shell. In Windows PowerShell, first set
``$env:PYTHONPATH = "src"``, then run each command starting at ``python`` without
the leading ``PYTHONPATH=src`` assignment.

The command requires ``--enable-outputs`` to operate physical outputs::

   PYTHONPATH=src python -m navigate.tools.ni_encoder_bench run program.json --output new-run-dir --timeout 30 --poll-interval 0.01 --wiring-revision bench-v1 --enable-outputs

Use a new output directory for each attempt. Connect and control the external
pulse generator independently. The resulting ``execution.json`` records software
execution and observed counters; it does not establish waveform fidelity,
electrical event correspondence, or illumination behavior after a host failure.
Do not relabel simulated execution as a hardware measurement.

The ``frame_launches`` counter observes the physical terminal assigned to that
role in the program. Its name does not establish that the signal is an analog
waveform start. Record that wiring explicitly and separately capture actual
analog-output launches and waveform shapes for qualification.

If cleanup cannot be confirmed, keep the independent physical inhibit engaged
and do not start another run. The Python runner raises ``BenchCleanupError``
while retaining the executor; retain that exception and use ``retry_cleanup()``
to retry release after the problem is corrected. In an interactive terminal the
command-line runner offers a cleanup retry. Exiting that prompt leaves cleanup
unconfirmed in the execution record; a report file cannot establish that the
physical outputs are safe.

A native task-clear exception is a different case: the NI wrapper discards its
handle even when the clear fails, and a later close may be a no-op. Such a session
reports ``requires_external_recovery`` and retains unresolved ownership. The
runner does not offer that no-op as recovery. Keep the independent inhibit
engaged and resolve the driver/device state externally before starting another
process or run. No automatic device reset or private-handle reconstruction is
performed. Failed safe-value writes can still be retried when task release is
otherwise confirmed.

Required captures
-----------------

Collect the following four named cases for the exact configuration being tested:

``normal``
   Run at the proposed minimum source interval, or faster while respecting the
   full waveform plus rearm margin. Observe at least ``minimum_event_count``
   source edges. The default is 1,000; increase it to cover representative slab
   lengths. Every source edge must produce exactly one complete waveform and
   camera trigger.

``early``
   Deliberately place one or more source edges inside an active waveform. Finish
   with a well-separated edge. Verify that rejected source edges produce neither
   a camera trigger nor a new waveform. Match accepted event identities across
   outputs; equal totals can conceal different rejected edges.

``first_last``
   Capture the beginning and end of a sweep. Repeat with one frame, two frames,
   and representative longer sweeps. Test an additional source edge after the
   expected endpoint. Verify complete first and final waveforms, final inactive
   outputs, and no unintended camera pulse or illumination after the endpoint.
   Supply explicit ``endpoint_runs`` for both one and two planned frames. Each
   includes source, full analog-output launch, camera-trigger, and illumination
   gate traces. Inject an extra source edge after waveform completion and rearm.
   The AO trace must show that extra edge was accepted while still armed. The
   finite digital output must produce camera and illumination pulses for only
   the planned frames. Observe through the last extra AO waveform and dark hold.
   Keep longer runs as supporting attachments.

   Use the runner's ``--probe-extra-input`` option for this deliberate endpoint
   test. It keeps the executor armed after the finite digital budget until an
   extra input, fault, or deadline is observed. For example::

      PYTHONPATH=src python -m navigate.tools.ni_encoder_bench run program.json --output endpoint-probe --timeout 30 --poll-interval 0.01 --wiring-revision bench-v1 --enable-outputs --probe-extra-input

   The probe remains an invalid acquisition with ``execution_complete: false``.
   Extra source/AO events are not permitted in normal scans. A passing endpoint
   containment result only establishes that the finite digital budget prevented
   additional camera or illumination pulses. Closing AO before injecting the
   extra edge does not demonstrate that containment.

``host_load``
   Repeat the sustained minimum-interval run with representative CPU, memory,
   storage, and bus activity. Attach the load settings and measurements. Confirm
   one waveform upload per task and no software restart between frames. A slow
   or short run cannot qualify the requested rate.

For endpoint containment, probe the physical NI camera and illumination digital
outputs upstream of the independent inhibit. Downstream-only darkness could be
caused by host-driven inhibition and would not establish that the finite digital
sample budget blocked extra pulses. Fault-gate captures separately observe the
downstream inhibition behavior.

For every case, compare waveform samples or a sufficiently resolved analog
capture against the intended waveform. Report the worst error including
instrument uncertainty. Record camera pulse width and launch-to-camera skew.
Allow for camera exposure acceptance separately from trigger delivery.

Finite retriggerable generation ignores source events received while busy. A
task can remain armed between frames, so its software ``done`` state is not a
per-sweep completion witness. Determine completion from observed launches, full
waveform-tail completion, and inhibition of further source events.

Fault and illumination tests
----------------------------

Capture these required fault cases: ``cancel``, ``host_hang``, ``process_exit``,
``clock_loss``, ``link_loss``, and ``power_loss``. Inject each with illumination
active, observe the physical inhibit and downstream illumination output, and retain the signal
through the declared shutdown deadline and dark hold period. Repeat cancellation
before the first frame, during illumination, during return/rearm, and after the
last frame; attach all captures to the ``cancel`` case. Additional named fault
cases can be added to ``required_faults``.

Document how each fault is injected. A normal software stop does not substitute
for a hung or terminated process. A clock stopped on an illuminated sample can
leave an output high. A zero-valued final sample only protects paths that reach
that sample. The NI-6738 watchdog description covers digital/PFI safe states;
do not assume that it drives an analog laser command to zero. Separately test
link and power behavior for the deployed host/chassis arrangement.

The fault evidence records all measured illumination-high intervals, including
the interval active at fault injection, and a worst-case off-voltage bound over
the entire dark observation window. Returning to an active state after the stop
deadline fails the check. An empty interval list, truncated capture, or single
dark endpoint sample is not proof of a successful shutdown. Ultimately verify
optical darkness with a suitable detector as well as the electrical inhibit.

Counter and capture integrity
-----------------------------

The PXIe-6612 has 32-bit counters. Preserve counter widths, reset baselines, and
capture-clock information. Supply unwrapped event timestamps only when the
observed gaps make rollover unambiguous. A 100 MHz 32-bit timestamp wraps in
about 42.95 seconds; this is different from a counter counting camera events.
Ambiguous rollover, counter reset, missing edges, or capture-buffer overflow
must be reported, not repaired by renumbering surviving events.

Prepare the evidence files
--------------------------

The checker accepts a compact, instrument-independent summary. It does not parse
oscilloscope formats or independently prove that a named file was measured on
hardware. A reviewer must verify the extraction and the physical meaning of each
observed signal. Hashes detect changed attachments; they do not authenticate the
instrument, operator, or waveform interpretation.

Create a JSON configuration manifest containing the complete installed setup
and waveform identities. Compute ``configuration_digest(manifest)`` from
``navigate.model.devices.daq.encoder_qualification``. Put that same digest in
both the requirements and evidence. A waveform, wiring, device, channel order,
timing, driver, or other relevant configuration change requires new evidence.
Do not hash only a program while omitting the installed hardware and wiring.

``requirements.json`` is the output of
``QualificationRequirements(...).to_dict()``. It contains these fields:

* ``schema_version``: explicitly ``1``.
* ``configuration_digest``: lowercase SHA-256 hexadecimal text.
* ``minimum_source_interval_ns``, ``waveform_duration_ns``, ``rearm_margin_ns``.
* ``max_launch_delay_ns``, ``camera_delay_ns``, ``max_camera_skew_ns``.
* ``camera_pulse_width_ns``: inclusive lower and upper bounds.
* ``max_exposure_delay_ns``.
* ``max_analog_error_v`` and ``off_voltage_limit_v``.
* ``max_stop_latency_ns`` and ``off_observation_ns``.
* ``illumination_terminals``: every programmed physical illumination output;
  check this list against the program and wiring manifest.
* ``minimum_event_count`` and ``required_faults``.

The evidence object contains ``schema_version``, ``configuration_digest``,
``measurement_origin``, ``route_readbacks_match``, ``onboard_only_readback``,
``cases``, ``faults``, and ``artifacts``. Use ``measurement_origin: "hardware"``
only for actual measurements. Both ``"synthetic"`` and ``"unverified"`` produce
incomplete outcomes even if the supplied numbers match every limit.

Each artifact entry has ``artifact_id`` and ``sha256``. Use simple filenames
such as ``normal-scope.csv``; put those unchanged files in the capture directory.
The command-line runner rejects paths and traversal names. Each case's
``artifact_ids`` must list its raw capture and supporting configuration/load
records. Hash those exact bytes; converting a capture afterward changes its hash.

Each event trace has ``terminal``, ``clock_id``, ``event_ids``, ``times_ns``,
``widths_ns``, and ``uncertainty_ns``. An illustrative trace shape is::

   {
     "terminal": "scope-channel-2 / physical-camera-trigger",
     "clock_id": "scope-acquisition-17",
     "event_ids": [0, 2, 3],
     "times_ns": [10010, 30010, 50010],
     "widths_ns": [1000, 1000, 1000],
     "uncertainty_ns": 5
   }

These illustrative values are not approved timing settings. Event IDs refer to
the raw source sequence; omitted event 1 remains omitted. The checker also tests
timestamp correspondence, so copying the same IDs into unrelated signals does
not establish a match. Nonaligned clocks and overlapping matching windows are
incomplete evidence.

Each ``first_last.endpoint_runs`` record has ``planned_frames`` (one or two),
``source``, ``launches``, ``camera_triggers``, ``observation_end_ns``,
``artifact_ids``, ``first_waveform_complete``, ``last_waveform_complete``,
``analog_max_error_v``, ``final_off_voltage_v``, ``illumination_gates``, and the
capture flags. Each illumination gate is an ``EventTrace`` containing rising
edges and measured high widths. Include exactly every declared illumination
terminal; all camera and gate pulses must fit inside their planned AO waveform.
Source and AO traces include deliberately extra input events. Camera and gate
traces include the complete observation but contain only the planned prefix.
A false ``extra_output_after_end`` summary flag cannot replace positive evidence
that extra input reached still-armed AO without escaping the digital budget.
For endpoint records, ``last_waveform_complete`` includes the final extra AO
burst. The analog capture must show that burst reached every programmed camera
and illumination pulse position and completed. The runner aborts when it observes
excess input, so a capture that shows the extra burst truncated by that abort
cannot qualify containment; repeat the measurement with a complete observed
burst. A launch edge alone is insufficient.

An electrical case includes ``source``, ``launches``, ``camera_triggers``, and
optional ``camera_exposures`` traces; ``analog_max_error_v``;
``first_waveform_complete``; ``last_waveform_complete``;
``final_off_voltage_v``; ``extra_output_after_end``; ``waveform_uploads``;
``software_restarts``; ``host_load_observed``; and the capture flags
``capture_complete``, ``overflow``, and ``ambiguous``. Unknown measurements must
remain ``null``. Missing exposures leave camera acceptance incomplete while
allowing a separate DAQ-only result.

A fault capture includes ``name``, ``artifact_ids``, ``fault_time_ns``,
``observed_start_ns``, ``observed_end_ns``, ``illumination_intervals_ns`` as
start/end pairs, ``off_voltage_v``, and the same capture flags. Report
conservative timing bounds that include instrument uncertainty.

Run the evidence checker
------------------------

With the reviewed JSON files and raw attachments in place::

   PYTHONPATH=src python -m navigate.tools.ni_encoder_bench check requirements.json evidence.json --artifacts capture-directory --output report.json

The report contains three separate scopes:

``daq_electrical``
   Routes, onboard-memory readback, source/accepted-event correspondence,
   sustained timing, pulse width/skew, waveform fidelity, first/last behavior,
   final off state, and absence of per-frame uploads or software restarts.

``camera_acceptance``
   Independent camera exposure events match accepted camera triggers. This does
   not prove that every image was transferred or written; the acquisition ledger
   must independently reconcile those later stages.

``illumination_fault_gate``
   Every required fault has a complete observation demonstrating the declared
   shutdown deadline and dark hold period.

Each scope is ``passed``, ``failed``, or ``incomplete``. Missing attachments,
unknown measurements, ambiguous timing, and capture overflow cannot pass. A
failed result identifies a measured disagreement or changed artifact. Keep the
report, requirements, configuration manifest, raw attachments, and extraction
notes together. No result is consumed as a physical acquisition-enable token.

References
----------

* `NI 6738/6739 user manual <https://docs-be.ni.com/bundle/ni-6738-6739-features/raw/resource/enus/375140b.pdf>`_:
  analog retriggering, digital sample-clock routing, FIFO regeneration, and
  digital watchdog behavior.
* `NI analog-output regeneration modes <https://knowledge.ni.com/KnowledgeArticleDetails?id=kA00Z0000019P1kSAE>`_:
  host-buffer regeneration compared with onboard FIFO regeneration.
* `NI 6612 specifications <https://docs-be.ni.com/bundle/ni-6612-specs/raw/resource/enus/374074b.pdf>`_:
  counter widths, timebases, routing, pulse widths, and capture-buffer limits.

This standalone engineering procedure intentionally remains outside the
published Sphinx table of contents until the hardware mode is qualified.
