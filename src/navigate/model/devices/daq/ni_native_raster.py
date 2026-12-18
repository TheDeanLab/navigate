# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Hardware-latched native row boundaries using declared NI signal routes.

A change-detection input exports both SYNC edges onto a shared PXI line.
Four configured counters latch encoder, trigger, exposure and 100 kHz clock
counts on that shared hardware event. Serial polling is not a row clock.
The input must be wired and electrically qualified before native motion.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from collections.abc import Mapping
from math import isclose
from typing import Any

from navigate.model.devices.daq.encoder_program import (
    EncoderProgram,
    canonical_resource,
)
from navigate.model.devices.daq.ni_encoder import (
    NIEncoderError,
    NIEncoderExecutor,
    NIEncoderStatus,
    _edge_count,
)


class NativeLineBoundaries:
    """Validate SYNC row epochs and exact counts after trailing feedback drains."""

    def __init__(self, rows: int, frames_per_row: int) -> None:
        if type(rows) is not int or not 2 <= rows <= 8:
            raise ValueError("Native raster supports two to eight rows per batch")
        if type(frames_per_row) is not int or frames_per_row < 2:
            raise ValueError("Invalid native row length")
        if rows * frames_per_row >= 2**32:
            raise ValueError("Native batch exceeds its 32-bit event counter budget")
        self.rows, self.frames_per_row = rows, frames_per_row
        self.events: list[dict[str, Any]] = []
        self.samples: list[dict[str, Any]] = []
        self.completed: list[tuple[int, int, int]] = []
        self.active = False
        self.baseline = (0, 0, 0)
        self.last_tick: int | None = None

    def observe(self, high: bool, counts: tuple[int, int, int], tick: int) -> None:
        """Accept one shared sample-clock event, rejecting any identity ambiguity."""
        if type(high) is not bool or len(counts) != 3:
            raise NIEncoderError("Invalid sampled native line event")
        counts = tuple(_edge_count(v, "latched boundary") for v in counts)
        tick = _edge_count(tick, "native timestamp")
        sample = {
            "high": high,
            "counts": counts,
            "tick_100khz": tick,
            "row": len(self.events) // 2,
        }
        if len(self.samples) < self.rows * 2 + 1:
            self.samples.append(sample)
        if self.last_tick is not None and tick <= self.last_tick:
            raise NIEncoderError("Native boundary clock regressed or wrapped")
        if high == self.active or len(self.events) >= self.rows * 2:
            raise NIEncoderError("Missing, duplicate, or extra native row boundary")
        if high:
            # ENC_INT_2 SYNC is a row marker, not a camera-completion gate.
            # At a subsequent start, every previous row's feedback must have
            # drained to exactly its budget. Never infer this from camera IDs.
            expected = (len(self.events) // 2 * self.frames_per_row,) * 3
            if counts != expected:
                raise NIEncoderError("Native row-start count mismatch")
            if self.events:
                self.completed.append((self.frames_per_row,) * 3)
            self.baseline = counts
        else:
            delta = tuple(v - b for v, b in zip(counts, self.baseline))
            position, launch, exposure = delta
            # The filtered encoder can latch one edge behind SYNC, and its
            # delayed trigger/exposure may lag a further edge. Exact totals
            # remain mandatory at the next start (or stopped final finish).
            if not (
                self.frames_per_row - 1 <= position <= self.frames_per_row
                and max(0, position - 1) <= launch <= position
                and max(0, launch - 1) <= exposure <= launch
            ):
                raise NIEncoderError(f"Native row boundary count mismatch: {delta}")
        self.events.append(sample)
        self.active, self.last_tick = high, tick

    def finish(self, totals: tuple[int, int, int]) -> None:
        """Require every marker and exact stopped totals, including trailing feedback."""
        expected = (self.rows * self.frames_per_row,) * 3
        if self.active or len(self.events) != self.rows * 2 or totals != expected:
            raise NIEncoderError("Native rows or final counts are incomplete")
        if len(self.completed) == self.rows - 1:
            self.completed.append((self.frames_per_row,) * 3)
        if len(self.completed) != self.rows:
            raise NIEncoderError("Native row accounting is incomplete")


@dataclass(frozen=True)
class NativeReceiverRouting:
    """Explicit row-boundary wiring; separate from a stage manufacturer's API."""

    sync_input: str
    export_terminal: str
    sample_clock: str
    latched_counters: tuple[str, ...]
    timestamp_terminal: str
    timestamp_hz: int

    def __post_init__(self) -> None:
        from navigate.model.devices.daq.encoder_program import _resource

        for field, suffix in (
            ("sync_input", r"port\d+/line\d+"),
            ("export_terminal", r"PXI_Trig\d+"),
            ("sample_clock", r"PXI_Trig\d+"),
            ("timestamp_terminal", r"100kHzTimebase"),
        ):
            object.__setattr__(
                self, field, _resource(getattr(self, field), suffix, field)
            )
        counters = tuple(
            _resource(c, r"ctr\d+", "latched counter") for c in self.latched_counters
        )
        if len(counters) != 4 or len({canonical_resource(c) for c in counters}) != 4:
            raise ValueError("Native receiver needs four distinct latched counters")
        object.__setattr__(self, "latched_counters", counters)
        board = self.sample_clock.split("/")[0].lower()
        if any(
            c.split("/")[0].lower() != board
            for c in (*counters, self.timestamp_terminal)
        ):
            raise ValueError("Native latch clock and counters must share a device")
        if (
            self.sync_input.split("/")[0].lower()
            != self.export_terminal.split("/")[0].lower()
        ):
            raise ValueError("SYNC input and event export must share a device")
        if (
            self.export_terminal.split("/")[1].lower()
            != self.sample_clock.split("/")[1].lower()
        ):
            raise ValueError("Native receiver requires the same PXI backplane line")
        if type(self.timestamp_hz) is not int or self.timestamp_hz != 100000:
            raise ValueError("NI receiver currently supports the 100 kHz timebase")

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> NativeReceiverRouting:
        """Parse a complete route, rejecting unknown or missing fields."""
        return cls(**dict(value))


@dataclass(frozen=True)
class NativeEncoderProgram(EncoderProgram):
    """Reserve declared boundary devices, counters and backplane terminals."""

    receiver: NativeReceiverRouting | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.receiver, NativeReceiverRouting):
            raise ValueError("Explicit native receiver routing is required")
        if {v.role for v in self.counters} != {
            "position",
            "frame_launch",
            "camera_exposure",
        }:
            raise ValueError(
                "Native capture requires encoder, trigger and exposure monitors"
            )
        reserved = set(super().resources)
        additions = (
            self.receiver.sync_input,
            *self.receiver.latched_counters,
            self.receiver.export_terminal,
            self.receiver.sample_clock,
        )
        if any(
            canonical_resource(v) == r
            or canonical_resource(v).startswith(r + "/")
            or r.startswith(canonical_resource(v) + "/")
            for v in additions
            for r in reserved
        ):
            raise ValueError(
                "Native receiver conflicts with waveform/counter resources"
            )

    @property
    def resources(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                canonical_resource(r)
                for r in (
                    *super().resources,
                    self.receiver.sync_input,
                    self.receiver.export_terminal,
                    self.receiver.sample_clock,
                    *self.receiver.latched_counters,
                )
            )
        )

    def to_dict(self) -> dict[str, Any]:
        result = super().to_dict()
        result.pop("receiver", None)
        result["native_line_receiver"] = asdict(self.receiver)
        return result

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> NativeEncoderProgram:
        fields = dict(value)
        receiver = NativeReceiverRouting.from_dict(fields.pop("native_line_receiver"))
        base = EncoderProgram.from_dict(fields)
        return cls(
            **{name: getattr(base, name) for name in base.__dataclass_fields__},
            receiver=receiver,
        )


