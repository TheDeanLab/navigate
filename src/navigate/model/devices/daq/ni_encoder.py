# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Opt-in, arm-once NI encoder waveform execution for electrical bench tests.

Only AO accepts external triggers. A finite DO task consumes the AO sample clock
and regenerates one camera/illumination pattern from its FIFO. Independent input
counters observe wired signals; software sample counters are diagnostic only.
Neither this executor nor a successful mock run qualifies the physical wiring.

NI 6738/6739 manual, sections Retriggerable Analog Output and DO Sample Clock:
https://docs-be.ni.com/bundle/ni-6738-6739-features/raw/resource/enus/375140b.pdf
FIFO and regeneration properties: https://nidaqmx-python.readthedocs.io/en/stable/
"""

# Vendor/API failures must not skip independent cleanup of other live tasks.
# ruff: noqa: BLE001

from __future__ import annotations

import importlib
from dataclasses import asdict, dataclass
from math import ceil, isclose, isfinite
from numbers import Integral, Real
from threading import RLock
from typing import Any, Callable

import numpy as np

from navigate.model.devices.daq.encoder_program import (
    EncoderProgram,
    canonical_resource,
)


class NIEncoderError(RuntimeError):
    """A preparation, execution, or cleanup guarantee could not be established."""


@dataclass(frozen=True)
class NIEncoderDevice:
    """Identity reported by an output, counter, or inhibit device."""

    device: str
    product_type: str
    serial_number: int


@dataclass(frozen=True)
class NIEncoderHardware:
    """Readbacks for this task configuration, not an electrical qualification."""

    device: str
    product_type: str
    serial_number: int
    driver_version: tuple[int, int, int]
    sample_rate_hz: float
    samples_per_frame: int
    ao_fifo_samples_per_channel: int
    do_fifo_samples_per_channel: int
    ao_max_rate_hz: float
    do_max_rate_hz: float
    devices: tuple[NIEncoderDevice, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return serializable configuration readbacks."""
        return asdict(self)


@dataclass(frozen=True)
class NIEncoderStatus:
    """Observed counts and task state retained after cleanup.

    outputs_inhibited means that the driver accepted the configured static
    inhibit level. It is not an independent electrical readback. Generated
    sample counts do not establish accepted trigger IDs or camera exposures.
    """

    state: str
    position_events: int | None = None
    frame_launches: int | None = None
    camera_exposures: int | None = None
    ao_samples_generated: int | None = None
    do_samples_generated: int | None = None
    do_done: bool = False
    outputs_inhibited: bool = False
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable observation without deriving missing counts."""
        return asdict(self)


def _positive(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, Real)
        or not isfinite(value)
        or value <= 0
    ):
        raise NIEncoderError(f"Invalid {name} readback: {value!r}")
    return float(value)


def _count(value: object, name: str, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise NIEncoderError(f"Invalid {name} counter: {value!r}")
    result = int(value)
    if result < 0 or (maximum is not None and result > maximum):
        raise NIEncoderError(f"Invalid {name} counter: {value!r}")
    return result


def _edge_count(value: object, name: str) -> int:
    """Validate a uint32 count returned through DAQmx's generic float reader.

    Every uint32 value is exactly representable as a double. Reject fractional,
    nonfinite and out-of-range values before conversion; never round a count.
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, Real)
        or not isfinite(value)
        or not 0 <= value <= 2**32 - 1
        or value != int(value)
    ):
        raise NIEncoderError(f"Invalid {name} counter: {value!r}")
    return int(value)


