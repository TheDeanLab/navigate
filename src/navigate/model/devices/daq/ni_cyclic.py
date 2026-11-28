# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Finite cyclic NI output with independent buffered encoder observations.

The monitor counts a local 20 MHz source after a wired hardware arm trigger and
latches that count at encoder edges. Ticks refer to recognized counter arm, not
to a measured AO first-sample time. Physical alignment and clock accuracy still
require qualification. No hardware is opened during construction.

NI X Series manual, buffered edge counting and synchronization, chapter 7:
https://download.ni.com/support/manuals/370784k.pdf
NI 6612 manual, count-edge arm trigger and 20 MHz source, chapters 3 and 5:
https://download.ni.com/support/manuals/374008b.pdf
"""

# Hardware failures must not skip the inherited independent cleanup paths.
# ruff: noqa: BLE001

from __future__ import annotations

import importlib
import time
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, isfinite
from numbers import Real
from typing import Any, Callable, cast

import numpy as np

from navigate.model.devices.daq.cyclic_monitor import (
    EncoderMonitorSnapshot,
    EncoderTimingMonitor,
)
from navigate.model.devices.daq.cyclic_program import CyclicProgram
from navigate.model.devices.daq.encoder_program import EncoderProgram
from navigate.model.devices.daq.ni_encoder import (
    NIEncoderError,
    NIEncoderExecutor,
    NIEncoderHardware,
    NIEncoderStatus,
    _count,
    _positive,
)


@dataclass(frozen=True)
class NICyclicMonitorHardware:
    """Counter routing readbacks and the nominal source-clock interpretation."""

    counter: str
    device_product_type: str
    counter_bits: int
    count_source: str
    nominal_timebase_rate_hz: int
    encoder_sample_clock: str
    maximum_expected_encoder_rate_hz: float
    arm_start_terminal: str
    buffer_capacity: int
    onboard_buffer_capacity: int
    read_capacity: int
    max_arm_duration_ns: int
    timestamp_reference: str = "recognized_arm_start"
    physical_alignment_qualified: bool = False


@dataclass(frozen=True)
class NICyclicHardware(NIEncoderHardware):
    """Output configuration plus independent encoder timing monitor readbacks."""

    monitor: NICyclicMonitorHardware


@dataclass(frozen=True)
class NICyclicStatus(NIEncoderStatus):
    """Observed cyclic completion and bounded encoder-monitor progress."""

    ao_done: bool = False
    monitor_sample_count: int = 0
    monitor_acquired_count: int | None = None
    monitoring: EncoderMonitorSnapshot | None = None


class NICyclicExecutor(NIEncoderExecutor):
    """Play a finite number of complete frames after one physical start edge.

    Parameters
    ----------
    program : CyclicProgram
        Immutable outputs, routing, and independent encoder timing expectations.
    driver : module, optional
        Injectable NI API. An injected API supplies stream_readers.CounterReader.
    release_owner : callable, optional
        Exclusive lease release, called only after inherited confirmed cleanup.
    monotonic : callable, optional
        Host monotonic clock in seconds. Its arm-to-observation bound includes
        waiting for the physical start and prevents an unseen full counter wrap.
        This clock does not time outputs or timestamp encoder edges.
    """

    def __init__(
        self,
        program: CyclicProgram,
        *,
        driver: Any = None,
        release_owner: Callable[[], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not callable(monotonic):
            raise TypeError("monotonic must be callable")
        self.cyclic_program = program
        # Cyclic hooks replace encoder-specific trigger/interval fields while
        # reusing the common immutable waveform fields and cleanup machinery.
        super().__init__(
            cast(EncoderProgram, cast(object, program)),
            driver=driver,
            release_owner=release_owner,
        )
        self._monitor = EncoderTimingMonitor(program.monitor)
        self._monotonic = monotonic
        self._arm_epoch: float | None = None
        self._last_clock: float | None = None
        self._elapsed_ns: int | None = None
        self._ao_done = False
        self._monitor_acquired: int | None = None
        self._monitor_read = 0
        self._monitor_available: int | None = None
        self._monitor_finalized = False
        self._monitor_stop_attempted = False
        self._monitor_stopped = False
        self._monitor_reader: Any = None
        self._monitor_device: Any = None
        self._read_buffer = np.empty(program.monitor.read_capacity, dtype=np.uint32)

    def _validate_program(self, program: object) -> None:
        if not isinstance(program, CyclicProgram):
            raise TypeError("Expected CyclicProgram")
        spec = program.monitor
        device = spec.counter.split("/")[0]
        if spec.timebase_rate_hz != 20_000_000 or not self._has(
            spec.timebase_terminal, [f"/{device}/20MHzTimebase"]
        ):
            raise NIEncoderError("Cyclic hardware requires the local 20 MHz timebase")
        if spec.max_duration_ns * 20_000_000 >= 2**31 * 1_000_000_000:
            raise NIEncoderError("Arm duration must remain below half the timer range")
        if spec.buffer_capacity > 1_048_576:
            raise NIEncoderError("Encoder monitor exceeds the bounded buffer limit")
        if spec.interval_tolerance_ns >= spec.interval_ns:
            raise NIEncoderError(
                "Encoder interval tolerance must leave a positive interval"
            )

    def _trigger_terminal(self) -> str:
        return self.cyclic_program.start_terminal

    def _ao_sample_budget(self) -> int:
        return self.cyclic_program.total_samples

    def _ao_retriggerable(self) -> bool:
        return False

    def _input_task_roles(self) -> tuple[str, ...]:
        return ("encoder_monitor", *super()._input_task_roles())

    def _input_terminals(self) -> tuple[str, ...]:
        spec = self.cyclic_program.monitor
        return (*super()._input_terminals(), spec.encoder_terminal, spec.start_terminal)

    def _expected_count(self, role: str) -> int:
        if role == "position":
            return self.cyclic_program.monitor.expected_events
        return self.cyclic_program.expected_frames

    def _verify_interval(self, rate: float) -> None:
        period = Fraction(self.program.samples_per_frame * 1_000_000_000) / Fraction(
            str(rate)
        )
        if period < self.cyclic_program.camera_min_interval_ns:
            raise NIEncoderError("Cyclic period violates the camera trigger interval")

    def _discover(self) -> None:
        super()._discover()
        spec = self.cyclic_program.monitor
        device_name = spec.counter.split("/")[0]
        device = self._system.devices[device_name]
        self._monitor_device = device
        self._record_device(device_name, device)
        constants = self.driver.constants
        if device.product_type not in ("PXIe-6363", "PXIe-6612"):
            raise NIEncoderError("Unsupported buffered encoder monitor device")
        if (
            device.is_simulated
            or device.ci_max_size != 32
            or device.ci_samp_clk_supported is not True
            or constants.AcquisitionType.CONTINUOUS not in device.ci_samp_modes
            or constants.TriggerUsage.ARM_START not in device.ci_trig_usage
        ):
            raise NIEncoderError("Device lacks required buffered hardware-arm counting")
        if not self._has(spec.counter, device.ci_physical_chans.channel_names):
            raise NIEncoderError("Encoder monitor counter is unavailable")
        if any(
            not self._has(terminal, device.terminals)
            for terminal in (
                spec.encoder_terminal,
                spec.start_terminal,
                spec.timebase_terminal,
            )
        ):
            raise NIEncoderError("Encoder monitor routing terminal is unavailable")

    def _encoder_maximum_rate(self) -> float:
        spec = self.cyclic_program.monitor
        return 1_000_000_000 / (spec.interval_ns - spec.interval_tolerance_ns)

    def _configure_counter_tasks(self) -> None:
        super()._configure_counter_tasks()
        spec = self.cyclic_program.monitor
        constants = self.driver.constants
        task = self._new_task("encoder_monitor")
        channel = task.ci_channels.add_ci_count_edges_chan(
            spec.counter,
            edge=constants.Edge.RISING,
            initial_count=0,
            count_direction=constants.CountDirection.COUNT_UP,
        )
        channel.ci_count_edges_term = spec.timebase_terminal
        self._counter_channels["encoder_monitor"] = channel
        task.timing.cfg_samp_clk_timing(
            self._encoder_maximum_rate(),
            source=spec.encoder_terminal,
            active_edge=constants.Edge.RISING,
            sample_mode=constants.AcquisitionType.CONTINUOUS,
            samps_per_chan=spec.buffer_capacity,
        )
        task.timing.samp_clk_dig_sync_enable = True
        task.timing.samp_clk_dig_fltr_enable = False
        arm = task.triggers.arm_start_trigger
        arm.trig_type = constants.TriggerType.DIGITAL_EDGE
        arm.dig_edge_src = spec.start_terminal
        arm.dig_edge_edge = constants.Edge.RISING
        arm.dig_edge_dig_sync_enable = True
        arm.dig_edge_dig_fltr_enable = False
        stream = task.in_stream
        stream.input_buf_size = spec.buffer_capacity
        stream.overwrite = constants.OverwriteMode.DO_NOT_OVERWRITE_UNREAD_SAMPLES
        stream.relative_to = constants.ReadRelativeTo.CURRENT_READ_POSITION
        stream.offset = 0
        stream.auto_start = False
        readers = getattr(self.driver, "stream_readers", None)
        if readers is None:
            if getattr(self.driver, "__name__", None) != "nidaqmx":
                raise NIEncoderError("Injected NI API must supply CounterReader")
            readers = importlib.import_module("nidaqmx.stream_readers")
        self._monitor_reader = readers.CounterReader(stream)

    def _verify_readbacks(self) -> None:
        super()._verify_readbacks()
        spec = self.cyclic_program.monitor
        constants = self.driver.constants
        task = self._tasks["encoder_monitor"]
        channel = self._counter_channels["encoder_monitor"]
        arm, timing, stream = (
            task.triggers.arm_start_trigger,
            task.timing,
            task.in_stream,
        )
        if (
            not self._has(channel.ci_count_edges_term, [spec.timebase_terminal])
            or channel.ci_count_edges_initial_cnt != 0
            or channel.ci_count_edges_active_edge != constants.Edge.RISING
            or channel.ci_count_edges_dir != constants.CountDirection.COUNT_UP
            or not self._has(timing.samp_clk_src, [spec.encoder_terminal])
            or timing.samp_clk_active_edge != constants.Edge.RISING
            or timing.samp_quant_samp_mode != constants.AcquisitionType.CONTINUOUS
            or timing.samp_clk_rate != self._encoder_maximum_rate()
            or timing.samp_clk_dig_sync_enable is not True
            or timing.samp_clk_dig_fltr_enable is not False
            or arm.trig_type != constants.TriggerType.DIGITAL_EDGE
            or not self._has(arm.dig_edge_src, [spec.start_terminal])
            or arm.dig_edge_edge != constants.Edge.RISING
            or arm.dig_edge_dig_sync_enable is not True
            or arm.dig_edge_dig_fltr_enable is not False
            or stream.input_buf_size != spec.buffer_capacity
            or stream.overwrite
            != constants.OverwriteMode.DO_NOT_OVERWRITE_UNREAD_SAMPLES
            or stream.relative_to != constants.ReadRelativeTo.CURRENT_READ_POSITION
            or stream.offset != 0
            or stream.auto_start is not False
        ):
            raise NIEncoderError("Encoder monitor readback mismatch")
        if self._encoder_maximum_rate() > _positive(
            timing.samp_clk_max_rate, "Encoder monitor maximum sample rate"
        ):
            raise NIEncoderError(
                "Encoder monitor sample rate exceeds device capability"
            )
        fifo = _count(stream.input_onbrd_buf_size, "Encoder monitor FIFO")
        if fifo == 0:
            raise NIEncoderError("Encoder monitor has no onboard input buffer")
        if self.hardware is None:
            raise NIEncoderError("Output hardware readbacks are missing")
        self.hardware = NICyclicHardware(
            **vars(self.hardware),
            monitor=NICyclicMonitorHardware(
                spec.counter,
                self._monitor_device.product_type,
                32,
                channel.ci_count_edges_term,
                spec.timebase_rate_hz,
                timing.samp_clk_src,
                timing.samp_clk_rate,
                arm.dig_edge_src,
                stream.input_buf_size,
                fifo,
                spec.read_capacity,
                spec.max_duration_ns,
            ),
        )

    def _clock_value(self) -> float:
        value = self._monotonic()
        if (
            isinstance(value, bool)
            or not isinstance(value, Real)
            or not isfinite(value)
        ):
            raise NIEncoderError("Invalid host monotonic clock")
        if self._last_clock is not None and value < self._last_clock:
            raise NIEncoderError("Host monotonic clock regressed")
        self._last_clock = float(value)
        return float(value)

    def _check_clock_bound(self) -> None:
        if self._arm_epoch is None:
            return
        self._elapsed_ns = ceil((self._clock_value() - self._arm_epoch) * 1e9)
        if self._elapsed_ns >= self.cyclic_program.monitor.max_duration_ns:
            raise NIEncoderError(
                "Encoder monitoring exceeded the host arm-duration bound"
            )

    def arm(self) -> None:
        """Begin the bounded epoch, then arm monitor and receivers before AO."""
        with self._lock:
            self._require("prepared")
            try:
                self._arm_epoch = self._clock_value()
            except Exception as error:
                self._error("arm clock", error)
                self.close()
                raise NIEncoderError(
                    f"Cannot establish counter epoch: {error}"
                ) from error
            super().arm()

    def _record_task_done(self, role: str, done: bool) -> None:
        if role == "ao":
            self._ao_done = done
        else:
            super()._record_task_done(role, done)

    def _drain_monitor(self) -> None:
        if self._monitor_stop_attempted and not self._monitor_stopped:
            raise NIEncoderError("Encoder monitor stop remains unconfirmed")
        task = self._tasks.get("encoder_monitor")
        if task is None:
            return
        spec, stream = self.cyclic_program.monitor, task.in_stream
        available = _count(stream.avail_samp_per_chan, "Available encoder samples")
        acquired = _count(
            stream.total_samp_per_chan_acquired, "Acquired encoder samples"
        )
        position = _count(stream.curr_read_pos, "Encoder read position")
        if (
            position != self._monitor_read
            or acquired < self._monitor_read + available
            or acquired < (self._monitor_acquired or 0)
            or available > spec.buffer_capacity
            or acquired - self._monitor_read > spec.buffer_capacity
        ):
            raise NIEncoderError(
                "Encoder monitor buffer loss or read-position mismatch"
            )
        self._monitor_acquired = acquired
        self._monitor_available = available
        if available:
            requested = min(available, spec.read_capacity)
            received = _count(
                self._monitor_reader.read_many_sample_uint32(
                    self._read_buffer,
                    number_of_samples_per_channel=requested,
                    timeout=0.0,
                ),
                "Encoder samples read",
                requested,
            )
            self._monitor_read += received
            self._monitor.ingest(self._read_buffer[:received])
            if received != requested:
                raise NIEncoderError("Encoder monitor read was incomplete")
            if (
                _count(stream.curr_read_pos, "Encoder read position")
                != self._monitor_read
            ):
                raise NIEncoderError("Encoder monitor read position skipped samples")
            self._monitor_available = _count(
                stream.avail_samp_per_chan, "Remaining encoder samples"
            )
        if acquired > spec.expected_events:
            raise NIEncoderError("Unexpected extra buffered encoder edge")
        if self._monitor.snapshot().issues:
            raise NIEncoderError("Encoder timing does not match the configured motion")

    def poll(self) -> NICyclicStatus:
        """Drain one bounded batch without waiting for samples or task completion.

        A detected fault asserts the independent inhibit using its bounded write
        timeout. This hardware I/O must remain off the GUI thread.
        """
        with self._lock:
            if self._armed and not self._released:
                try:
                    self._check_clock_bound()
                    self._drain_monitor()
                    self._check_clock_bound()
                except Exception as error:
                    self._monitor.fail(str(error).strip() or type(error).__name__)
                    self._error("encoder monitoring", error)
                    try:
                        self.inhibit_outputs()
                    except NIEncoderError:
                        pass
            super().poll()
            if self._monitor_finalized and self._counts.get("position") != (
                self.cyclic_program.monitor.expected_events
            ):
                self._monitor.fail(
                    "Independent encoder count changed after final drain"
                )
                self._error("encoder monitoring", "Final encoder count changed")
            if self._state == "armed" and (
                self._ao_done
                or self._monitor_read
                or self._monitor_acquired
                or any(self._samples.values())
            ):
                self._error("arm", "Observed cyclic activity before output enable")
            return self._snapshot()

    def _stop_and_drain_monitor(self) -> None:
        """Freeze a committed input task before draining its retained buffer.

        NI documents that committed tasks preserve stopped input data when Read
        AutoStart is false. Refused stopped reads remain a failure, never a
        reason to restart the task or infer a complete capture.
        https://www.ni.com/docs/en-US/bundle/ni-daqmx/page/startfunction.html
        """
        task = self._tasks.get("encoder_monitor")
        if task is None:
            raise NIEncoderError("Encoder monitor task is unavailable for final drain")
        self._check_clock_bound()
        if not self._monitor_stopped:
            self._monitor_stop_attempted = True
            task.stop()
            self._started.discard("encoder_monitor")
            self._monitor_stopped = True
        self._check_clock_bound()
        spec = self.cyclic_program.monitor
        batches = (spec.buffer_capacity + spec.read_capacity - 1) // spec.read_capacity
        for _ in range(batches + 1):
            before = self._monitor_read
            try:
                self._drain_monitor()
            except Exception as error:
                self._monitor.fail(str(error).strip() or type(error).__name__)
                self._error("final encoder drain", error)
                if self._monitor_read == before:
                    raise
            self._check_clock_bound()
            if self._monitor_available == 0:
                return
        raise NIEncoderError("Stopped encoder buffer did not drain within its capacity")

    def _validate_completion(self) -> None:
        if (
            not self._ao_done
            or self._samples.get("ao") != self.cyclic_program.total_samples
        ):
            self._error(
                "finish", "Finite analog sample budget has not completed exactly"
            )
        try:
            self._stop_and_drain_monitor()
            result = self._monitor.finish(
                observed_events=self._counts.get("position"),
                drained=(
                    self._monitor_available == 0
                    and self._monitor_acquired == self._monitor_read
                    and self._monitor_read
                    == self.cyclic_program.monitor.expected_events
                ),
                elapsed_ns=self._elapsed_ns,
            )
            self._monitor_finalized = True
            if result.quality != "valid":
                self._error(
                    "finish", "Encoder timing evidence is incomplete or invalid"
                )
        except Exception as error:
            self._monitor.fail(str(error).strip() or type(error).__name__)
            self._error("finish monitor", error)

    def _snapshot(self, *, include_ticks: bool = False) -> NICyclicStatus:
        return NICyclicStatus(
            **vars(super()._snapshot()),
            ao_done=self._ao_done,
            monitor_sample_count=self._monitor_read,
            monitor_acquired_count=self._monitor_acquired,
            monitoring=self._monitor.snapshot(
                include_ticks=include_ticks or self._monitor_finalized
            ),
        )

    def snapshot(self, *, include_ticks: bool = False) -> NICyclicStatus:
        """Return retained observations without hardware I/O, including after failure."""
        with self._lock:
            return self._snapshot(include_ticks=include_ticks)

    def finish(self) -> NICyclicStatus:
        """Require finite output budgets and complete, valid encoder evidence."""
        return cast(NICyclicStatus, super().finish())