class NINativeRasterExecutor(NIEncoderExecutor):
    """Reuse finite waveform cleanup and add independently clocked row capture."""

    _LATCH = ("row_position", "row_launch", "row_exposure", "row_time")

    def __init__(self, program: NativeEncoderProgram, **kwargs: Any) -> None:
        if not isinstance(program, NativeEncoderProgram):
            raise TypeError("Native receiver resources must be explicitly reserved")
        super().__init__(program, **kwargs)
        self.boundaries: NativeLineBoundaries | None = None

    def configure_rows(self, rows: int, frames_per_row: int) -> None:
        """Freeze line accounting before creating tasks."""
        self._require("new")
        if rows * frames_per_row != self.program.expected_frames:
            raise NIEncoderError("Native row counts disagree with waveform budget")
        self.boundaries = NativeLineBoundaries(rows, frames_per_row)

    def _input_task_roles(self) -> tuple[str, ...]:
        return (*super()._input_task_roles(), *self._LATCH, "row_edges")

    def _discover(self) -> None:
        super()._discover()
        route = self.program.receiver
        name = route.sync_input.split("/")[0]
        device = self._system.devices[name]
        self._record_device(name, device)
        if device.is_simulated:
            raise NIEncoderError("Native row input requires a physical device")
        if not self._has(route.sync_input, device.di_lines.channel_names):
            raise NIEncoderError("Native row SYNC input is unavailable")
        for counter in route.latched_counters:
            owner = self._system.devices[counter.split("/")[0]]
            self._record_device(counter.split("/")[0], owner)
            if owner.is_simulated or not self._has(
                counter, owner.ci_physical_chans.channel_names
            ):
                raise NIEncoderError("Native latch counter is unavailable")

    def _configure_counter_tasks(self) -> None:
        if self.boundaries is None:
            raise NIEncoderError("Configure native row counts before preparation")
        super()._configure_counter_tasks()
        constants = self.driver.constants
        route = self.program.receiver
        # A low initial SYNC is mandatory; no output or motion is started here.
        level = self._new_task("row_edges")
        level.di_channels.add_di_chan(route.sync_input)
        try:
            initial = level.read(timeout=0.1)
            if initial is not False:
                raise NIEncoderError("Row SYNC must be low before arming")
        finally:
            if not self._close_task("row_edges"):
                raise NIEncoderError("Unconfirmed initial SYNC read cleanup")
        edges = self._new_task("row_edges")
        edges.di_channels.add_di_chan(route.sync_input)
        edges.timing.cfg_change_detection_timing(
            rising_edge_chan=route.sync_input,
            falling_edge_chan=route.sync_input,
            sample_mode=constants.AcquisitionType.CONTINUOUS,
            samps_per_chan=128,
        )
        edges.export_signals.export_signal(
            constants.Signal.CHANGE_DETECTION_EVENT, "/" + route.export_terminal
        )
        sources = [
            next(v.terminal for v in self.program.counters if v.role == role)
            for role in ("position", "frame_launch", "camera_exposure")
        ]
        sources.append("/" + route.timestamp_terminal)
        for index, (role, source) in enumerate(zip(self._LATCH, sources)):
            task = self._new_task(role)
            channel = task.ci_channels.add_ci_count_edges_chan(
                route.latched_counters[index],
                initial_count=0,
                edge=constants.Edge.RISING,
                count_direction=constants.CountDirection.COUNT_UP,
            )
            channel.ci_count_edges_term = source
            if role != "row_time":
                channel.ci_count_edges_dig_fltr_min_pulse_width = (
                    self.program.input_filter_ns / 1e9
                )
                channel.ci_count_edges_dig_fltr_enable = True
            task.timing.cfg_samp_clk_timing(
                1000,
                source="/" + route.sample_clock,
                sample_mode=constants.AcquisitionType.CONTINUOUS,
                samps_per_chan=128,
            )

    def _verify_readbacks(self) -> None:
        super()._verify_readbacks()
        route = self.program.receiver
        edges = self._tasks["row_edges"]
        timing = edges.timing
        if (
            not self._has(
                timing.change_detect_di_rising_edge_physical_chans.name,
                [route.sync_input],
            )
            or not self._has(
                timing.change_detect_di_falling_edge_physical_chans.name,
                [route.sync_input],
            )
            or not self._has(
                edges.export_signals.change_detect_event_output_term,
                ["/" + route.export_terminal],
            )
        ):
            raise NIEncoderError("Native SYNC event routing readback mismatch")
        sources = [
            next(v.terminal for v in self.program.counters if v.role == role)
            for role in ("position", "frame_launch", "camera_exposure")
        ] + ["/" + route.timestamp_terminal]
        for role, source in zip(self._LATCH, sources):
            task = self._tasks[role]
            channel = task.ci_channels.all
            if (
                not self._has(channel.ci_count_edges_term, [source])
                or not self._has(task.timing.samp_clk_src, ["/" + route.sample_clock])
                or task.timing.samp_clk_active_edge != self.driver.constants.Edge.RISING
            ):
                raise NIEncoderError(
                    "Native boundary counter routing readback mismatch"
                )
            if role != "row_time" and (
                channel.ci_count_edges_dig_fltr_enable is not True
                or not isclose(
                    channel.ci_count_edges_dig_fltr_min_pulse_width,
                    self.program.input_filter_ns / 1e9,
                    rel_tol=1e-9,
                    abs_tol=1e-12,
                )
            ):
                raise NIEncoderError("Native boundary counter filter readback mismatch")

    def poll(self) -> NIEncoderStatus:
        with self._lock:
            if self._armed and not self._released and "row_edges" in self._tasks:
                try:
                    roles = (*self._LATCH, "row_edges")
                    count = min(
                        self._tasks[r].in_stream.avail_samp_per_chan for r in roles
                    )
                    if count > 64:
                        raise NIEncoderError(
                            "Native boundary receiver exceeded its budget"
                        )
                    if count:
                        data = [
                            self._tasks[r].read(
                                number_of_samples_per_channel=count, timeout=0.01
                            )
                            for r in roles
                        ]
                        assert self.boundaries is not None
                        for values in zip(*data):
                            self.boundaries.observe(
                                values[4], tuple(values[:3]), values[3]
                            )
                except Exception as exc:
                    self._error("native boundaries", exc)
            status = super().poll()
            if (
                self._armed
                and not self._released
                and self.boundaries is not None
                and not self.boundaries.active
                and not status.errors
                and status.position_events is not None
                and status.position_events
                > (
                    self.boundaries.baseline[0]
                    + (self.boundaries.frames_per_row if self.boundaries.events else 0)
                    + 1
                )
            ):
                # Allow one edge of inter-task read skew while draining the
                # pending last pulse. Rising-boundary and final counts are exact.
                self._error("native boundaries", "Encoder activity without a row gate")
                return self._snapshot()
            return status

    def finish(self) -> NIEncoderStatus:
        with self._lock:
            if self._released:
                return self._snapshot()
            self.poll()
            try:
                assert self.boundaries is not None
                self.boundaries.finish(
                    tuple(self._counts.get(v.role, 0) for v in self.program.counters)
                )
                if any(
                    self._tasks[r].in_stream.avail_samp_per_chan
                    for r in (*self._LATCH, "row_edges")
                ):
                    raise NIEncoderError("Unmatched native boundary samples remain")
            except Exception as exc:
                self._error("native completion", exc)
            return super().finish()