class NIEncoderExecutor:
    """Prepare one immutable program, arm once, and clean up independently.

    Parameters
    ----------
    program : EncoderProgram
        A fully validated waveform and explicit physical routing specification.
    driver : module, optional
        Module-like NI API, injectable for tests. By default nidaqmx is imported
        lazily in prepare; importing this module never loads a native driver.
    release_owner : callable, optional
        Release the caller's exclusive resource lease only after safe cleanup.
        Failed safe writes can be retried. A task-clear exception retains the
        lease permanently because the SDK may discard the task's native handle.
    """

    def __init__(
        self,
        program: EncoderProgram,
        *,
        driver: Any = None,
        release_owner: Callable[[], None] | None = None,
    ) -> None:
        self._validate_program(program)
        if release_owner is not None and not callable(release_owner):
            raise TypeError("release_owner must be callable")
        self.program = program
        self.driver = driver
        self.hardware: NIEncoderHardware | None = None
        self._release_owner = release_owner
        self._released = False
        self._lock = RLock()
        self._state = "new"
        self._tasks: dict[str, Any] = {}
        self._started: set[str] = set()
        self._static_configured: set[str] = set()
        self._unconfirmed_closes: set[str] = set()
        self._errors: list[str] = []
        self._counts: dict[str, int] = {}
        self._samples: dict[str, int] = {}
        self._do_done = False
        self._inhibited = False
        self._hardware_attempted = False
        self._needs_safe_ao = self._needs_safe_do = False
        self._armed = False
        self._finished = False
        self._device: Any = None
        self._system: Any = None
        self._identities: dict[str, NIEncoderDevice] = {}
        self._counter_channels: dict[str, Any] = {}
        self._expected_devices: dict[str, tuple[str, int]] | None = None
        self._quadrature = None
        if getattr(program, "quadrature_source", None) is not None:
            from navigate.model.devices.daq.ni_quadrature import NIQuadratureSource

            self._quadrature = NIQuadratureSource(self)

    def quadrature_evidence(self) -> dict[str, Any] | None:
        """Return hardware-latched source positions, including after cleanup."""
        with self._lock:
            return self._quadrature.evidence() if self._quadrature else None

    @property
    def state(self) -> str:
        """Return the executor lifecycle state without contacting hardware."""
        with self._lock:
            return self._state

    @property
    def requires_external_recovery(self) -> bool:
        """Report a task-clear failure that this executor cannot safely recover."""
        with self._lock:
            return bool(self._unconfirmed_closes)

    def _error(self, operation: str, error: object) -> None:
        message = f"{operation}: {error}"
        if message not in self._errors and len(self._errors) < 64:
            self._errors.append(message)
        self._state = "faulted"

    def _snapshot(self) -> NIEncoderStatus:
        return NIEncoderStatus(
            self._state,
            self._counts.get("position"),
            self._counts.get("frame_launch"),
            self._counts.get("camera_exposure"),
            self._samples.get("ao"),
            self._samples.get("do"),
            self._do_done,
            self._inhibited,
            tuple(self._errors),
        )

    def _require(self, state: str) -> None:
        if self._state != state or self._errors:
            raise NIEncoderError(
                f"Operation requires {state}; executor is {self._state}"
            )

    def _validate_program(self, program: object) -> None:
        if not isinstance(program, EncoderProgram):
            raise TypeError("Expected EncoderProgram")

    def _trigger_terminal(self) -> str:
        return self.program.encoder_terminal

    def _ao_sample_budget(self) -> int:
        return self.program.samples_per_frame

    def _ao_retriggerable(self) -> bool:
        return True

    def _input_task_roles(self) -> tuple[str, ...]:
        return tuple(item.role for item in self.program.counters)

    def _input_terminals(self) -> tuple[str, ...]:
        return (
            self._trigger_terminal(),
            *[item.terminal for item in self.program.counters],
            *(
                (self._quadrature.spec.a_terminal, self._quadrature.spec.b_terminal)
                if self._quadrature
                else ()
            ),
        )

    def _expected_count(self, role: str) -> int:
        return self.program.expected_frames

    def _verify_interval(self, rate: float) -> None:
        if (
            ceil(self.program.samples_per_frame / rate * 1e9)
            + (self.program.rearm_margin_ns)
            > self.program.minimum_trigger_interval_ns
        ):
            raise NIEncoderError("Readback timing exceeds the minimum encoder interval")

    def _configure_counter_tasks(self) -> None:
        constants = self.driver.constants
        for counter in self.program.counters:
            task = self._new_task(counter.role)
            channel = task.ci_channels.add_ci_count_edges_chan(
                counter.counter,
                edge=constants.Edge.RISING,
                initial_count=0,
                count_direction=constants.CountDirection.COUNT_UP,
            )
            channel.ci_count_edges_term = counter.terminal
            if getattr(self.program, "input_filter_ns", 0):
                channel.ci_count_edges_dig_fltr_min_pulse_width = (
                    self.program.input_filter_ns / 1e9
                )
                channel.ci_count_edges_dig_fltr_enable = True
            self._counter_channels[counter.role] = channel

    def _record_task_done(self, role: str, done: bool) -> None:
        if role == "do":
            self._do_done = done
        elif done:
            raise NIEncoderError("Retriggerable AO stopped unexpectedly")

    def _validate_completion(self) -> None:
        """Validate backend-specific completion before shared count reconciliation."""

    def _new_task(self, role: str) -> Any:
        if role in self._tasks:
            return self._tasks[role]
        self._hardware_attempted = True
        task = self.driver.Task()
        self._tasks[role] = task
        return task

    @staticmethod
    def _has(resource: str, names: Any) -> bool:
        requested = canonical_resource(resource)
        return any(canonical_resource(name) == requested for name in names)

    def _discover(self) -> None:
        if self.driver is None:
            self.driver = importlib.import_module("nidaqmx")
        self._system = self.driver.system.System.local()
        self._device = self._system.devices[self.program.device]
        if self._quadrature is not None:
            self._quadrature.discover()
        self._record_device(self.program.device, self._device)
        if self._device.product_type not in ("PXIe-6363", "PXIe-6738"):
            raise NIEncoderError(
                "Encoder output currently supports PXIe-6363/6738 only"
            )
        if self._device.is_simulated:
            raise NIEncoderError(
                "A simulated NI device cannot run electrical qualification"
            )
        if not self._device.ao_samp_clk_supported:
            raise NIEncoderError("Device does not report hardware-clocked AO")
        for output in self.program.ao_channels:
            if not self._has(
                output.channel, self._device.ao_physical_chans.channel_names
            ):
                raise NIEncoderError(f"Unavailable AO channel: {output.channel}")
        for pulse in self.program.pulses:
            if not self._has(pulse.line, self._device.do_lines.channel_names):
                raise NIEncoderError(f"Unavailable waveform line: {pulse.line}")
        if not self._has(self._trigger_terminal(), self._device.terminals):
            raise NIEncoderError("Trigger terminal is not reported by the AO device")
        if not self._has(self.program.do_port, self._device.do_ports.channel_names):
            raise NIEncoderError("Waveform output port is unavailable")
        port = self._device.do_ports[self.program.do_port]
        if not port.do_samp_clk_supported:
            raise NIEncoderError("Digital output port lacks sample-clock support")
        inhibit_device = self._system.devices[self.program.inhibit_line.split("/")[0]]
        self._record_device(self.program.inhibit_line.split("/")[0], inhibit_device)
        supported = ("PXIe-6363", "PXIe-6738", "PXIe-6612")
        if inhibit_device.product_type not in supported:
            raise NIEncoderError("Unsupported inhibit-device pin mapping")
        if inhibit_device.is_simulated or not self._has(
            self.program.inhibit_line, inhibit_device.do_lines.channel_names
        ):
            raise NIEncoderError("The physical inhibit line is unavailable")
        for counter in self.program.counters:
            device = self._system.devices[counter.counter.split("/")[0]]
            self._record_device(counter.counter.split("/")[0], device)
            if device.product_type not in supported:
                raise NIEncoderError("Unsupported counter device")
            if device.is_simulated or not self._has(
                counter.counter, device.ci_physical_chans.channel_names
            ):
                raise NIEncoderError(f"Unavailable physical counter: {counter.counter}")
            if not self._has(counter.terminal, device.terminals):
                raise NIEncoderError(f"Unavailable counter input: {counter.terminal}")
        board, port, line = self.program.inhibit_line.split("/")
        port_index, line_index = int(port[4:]), int(line[4:])
        pfi = None
        if inhibit_device.product_type == "PXIe-6612" and port_index in (0, 1):
            pfi = 32 * port_index + line_index
        elif port_index == 1:
            pfi = line_index
        elif inhibit_device.product_type == "PXIe-6363" and port_index == 2:
            pfi = 8 + line_index
        if pfi is not None and self._has(
            f"/{board}/PFI{pfi}",
            self._input_terminals(),
        ):
            raise NIEncoderError(
                "Static inhibit aliases an encoder or counter input pin"
            )

    def _record_device(self, name: str, device: Any) -> None:
        self._identities[canonical_resource(name)] = NIEncoderDevice(
            name,
            str(device.product_type),
            _count(device.dev_serial_num, "device serial"),
        )

    def _set_inhibit(self, inhibited: bool) -> None:
        if "inhibit" in self._unconfirmed_closes:
            raise NIEncoderError(
                "Inhibit task clear is unconfirmed; external recovery required"
            )
        task = self._tasks.get("inhibit")
        if task is not None and "inhibit" not in self._static_configured:
            if not self._close_task("inhibit"):
                raise NIEncoderError("Incomplete inhibit task could not be cleared")
            task = None
        if task is None:
            task = self._new_task("inhibit")
            task.do_channels.add_do_chan(
                self.program.inhibit_line,
                line_grouping=self.driver.constants.LineGrouping.CHAN_FOR_ALL_LINES,
            )
            self._static_configured.add("inhibit")
        level = (
            self.program.inhibit_level if inhibited else not self.program.inhibit_level
        )
        self._started.add("inhibit")
        self._inhibited = False
        if task.write(level, auto_start=True, timeout=1.0) != 1:
            raise NIEncoderError("Static inhibit write was incomplete")
        self._inhibited = inhibited

    def expect_devices(self, identities: dict[str, tuple[str, int]]) -> None:
        """Bind observed identities before setup, including failed-setup cleanup."""
        with self._lock:
            self._require("new")
            self._expected_devices = {
                canonical_resource(name): tuple(identity)
                for name, identity in identities.items()
            }

    def validate_hardware(self) -> dict[str, tuple[str, int]]:
        """Read capabilities and identities without tasks, output writes or motion."""
        with self._lock:
            self._require("new")
            self._discover()
            return {
                name: (d.product_type, d.serial_number)
                for name, d in self._identities.items()
            }

    def _verify_expected_devices(self) -> None:
        if self._expected_devices is None:
            return
        for name, observed in self._identities.items():
            if self._expected_devices.get(name) != (
                observed.product_type,
                observed.serial_number,
            ):
                raise NIEncoderError(
                    "NI device identity changed after instrument resolution"
                )

    def prepare(self) -> None:
        """Discover, inhibit, preload, commit, and verify without starting a sweep."""
        with self._lock:
            self._require("new")
            try:
                self._discover()
                self._verify_expected_devices()
                self._set_inhibit(True)
                constants = self.driver.constants
                ao = self._new_task("ao")
                self._needs_safe_ao = True
                for output in self.program.ao_channels:
                    ao.ao_channels.add_ao_voltage_chan(
                        output.channel,
                        min_val=output.min_voltage,
                        max_val=output.max_voltage,
                    )
                ao.ao_channels.all.ao_use_only_on_brd_mem = True
                ao.out_stream.regen_mode = constants.RegenerationMode.ALLOW_REGENERATION
                ao.timing.cfg_samp_clk_timing(
                    self.program.sample_rate_hz,
                    sample_mode=constants.AcquisitionType.FINITE,
                    samps_per_chan=self._ao_sample_budget(),
                )
                ao.triggers.start_trigger.cfg_dig_edge_start_trig(
                    self._trigger_terminal(), trigger_edge=constants.Edge.RISING
                )
                ao.triggers.start_trigger.retriggerable = self._ao_retriggerable()
                if getattr(self.program, "input_filter_ns", 0):
                    ao.triggers.start_trigger.dig_edge_dig_fltr_min_pulse_width = (
                        self.program.input_filter_ns / 1e9
                    )
                    ao.triggers.start_trigger.dig_edge_dig_fltr_enable = True

                do = self._new_task("do")
                self._needs_safe_do = True
                do.do_channels.add_do_chan(
                    self.program.do_port,
                    line_grouping=constants.LineGrouping.CHAN_FOR_ALL_LINES,
                )
                do.do_channels.all.do_use_only_on_brd_mem = True
                do.out_stream.regen_mode = constants.RegenerationMode.ALLOW_REGENERATION
                do.timing.cfg_samp_clk_timing(
                    self.program.sample_rate_hz,
                    source=f"/{self.program.device}/ao/SampleClock",
                    active_edge=constants.Edge.RISING,
                    sample_mode=constants.AcquisitionType.FINITE,
                    samps_per_chan=(
                        self.program.samples_per_frame * self.program.expected_frames
                    ),
                )
                do.triggers.start_trigger.disable_start_trig()
                # The finite DO budget spans the sweep, but only one frame is
                # allocated/written and regenerated. Never upload a full sweep.
                ao.out_stream.output_buf_size = self.program.samples_per_frame
                do.out_stream.output_buf_size = self.program.samples_per_frame
                waveform = np.asarray(
                    [output.samples for output in self.program.ao_channels], dtype=float
                )
                if len(self.program.ao_channels) == 1:
                    waveform = waveform[0]
                if ao.write(waveform, auto_start=False, timeout=1.0) != len(
                    self.program.digital_samples
                ):
                    raise NIEncoderError("AO waveform preload was incomplete")
                if (
                    do.write(
                        np.asarray(self.program.digital_samples, dtype=np.uint32),
                        auto_start=False,
                        timeout=1.0,
                    )
                    != self.program.samples_per_frame
                ):
                    raise NIEncoderError("DO waveform preload was incomplete")
                self._configure_counter_tasks()
                if self._quadrature is not None:
                    self._quadrature.prepare()
                for role, task in self._tasks.items():
                    if role != "inhibit":
                        task.control(constants.TaskMode.TASK_COMMIT)
                self._verify_readbacks()
                if self._quadrature is not None:
                    self._quadrature.verify()
                self._state = "prepared"
            except Exception as error:
                self._error("prepare", error)
                self.close()
                raise NIEncoderError(
                    f"Cannot prepare encoder output: {error}"
                ) from error

    def _verify_readbacks(self) -> None:
        ao, do = self._tasks["ao"], self._tasks["do"]
        constants = self.driver.constants
        n = self.program.samples_per_frame
        rate = _positive(ao.timing.samp_clk_rate, "AO sample rate")
        if not isclose(rate, self.program.sample_rate_hz, rel_tol=1e-9, abs_tol=1e-6):
            raise NIEncoderError(
                "Coerced sample rate changes the specified waveform timing"
            )
        self._verify_interval(rate)
        ao_fifo = _count(ao.out_stream.output_onbrd_buf_size, "AO FIFO")
        do_fifo = _count(do.out_stream.output_onbrd_buf_size, "DO FIFO")
        if n > min(ao_fifo, do_fifo):
            raise NIEncoderError("The entire frame must fit both onboard output FIFOs")
        ao_max = _positive(ao.timing.samp_clk_max_rate, "AO maximum rate")
        do_max = _positive(do.timing.samp_clk_max_rate, "DO maximum rate")
        if rate > min(ao_max, do_max):
            raise NIEncoderError("Sample rate exceeds a configured task's maximum")
        if (
            not ao.ao_channels.all.ao_use_only_on_brd_mem
            or not do.do_channels.all.do_use_only_on_brd_mem
            or ao.triggers.start_trigger.retriggerable is not self._ao_retriggerable()
            or ao.triggers.start_trigger.dig_edge_edge != constants.Edge.RISING
            or do.triggers.start_trigger.trig_type != constants.TriggerType.NONE
            or do.timing.samp_clk_active_edge != constants.Edge.RISING
            or not self._has(
                ao.triggers.start_trigger.dig_edge_src, [self._trigger_terminal()]
            )
            or not self._has(
                do.timing.samp_clk_src, [f"/{self.program.device}/ao/SampleClock"]
            )
        ):
            raise NIEncoderError(
                "Trigger, shared clock, or onboard-memory readback mismatch"
            )
        for task, samples in (
            (ao, self._ao_sample_budget()),
            (do, n * self.program.expected_frames),
        ):
            if (
                task.timing.samp_quant_samp_mode != constants.AcquisitionType.FINITE
                or task.timing.samp_quant_samp_per_chan != samples
                or task.out_stream.regen_mode
                != constants.RegenerationMode.ALLOW_REGENERATION
                or task.out_stream.output_buf_size != n
            ):
                raise NIEncoderError("Finite regeneration readback mismatch")
        for counter in self.program.counters:
            channel = self._counter_channels[counter.role]
            if not self._has(channel.ci_count_edges_term, [counter.terminal]):
                raise NIEncoderError("Counter input routing readback mismatch")
        if getattr(self.program, "input_filter_ns", 0):
            expected = self.program.input_filter_ns / 1e9
            filters = [(ao.triggers.start_trigger, "dig_edge")] + [
                (channel, "ci_count_edges")
                for channel in self._counter_channels.values()
            ]
            for target, prefix in filters:
                enabled = getattr(target, prefix + "_dig_fltr_enable")
                width = getattr(target, prefix + "_dig_fltr_min_pulse_width")
                if enabled is not True or not isclose(
                    width, expected, rel_tol=1e-9, abs_tol=1e-12
                ):
                    raise NIEncoderError("Input filter readback mismatch")
        version = self._system.driver_version
        self.hardware = NIEncoderHardware(
            self.program.device,
            self._device.product_type,
            int(self._device.dev_serial_num),
            (
                int(version.major_version),
                int(version.minor_version),
                int(version.update_version),
            ),
            rate,
            n,
            ao_fifo,
            do_fifo,
            ao_max,
            do_max,
            tuple(self._identities.values()),
        )

    def arm(self) -> None:
        """Start counters and the digital clock receiver before arming the AO leader."""
        with self._lock:
            self._require("prepared")
            try:
                for role in (
                    *self._input_task_roles(),
                    "do",
                    "ao",
                    *(self._quadrature.roles if self._quadrature else ()),
                ):
                    self._started.add(role)
                    self._tasks[role].start()
                self._armed = True
                self._state = "armed"
                status = self.poll()
                if status.errors or status.do_done or any(self._counts.values()):
                    raise NIEncoderError(
                        "Observed activity or a task failure before enable"
                    )
            except Exception as error:
                self._error("arm", error)
                self.close()
                raise NIEncoderError(f"Cannot arm encoder output: {error}") from error

    def enable_outputs(self) -> None:
        """Release the wired inhibit only after all tasks have armed successfully."""
        with self._lock:
            self._require("armed")
            try:
                status = self.poll()
                if status.errors or status.do_done or any(self._counts.values()):
                    raise NIEncoderError(
                        "Observed activity or failure before output enable"
                    )
                self._set_inhibit(False)
                self._state = "running"
            except Exception as error:
                self._error("enable outputs", error)
                self.close()
                raise NIEncoderError(
                    f"Cannot enable encoder output: {error}"
                ) from error

    def inhibit_outputs(self) -> None:
        """Assert the external inhibit without stopping an accepted AO burst."""
        with self._lock:
            if not self._hardware_attempted or self._released:
                return
            try:
                self._set_inhibit(True)
                if not self._errors:
                    self._state = "inhibited"
            except Exception as error:
                self._error("inhibit outputs", error)
                raise NIEncoderError(
                    f"Cannot assert output inhibit: {error}"
                ) from error

    def poll(self) -> NIEncoderStatus:
        """Read counters with a bounded SDK wait, without waiting for completion.

        Each scalar counter read allows 10 ms for the driver to return the
        current count. A zero timeout makes only one immediate attempt and can
        fail transiently on the installed PXIe-6612. Timeouts remain fatal;
        counts are never inferred from output samples or retried indefinitely.
        """
        with self._lock:
            if not self._armed or self._released:
                return self._snapshot()
            failed = False
            if self._quadrature is not None:
                try:
                    self._quadrature.poll()
                except Exception as error:
                    self._error("poll quadrature source", error)
                    failed = True
            for counter in self.program.counters:
                task = self._tasks.get(counter.role)
                if task is None:
                    continue
                try:
                    value = _edge_count(task.read(timeout=0.010), counter.role)
                    if value < self._counts.get(counter.role, 0):
                        raise NIEncoderError(
                            f"{counter.role} counter regressed or wrapped"
                        )
                    self._counts[counter.role] = value
                    if value > self._expected_count(counter.role):
                        raise NIEncoderError(f"Unexpected extra {counter.role} edge")
                except Exception as error:
                    self._error(f"poll {counter.role}", error)
                    failed = True
            for role in ("ao", "do"):
                task = self._tasks.get(role)
                if task is None:
                    continue
                try:
                    value = _count(
                        task.out_stream.total_samp_per_chan_generated,
                        f"{role} generated samples",
                    )
                    if value < self._samples.get(role, 0):
                        raise NIEncoderError(
                            f"{role} generated-sample counter regressed"
                        )
                    self._samples[role] = value
                    done = task.is_task_done()
                    if not isinstance(done, bool):
                        raise NIEncoderError(f"Invalid {role} task-done readback")
                    self._record_task_done(role, done)
                except Exception as error:
                    self._error(f"poll {role}", error)
                    failed = True
            if failed:
                try:
                    self.inhibit_outputs()
                except NIEncoderError:
                    pass
            return self._snapshot()

    def _close_task(self, role: str) -> bool:
        if role in self._unconfirmed_closes:
            return False
        task = self._tasks.get(role)
        if task is None:
            return True
        if role in self._started:
            try:
                task.stop()
                self._started.discard(role)
            except Exception as error:
                self._error(f"stop {role}", error)
        try:
            task.close()
        except BaseException as error:
            # Task.close() can discard its native handle even when clear_task
            # raises. A later close then does nothing; it cannot confirm safety.
            self._unconfirmed_closes.add(role)
            if role == "inhibit":
                self._inhibited = False
            self._error(
                f"close {role}",
                f"{error}; task clear is unconfirmed and requires external recovery",
            )
            return False
        del self._tasks[role]
        self._started.discard(role)
        self._static_configured.discard(role)
        return True

    def _safe_output(self, kind: str) -> bool:
        role = f"safe_{kind}"
        if kind in self._tasks or role in self._unconfirmed_closes:
            return False
        try:
            if (
                role in self._tasks
                and role not in self._static_configured
                and not self._close_task(role)
            ):
                return False
            existing = role in self._tasks
            task = self._new_task(role)
            if not existing:
                if kind == "do":
                    task.do_channels.add_do_chan(
                        self.program.do_port,
                        line_grouping=self.driver.constants.LineGrouping.CHAN_FOR_ALL_LINES,
                    )
                else:
                    for output in self.program.ao_channels:
                        task.ao_channels.add_ao_voltage_chan(
                            output.channel,
                            min_val=output.min_voltage,
                            max_val=output.max_voltage,
                        )
                self._static_configured.add(role)
            values: Any = 0
            if kind == "ao":
                values = [output.safe_voltage for output in self.program.ao_channels]
                if len(values) == 1:
                    values = values[0]
            self._started.add(role)
            if task.write(values, auto_start=True, timeout=1.0) != 1:
                raise NIEncoderError(f"Safe {kind} write was incomplete")
            return self._close_task(role)
        except Exception as error:
            self._error(f"safe {kind}", error)
            self._close_task(role)
            return False

    def close(self) -> bool:
        """Inhibit, stop independently, restore safe outputs, and release on success.

        Reads and writes have explicit timeouts. NI stop/clear calls do not
        expose a Python timeout. Safe writes remain retryable if their task
        clears succeeded. Any task-clear exception permanently retains ownership:
        the SDK can lose the handle, so a later no-op close is not recovery proof.
        External verified recovery is required; this executor never resets devices
        or repairs SDK handles.
        """
        with self._lock:
            if self._released:
                return True
            inhibited = not self._hardware_attempted
            if self._hardware_attempted:
                try:
                    self._set_inhibit(True)
                    inhibited = True
                except Exception as error:
                    self._error("cleanup inhibit", error)
                self.poll()
            if self._quadrature is not None:
                # Suppress new edges first, then drain the final position latch
                # before clearing its receiver. A frame can arrive during the
                # interval between the last poll and the source stop.
                self._close_task("quad_divider")
                self._close_task("quad_pulses")
                self.poll()
                try:
                    self._quadrature.drain(self._counts.get("position"))
                except Exception as error:
                    self._error("drain quadrature source", error)
                self._close_task("quad_position")
            for role in ("ao", "do", *self._input_task_roles()):
                self._close_task(role)
            self._armed = False
            if self._needs_safe_do and self._safe_output("do"):
                self._needs_safe_do = False
            if self._needs_safe_ao and self._safe_output("ao"):
                self._needs_safe_ao = False
            if (
                not inhibited
                or self._unconfirmed_closes
                or self._needs_safe_do
                or self._needs_safe_ao
                or any(role != "inhibit" for role in self._tasks)
            ):
                return False
            if not self._close_task("inhibit"):
                return False
            try:
                if self._release_owner is not None:
                    self._release_owner()
            except Exception as error:
                self._error("release owner", error)
                return False
            self._released = True
            self._state = (
                "finished" if self._finished and not self._errors else "closed"
            )
            return True

    def finish(self) -> NIEncoderStatus:
        """Validate finite completion and independently observed counts, then close."""
        with self._lock:
            if self._released:
                return self._snapshot()
            try:
                self.inhibit_outputs()
            except NIEncoderError:
                pass
            status = self.poll()
            self._validate_completion()
            if self._quadrature is not None:
                try:
                    self._quadrature.finish()
                except Exception as error:
                    self._error("finish quadrature source", error)
            if not self._armed or not status.do_done:
                self._error("finish", "Finite digital output has not completed")
            expected_samples = (
                self.program.samples_per_frame * self.program.expected_frames
            )
            if self._samples.get("do") != expected_samples:
                self._error("finish", "Digital sample budget has not completed exactly")
            for counter in self.program.counters:
                if self._counts.get(counter.role) != self._expected_count(counter.role):
                    self._error(
                        "finish", f"{counter.role} count does not match the program"
                    )
            self._finished = not self._errors
            self.close()
            return self._snapshot()
