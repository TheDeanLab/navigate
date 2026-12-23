# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Hardware-retriggered camera pair with independent count and exposure evidence."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, isclose
from typing import Any, Callable

import numpy as np

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.slab_device_interfaces import stage_line_limit

#: Qualified separation in 10 µs NI ticks, relative to camera A's first tick.
PAIR_PHASE_TICKS = 1042

#: Maximum SYNC lead at the commissioned speed, in 10 µs timestamp ticks.
PAIR_SYNC_LIMIT_TICKS = 10_000


def selected_arms(path_mode: str) -> str:
    """Return the ordered arms used for DAQ outputs and exposure evidence."""
    if path_mode not in ("interleaved", "path_a", "path_b"):
        raise ValueError("Unknown physical camera path")
    return {"interleaved": "AB", "path_a": "A", "path_b": "B"}[path_mode]


@dataclass(frozen=True)
class PairProgram:
    """Inert reservation for all three boards, including timing-only resources."""

    instrument: SlabInstrument
    frames: int
    delays_ns: tuple[int, ...]
    rows: int = 1
    path_mode: str = "interleaved"

    @property
    def arms(self) -> str:
        """Return the selected physical arms in trigger order."""
        return selected_arms(self.path_mode)

    def expected_counts(self) -> dict[str, int]:
        """Monitor the inactive arm as well, requiring zero edges."""
        return {
            "sync": 2 * self.rows,
            "enc": self.frames,
            "filtered": self.frames,
            **{
                k + signal: self.frames if k in self.arms else 0
                for k in "AB"
                for signal in "tx"
            },
        }

    def __post_init__(self) -> None:
        self.instrument.require_quest_pair()
        profile = self.instrument.to_dict()
        line_limit = stage_line_limit(profile["stage"])
        if (
            type(self.frames) is not int
            or type(self.rows) is not int
            or not 1 <= self.rows <= profile["motion"]["max_native_rows"]
            or self.frames % self.rows
            or self.frames // self.rows < 2
            or (line_limit is not None and self.frames // self.rows > line_limit)
            or self.delays_ns
            != (
                (10_000, (1 + PAIR_PHASE_TICKS) * 10_000)
                if self.arms == "AB"
                else (10_000,)
            )
            or not 2 <= self.frames <= profile["motion"]["max_frames"]
        ):
            raise ValueError("Unqualified pair count or encoder delay")

    @staticmethod
    def wiring(instrument: SlabInstrument) -> list[dict[str, str]]:
        """Show the counters used for pulse widths, separate from edge counts."""
        config = instrument.to_dict()
        devices = config["daq"]["devices"]

        def name(alias: str) -> str:
            return devices[alias]["name"]

        rows = instrument.wiring()
        # Row boundaries use timestamp windows. Both spare
        # 6363 counters timestamp B exposure, including its trailing edge.
        for row in rows:
            if row["signal"] == "path_b trigger feedback":
                row["terminal"] = row["terminal"].split(",")[0]
        rows.extend(
            [
                {
                    "signal": "Filtered encoder",
                    "terminal": f"{name('waveform')}/PFI0 → {name('waveform')}/ctr2",
                },
                {
                    "signal": "Camera A exposure falling",
                    "terminal": f"{name('counter')}/PFI31 → {name('counter')}/ctr7",
                },
                {
                    "signal": "Camera B exposure falling",
                    "terminal": f"{name('sync')}/PFI8 → {name('sync')}/ctr3",
                },
            ]
        )
        return rows

    @property
    def resources(self) -> tuple[str, ...]:
        config = self.instrument.to_dict()
        return tuple(
            item["name"] + "/ctr0" for item in config["daq"]["devices"].values()
        )


def _check_exposures(t: dict[str, np.ndarray], arms: str) -> None:
    """Check 10 µs latches for trigger phase and any-row exposure width."""
    if "A" in arms and (
        np.any(np.abs(t["At"] - t["enc"] - 1) > 2)
        or np.any(np.abs(t["Ax"] - t["At"] - 3) > 3)
    ):
        raise RuntimeError("Camera A is out of phase with the encoder")
    # B's spare trigger latch measures exposure end. On its own, B
    # uses the first encoder tick with no additional phase delay.
    if arms == "B" and np.any(np.abs(t["Bx"] - t["enc"] - 4) > 4):
        raise RuntimeError("Camera B is out of phase with the encoder")
    if any(np.any(np.abs(t[k + "e"] - t[k + "x"] - 930) > 5) for k in arms):
        raise RuntimeError("Unexpected global-reset any-row window")


def _check_windows(
    t: dict[str, np.ndarray], start: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Check interleaved A-to-B and B-to-A clearances in a contiguous block."""
    phase = t["Bx"] - t["Ax"]
    if np.any(np.abs(phase - PAIR_PHASE_TICKS) > 4):
        raise RuntimeError(
            f"Camera B exposure phase differs from {PAIR_PHASE_TICKS / 100:.2f} ms"
        )
    ab = t["Bx"] - t["Ae"]
    ba = t["Ax"][1:] - t["Be"][:-1]
    for gaps, source, target, offset in ((ab, "A", "B", 0), (ba, "B", "A", 1)):
        if not gaps.size:
            continue
        index = int(gaps.argmin())
        if gaps[index] < 100:
            period = (
                f", encoder interval {(t['enc'][index + 1] - t['enc'][index]) / 100:.2f} ms"
                if offset
                else ""
            )
            raise RuntimeError(
                f"Camera exposure gap below 1 ms from {source} frame {start + index + 1} "
                f"to {target} frame {start + index + 1 + offset} ({gaps[index] / 100:.2f} ms{period})"
            )
    return phase, ab, ba


_CLOCKS = ("enc", "At", "Ax", "Ae", "Bx", "Be")
_DETAIL_LIMIT = 600


class PairTiming:
    """Consume aligned latch blocks, carrying one pair across block boundaries.

    Per-row extrema include every sample. Small scans retain the original
    trace as well. Retraces count for exposure safety but not imaging rate.
    """

    def __init__(self, frames: int, rows: int, path_mode: str = "interleaved") -> None:
        if type(rows) is not int or rows < 1 or frames < 2 * rows or frames % rows:
            raise RuntimeError("Incomplete encoder, SYNC or exposure timestamps")
        self.arms = selected_arms(path_mode)
        self.clocks = tuple(k for k in _CLOCKS if k == "enc" or k[0] in self.arms)
        self.frames, self.rows = frames, rows
        self.width = frames // rows
        self.count = 0
        self.last: dict[str, int] = {}
        self.trace: dict[str, list[int]] | None = (
            {k: [] for k in self.clocks} if frames <= _DETAIL_LIMIT else None
        )
        self.first_enc = np.zeros(rows, dtype=np.int64)
        self.last_enc = np.zeros_like(self.first_enc)
        self.last_fall = np.zeros_like(self.first_enc)
        self.ab = np.full(rows, np.inf)
        self.ba = np.full(rows, np.inf)
        self.gap_ba = np.inf
        self.min_phase, self.max_phase = np.inf, -np.inf

    @property
    def minimum_gap_ms(self) -> float | None:
        """Return the worst clearance seen so far, including retraces."""
        gap = min(self.ab.min(), self.gap_ba)
        return float(gap) / 100 if np.isfinite(gap) else None

    def append(self, ticks: dict[str, list[int]]) -> None:
        """Validate a block before admitting it into the running summary."""
        size = len(ticks["enc"])
        if (
            not size
            or self.count + size > self.frames
            or any(len(ticks[k]) != size for k in self.clocks)
        ):
            raise RuntimeError("Incomplete encoder, SYNC or exposure timestamps")
        start = self.count - int(bool(self.last))
        t = {
            k: np.asarray(
                [self.last[k], *ticks[k]] if self.last else ticks[k], dtype=np.int64
            )
            for k in self.clocks
        }
        if any(np.any(np.diff(v) <= 0) for v in t.values()):
            raise RuntimeError("Nonmonotonic NI timestamps")
        _check_exposures(t, self.arms)
        if self.arms == "AB":
            phase, ab, ba = _check_windows(t, start)
            self.min_phase = min(self.min_phase, int(phase.min()))
            self.max_phase = max(self.max_phase, int(phase.max()))
        else:
            arm = self.arms
            rise, fall = t[arm + "x"], t[arm + "e"]
            ba = rise[1:] - fall[:-1]
            if np.any(ba < 100):
                raise RuntimeError(f"Camera {arm} exposure gap below 1 ms")
        index, local = np.divmod(np.arange(start, self.count + size), self.width)
        first, end = local == 0, local == self.width - 1
        self.first_enc[index[first]] = t["enc"][first]
        self.last_enc[index[end]] = t["enc"][end]
        self.last_fall[index[end]] = t[self.arms[-1] + "e"][end]
        if self.arms == "AB":
            np.minimum.at(self.ab, index, ab)
        if ba.size:
            inside = ~first[1:]
            np.minimum.at(self.ba, index[1:][inside], ba[inside])
            self.gap_ba = min(self.gap_ba, int(ba.min()))
        self.count += size
        self.last = {k: int(v[-1]) for k, v in t.items()}
        if self.trace is not None:
            for k in self.clocks:
                self.trace[k].extend(ticks[k])

    def finish(self, sync: list[int]) -> dict[str, Any]:
        """Check all row boundaries and produce JSON-safe evidence."""
        rows = self.rows
        if len(sync) != 2 * rows or self.count != self.frames:
            raise RuntimeError("Incomplete encoder, SYNC or exposure timestamps")
        edges = np.asarray(sync, dtype=np.int64)
        if np.any(np.diff(edges) <= 0):
            raise RuntimeError("Nonmonotonic NI timestamps")
        # SYNC runs from task start. Every other counter uses the first SYNC
        # as its epoch. Require both boundaries of every row, even if missing
        # and extra pulses on adjacent rows would cancel in the batch total.
        bounds = (edges - edges[0]).reshape(rows, 2)
        lead = self.first_enc - bounds[:, 0]
        trailing = bounds[:, 1] - self.last_enc
        max_lag_ticks = ceil(100_000 * (1000 / 100_000) / 52.5)
        bad = np.flatnonzero(
            (lead <= 0)
            | (lead >= PAIR_SYNC_LIMIT_TICKS)
            | (trailing < -1)
            | (trailing > max_lag_ticks)
        )
        if len(bad):
            i = int(bad[0])
            raise RuntimeError(
                "SYNC does not bracket the encoder train at the qualified cadence: "
                f"row {i+1}, first edge {lead[i] * 10} µs, trailing lag {trailing[i] * 10} µs "
                f"(allowed -10 to {max_lag_ticks * 10} µs)"
            )
        if np.any(self.last_fall[:-1] >= bounds[1:, 0]):
            raise RuntimeError(
                f"Camera {self.arms[-1]} exposure reaches the next SYNC window"
            )
        report = dict(
            row_sync_lead_ms=(lead / 100).tolist(),
            row_sync_trailing_us=(trailing * 10).tolist(),
            row_sync_width_ms=((bounds[:, 1] - bounds[:, 0]) / 100).tolist(),
            sync_to_encoder_ms=int(self.first_enc[0]) / 100,
            sync_width_ms=int(bounds[0, 1]) / 100,
            sync_trailing_lag_us=int(trailing[0]) * 10,
            measured_combined_hz=100000
            * len(self.arms)
            * (self.frames - rows)
            / int((self.last_enc - self.first_enc).sum()),
            timing_detail="full" if self.trace is not None else "summary",
        )
        if self.arms == "AB":
            report.update(
                verified_pairs=self.count,
                min_gap_ab_ms=float(self.ab.min()) / 100,
                min_gap_ba_ms=float(self.gap_ba) / 100,
                row_min_gap_ab_ms=(self.ab / 100).tolist(),
                row_min_gap_ba_ms=(self.ba / 100).tolist(),
                phase_range_ms=[self.min_phase / 100, self.max_phase / 100],
            )
        else:
            report.update(
                verified_frames=self.count,
                min_gap_ms=self.minimum_gap_ms,
                row_min_gap_ms=(self.ba / 100).tolist(),
            )
        if rows > 1:
            report["combined_hz_including_returns"] = (
                100000
                * len(self.arms)
                * (self.frames - 1)
                / int(self.last_enc[-1] - self.first_enc[0])
            )
        if self.trace is not None:
            t = {k: np.asarray(v, dtype=np.int64) for k, v in self.trace.items()}
            report.update(
                encoder_intervals_ms=(
                    np.diff(t["enc"].reshape(rows, -1), axis=1).ravel() / 100
                ).tolist(),
            )
            if self.arms != "AB":
                report["gaps_ms"] = (
                    (t[self.arms + "x"][1:] - t[self.arms + "e"][:-1]) / 100
                ).tolist()
                return report
            report.update(
                phase_ms=((t["Bx"] - t["Ax"]) / 100).tolist(),
                gap_ab_ms=((t["Bx"] - t["Ae"]) / 100).tolist(),
                gap_ba_ms=((t["Ax"][1:] - t["Be"][:-1]) / 100).tolist(),
            )
        return report


def verify_pair_timing(
    ticks: dict[str, list[int]], frames: int, *, rows: int = 1
) -> dict[str, Any]:
    """Apply the same cross-block timing checks to an offline capture."""
    timing = PairTiming(frames, rows)
    timing.append(ticks)
    return timing.finish(ticks["sync"])


class NIPairExecutor:
    """Keep ownership through hardware stop, line release and task cleanup."""

    def __init__(
        self, program: PairProgram, *, driver: Any, release_owner: Callable[[], None]
    ) -> None:
        if driver is None:
            import nidaqmx as driver
        self.ni = driver
        self._uncertain: set[str] = set()
        self.program = program
        self.timing = PairTiming(program.frames, program.rows, program.path_mode)
        self.release_owner = release_owner
        self.tasks: dict[str, Any] = {}
        self.monitors: dict[str, Any] = {}
        self.clocks: dict[str, Any] = {}
        self.references: dict[str, str] = {}
        self.closed = False
        self.armed = False
        self.touched = False
        self.config = program.instrument.to_dict()
        self.scope = self.config["daq"].get("scope_illumination")
        self.a = self.config["paths"]["path_a"]
        self.b = self.config["paths"]["path_b"]

    def _route(self, resource: str) -> str:
        alias, suffix = resource.strip("/").split("/", 1)
        return self.config["daq"]["devices"][alias]["name"] + "/" + suffix

    def _task(self, name: str) -> Any:
        task = self.ni.Task()
        self.tasks[name] = task
        return task

    def _low(self) -> None:
        from nidaqmx.constants import LineGrouping

        lines = {"low": ("out_a", self.a["trigger"]["line"])}
        if self.program.arms == "A":
            lines["low_b"] = (
                "out_b",
                self.b["trigger"]["terminal"].replace("/PFI", "/port1/line"),
            )
        if self.scope:
            lines.update(
                low_gate_a=("out_a", self.config["daq"]["illumination_line"]),
                low_gate_b=(
                    "gate_b",
                    self.scope["path_b_terminal"].replace("/PFI", "/port1/line"),
                ),
            )
        errors = []
        for name, (owner, line) in lines.items():
            try:
                if name in self.tasks or owner in self.tasks:
                    raise RuntimeError("Previous task still reserved")
                task = self._task(name)
                task.do_channels.add_do_chan(
                    self._route(line), line_grouping=LineGrouping.CHAN_PER_LINE
                )
                if task.write(False, timeout=1) != 1:
                    raise RuntimeError("Low write unconfirmed")
                self._clear(name)
            except Exception as error:
                errors.append(f"{line}: {error}")
        if errors:
            raise RuntimeError("Cannot set pair lines low: " + ", ".join(errors))

    def _clear(self, name: str) -> None:
        """A failed DAQmx clear can lose its handle. Never retry it as proof."""
        if name in self._uncertain:
            raise RuntimeError(
                f"Unconfirmed NI clear for {name} requires external recovery"
            )
        try:
            self.tasks[name].close()
        except BaseException:
            self._uncertain.add(name)
            raise
        del self.tasks[name]

    def _start_synchronized(self, task: Any, board: str) -> None:
        """Discipline both local timebases before comparing across boards."""
        # Arming on the same SYNC aligns the origins, but free-running clocks
        # drift apart enough to exceed the phase tolerance over 600 pairs.
        task.timing.ref_clk_src = "PXIe_Clk100"
        task.timing.ref_clk_rate = 100_000_000
        task.start()
        reference = task.timing.ref_clk_src
        if (
            reference.strip("/") not in ("PXIe_Clk100", f"{board}/PXIe_Clk100")
            or task.timing.ref_clk_rate != 100_000_000
        ):
            raise RuntimeError(f"Unconfirmed PXIe_Clk100 reference on {board}")
        self.references[board] = reference

    def arm(self) -> None:
        """Arm feedback and timestamp tasks before enabling either retrigger."""
        from nidaqmx.constants import (
            AcquisitionType,
            Edge,
            Signal,
            TriggerType,
        )

        if self.tasks or self.closed:
            raise RuntimeError("NI pair cannot be rearmed")
        cfg = self.config["daq"]
        enc = "/" + self._route(cfg["encoder_terminal"])
        self.touched = True
        self._low()
        # Change detection cannot distinguish an idle low from an already
        # asserted SYNC until the next transition. Check before arming.
        native = self.config["native"]
        line = self._route(native["sync_input"])
        baseline = self._task("sync_baseline")
        try:
            baseline.di_channels.add_di_chan(line)
            if baseline.read(timeout=0.3) is not False:
                raise RuntimeError(f"Tiger SYNC must be low before arming on {line}")
        finally:
            self._clear("sync_baseline")
        monitors = {
            "enc": cfg["position"],
            "filtered": {
                "counter": "waveform/ctr2",
                "terminal": cfg["encoder_terminal"],
            },
            "At": self.a["feedback"]["trigger"],
            "Ax": self.a["feedback"]["exposure"],
            "Bt": self.b["feedback"]["trigger"],
            "Bx": self.b["feedback"]["exposure"],
        }
        for key, route in monitors.items():
            task = self._task(key)
            ch = task.ci_channels.add_ci_count_edges_chan(self._route(route["counter"]))
            ch.ci_count_edges_term = "/" + self._route(route["terminal"])
            if key == "filtered":
                ch.ci_count_edges_dig_fltr_min_pulse_width = 5.12e-6
                ch.ci_count_edges_dig_fltr_enable = True
            if ch.ci_count_edges_term.strip("/") != self._route(route["terminal"]):
                raise RuntimeError(f"Incorrect monitor terminal for {key}")
            # DAQmx reserves the reference per board, including on-demand counters.
            if key == "filtered":
                task.start()
            else:
                self._start_synchronized(
                    task, self._route(route["counter"]).split("/")[0]
                )
            self.monitors[key] = task
        sync = self._task("row")
        sync.di_channels.add_di_chan(line)
        sync.timing.cfg_change_detection_timing(
            rising_edge_chan=line,
            falling_edge_chan=line,
            sample_mode=AcquisitionType.CONTINUOUS,
            samps_per_chan=1000,
        )
        sync.export_signals.export_signal(
            Signal.CHANGE_DETECTION_EVENT, "/" + self._route(native["export_terminal"])
        )
        self._start_synchronized(sync, line.split("/")[0])
        # Counter inputs latch 100 kHz ticks relative to the same SYNC rise.
        # B's spare trigger latch is used for the falling exposure edge.
        for key, counter, source in [
            ("enc", monitors["enc"]["latched_counter"], monitors["enc"]["terminal"]),
            ("At", monitors["At"]["latched_counter"], monitors["At"]["terminal"]),
            ("Ax", monitors["Ax"]["latched_counter"], monitors["Ax"]["terminal"]),
            ("Ae", "counter/ctr7", monitors["Ax"]["terminal"]),
            ("Bx", monitors["Bx"]["latched_counter"], monitors["Bx"]["terminal"]),
            ("Be", monitors["Bt"]["latched_counter"], monitors["Bx"]["terminal"]),
            ("sync", native["timestamp_counter"], native["sample_clock"]),
        ]:
            if key != "sync" and key not in self.timing.clocks:
                continue
            task = self._task("ticks_" + key)
            ctr = self._route(counter)
            board = ctr.split("/")[0]
            task.ci_channels.add_ci_count_edges_chan(ctr).ci_count_edges_term = (
                f"/{board}/100kHzTimebase"
            )
            task.timing.cfg_samp_clk_timing(
                1000,
                source="/" + self._route(source),
                active_edge=Edge.FALLING if key.endswith("e") else Edge.RISING,
                sample_mode=AcquisitionType.CONTINUOUS,
                samps_per_chan=1000,
            )
            if key != "sync":
                arm = task.triggers.arm_start_trigger
                arm.trig_type = TriggerType.DIGITAL_EDGE
                arm.dig_edge_src = f"/{board}/PXI_Trig0"
                arm.dig_edge_edge = Edge.RISING
            self._start_synchronized(task, board)
            self.clocks[key] = task
        self._arm_outputs(enc)
        self.armed = True

    def _arm_outputs(self, enc: str) -> None:
        """Commit every output before starting the encoder-retriggered tasks."""
        from nidaqmx.constants import AcquisitionType, Level, LineGrouping, TaskMode

        a = None
        counters = []
        if "A" in self.program.arms:
            a = self._task("out_a")
            a.do_channels.add_do_chan(
                self._route(self.a["trigger"]["line"]),
                line_grouping=LineGrouping.CHAN_PER_LINE,
            )
            samples = 200
            wave = np.zeros(samples, dtype=np.bool_)
            wave[1:11] = True
            if self.scope:
                a.do_channels.add_do_chan(
                    self._route(self.config["daq"]["illumination_line"]),
                    line_grouping=LineGrouping.CHAN_PER_LINE,
                )
                gate = np.zeros_like(wave)
                first = (
                    self.program.delays_ns[0] // 1000
                    + self.scope["delay_from_trigger_us"]
                ) // 10
                gate[first : first + self.scope["width_us"] // 10] = True
                wave = np.stack((wave, gate))
            a.timing.cfg_samp_clk_timing(
                100000, sample_mode=AcquisitionType.FINITE, samps_per_chan=samples
            )
        if "B" in self.program.arms:
            # The B counter runs from ENC, including in B-only mode. Its
            # intrinsic delay then replaces the interleaved B phase.
            delay = self.program.delays_ns[-1] // 1000
            counters.append(
                (
                    "out_b",
                    self.b["trigger"]["counter"],
                    self.b["trigger"]["terminal"],
                    delay,
                    100,
                )
            )
            if self.scope:
                counters.append(
                    (
                        "gate_b",
                        self.scope["path_b_counter"],
                        self.scope["path_b_terminal"],
                        delay + self.scope["delay_from_trigger_us"],
                        self.scope["width_us"],
                    )
                )

        def commit(task: Any) -> None:
            start = task.triggers.start_trigger
            start.cfg_dig_edge_start_trig(enc)
            start.retriggerable = True
            start.dig_edge_dig_fltr_min_pulse_width = 5.12e-6
            start.dig_edge_dig_fltr_enable = True
            if task is a and a.write(wave, auto_start=False) != samples:
                raise RuntimeError("Incomplete camera A trigger waveform")
            task.control(TaskMode.TASK_COMMIT)
            if not start.retriggerable or start.dig_edge_src.strip("/") != enc.strip(
                "/"
            ):
                raise RuntimeError("Incorrect camera retrigger configuration")

        if a is not None:
            commit(a)
        for name, counter, pin, delay_us, width_us in counters:
            task = self._task(name)
            ch = task.co_channels.add_co_pulse_chan_time(
                self._route(counter),
                idle_state=Level.LOW,
                initial_delay=delay_us * 1e-6,
                low_time=0.0001,
                high_time=width_us * 1e-6,
            )
            ch.co_pulse_term = "/" + self._route(pin)
            ch.co_enable_initial_delay_on_retrigger = True
            task.timing.cfg_implicit_timing(
                sample_mode=AcquisitionType.FINITE, samps_per_chan=1
            )
            commit(task)
            if (
                not ch.co_enable_initial_delay_on_retrigger
                or not isclose(
                    ch.co_pulse_time_initial_delay, delay_us * 1e-6, abs_tol=1e-7
                )
                or not isclose(ch.co_pulse_high_time, width_us * 1e-6, abs_tol=1e-7)
                or ch.co_pulse_idle_state != Level.LOW
                or ch.co_pulse_term.strip("/") != self._route(pin)
            ):
                raise RuntimeError(f"Incorrect {name} counter timing or route")
        for name, *_ in counters:
            self.tasks[name].start()
        if a is not None:
            a.start()

    def _read_block(self, size: int) -> dict[str, list[int]]:
        return {
            k: self.clocks[k].read(number_of_samples_per_channel=size, timeout=0.3)
            for k in self.timing.clocks
        }

    def counts(self) -> dict[str, int]:
        values = {k: int(t.read(timeout=0.1)) for k, t in self.monitors.items()}
        values["sync"] = int(self.tasks["row"].in_stream.total_samp_per_chan_acquired)
        # Drain only complete pairs. The last exposure latch trails ENC
        # by nearly 20 ms. Do not wait for it on the camera polling path.
        if values.get("enc", 0) >= self.timing.count + 10:
            available = min(
                self.clocks[k].in_stream.avail_samp_per_chan for k in self.timing.clocks
            )
            if available:
                self.timing.append(self._read_block(min(available, 128)))
        return values

    def exposures_finished(self, counts: dict[str, int]) -> bool:
        """Require both SYNC edges and the last exposure end on every active path."""
        frames = self.program.frames
        return counts == self.program.expected_counts() and all(
            self.clocks[k].in_stream.total_samp_per_chan_acquired == frames
            for k in self.timing.clocks
            if k.endswith("e")
        )

    def finish(self, evidence: dict[str, Any]) -> None:
        """Stop triggers, verify the final count and persist the measured gaps."""
        self._stop_outputs()
        counts = self.counts()
        evidence["timestamp_references"] = dict(self.references)
        evidence["counts"] = counts
        if self.scope:
            # These are commanded waveforms. Only an external scope can verify
            # the delivered gates against the two common integration windows.
            evidence["programmed_scope_gates"] = {
                "path_"
                + path.lower(): dict(
                    terminal=self._route(
                        self.config["daq"]["illumination_line"]
                        if path == "A"
                        else self.scope["path_b_terminal"]
                    ),
                    delay_from_encoder_us=delay // 1000
                    + self.scope["delay_from_trigger_us"],
                    width_us=self.scope["width_us"],
                    global_exposure_connector=3,
                )
                for path, delay in zip(
                    self.program.arms,
                    self.program.delays_ns,
                )
            }
        sizes = {k: t.in_stream.avail_samp_per_chan for k, t in self.clocks.items()}
        sync = (
            self.clocks["sync"].read(
                number_of_samples_per_channel=sizes["sync"], timeout=0.3
            )
            if sizes["sync"]
            else []
        )
        evidence["sync_ticks_10us"] = sync
        if self.program.arms == "AB":
            evidence["verified_pairs"] = self.timing.count
        else:
            evidence["verified_frames"] = self.timing.count
        pending = {}
        if self.timing.trace is not None:
            pending = {
                k: (
                    self.clocks[k].read(
                        number_of_samples_per_channel=sizes[k], timeout=0.3
                    )
                    if sizes[k]
                    else []
                )
                for k in self.timing.clocks
            }
            trace = {k: self.timing.trace[k] + pending[k] for k in self.timing.clocks}
            evidence["ticks_10us"] = dict(trace, sync=sync)
            if trace["enc"]:
                evidence["sync_to_encoder_ms"] = trace["enc"][0] / 100
        elif self.timing.count:
            evidence["sync_to_encoder_ms"] = int(self.timing.first_enc[0]) / 100
        levels = (
            self.tasks["row"].read(
                number_of_samples_per_channel=counts["sync"], timeout=0.3
            )
            if counts["sync"]
            else []
        )
        evidence["sync_levels"] = levels
        if counts != self.program.expected_counts():
            raise RuntimeError(
                f"Expected {self.program.frames} encoder pulses and frames per active camera. "
                f"Encoder, SYNC or camera count mismatch: {counts}. "
                f"SYNC to first encoder pulse (ms): {evidence.get('sync_to_encoder_ms', 'unavailable')}"
            )
        if levels != [True, False] * self.program.rows:
            raise RuntimeError(
                "Expected one rising and one falling SYNC transition per row"
            )
        remaining = self.program.frames - self.timing.count
        if any(sizes[k] != remaining for k in self.timing.clocks):
            raise RuntimeError("Incomplete encoder, SYNC or exposure timestamps")
        if pending and remaining:
            self.timing.append(pending)
        while self.timing.count < self.program.frames:
            self.timing.append(
                self._read_block(min(128, self.program.frames - self.timing.count))
            )
        evidence.update(self.timing.finish(sync))
        if self.counts() != counts:
            raise RuntimeError("Late trigger or exposure during pair drain")

    def _stop_outputs(self) -> None:
        errors = []
        for name in ("gate_b", "out_a", "out_b"):
            if name in self.tasks:
                try:
                    self._clear(name)
                except Exception as error:
                    errors.append(str(error))
        if errors:
            raise RuntimeError("Cannot release camera triggers: " + ", ".join(errors))
        self.armed = False

    def close(self) -> None:
        if self.closed:
            return
        errors = []
        for key in dict.fromkeys(("gate_b", "out_a", "out_b", *reversed(self.tasks))):
            if key in self.tasks:
                try:
                    self._clear(key)
                except Exception as error:
                    errors.append(f"{key}: {error}")
        self.armed = False
        if self.touched:
            try:
                self._low()
            except Exception as error:
                errors.append(f"trigger low: {error}")
        if errors:
            raise RuntimeError("NI pair cleanup failed: " + ", ".join(errors))
        self.release_owner()
        self.closed = True
