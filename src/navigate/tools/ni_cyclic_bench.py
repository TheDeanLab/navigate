# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Standalone finite cyclic NI execution with independently observed encoder timing.

Validation opens no hardware. Physical execution requires explicit output enable
and a wiring revision. It never moves a stage or enables physical slab acquisition.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from navigate.model.devices.daq.cyclic_program import CyclicProgram
from navigate.tools.ni_encoder_bench import (
    BenchCleanupError,
    _load_json,
    _save_json,
    configuration_digest,
    recover_cleanup,
)


def _observations_complete(program: CyclicProgram, status: Any) -> bool:
    counts = {
        "position": status.position_events,
        "frame_launch": status.frame_launches,
        "camera_exposure": status.camera_exposures,
    }
    return (
        status.ao_done is True
        and status.do_done is True
        and status.monitor_sample_count == program.monitor.expected_events
        and status.monitor_acquired_count == program.monitor.expected_events
        and all(
            counts[item.role]
            == (
                program.monitor.expected_events
                if item.role == "position"
                else program.expected_frames
            )
            for item in program.counters
        )
    )


def execute_cyclic_bench(
    program: CyclicProgram,
    output_directory: Path,
    *,
    wiring_revision: str,
    timeout_s: float | None = None,
    poll_interval_s: float = 0.01,
    executor_factory: Callable[..., Any] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute one bounded cyclic bench attempt and retain counts and timing.

    Parameters
    ----------
    program : CyclicProgram
        Validated finite output cycles, physical routes, and monitoring limits.
    output_directory : Path
        New directory for the exact program and execution report.
    wiring_revision : str
        Operator's identifier for the installed wiring under test.
    timeout_s : float, optional
        Host deadline including waiting for scan start. Defaults to the smaller
        of 30 seconds and the monitor's maximum arm lifetime.
    poll_interval_s : float, optional
        Host monitoring interval; output timing is entirely hardware driven.
    executor_factory : callable, optional
        Injected executor for tests. The default loads NI only when preparing.
    monotonic, sleep : callable, optional
        Host clock and wait, replaceable for deterministic tests.

    Returns
    -------
    dict
        Execution and monitoring observations. No result qualifies electrical
        timing, stage direction, calibrated coordinates, or image delivery.

    Raises
    ------
    BenchCleanupError
        Cleanup is unresolved; the exception retains the same executor for
        recovery. Native handle loss requires verified external recovery.
    """
    if not isinstance(program, CyclicProgram):
        raise TypeError("Expected a CyclicProgram")
    configuration_digest(program, {}, wiring_revision)
    maximum_s = program.monitor.max_duration_ns / 1e9
    if timeout_s is None:
        timeout_s = min(30.0, maximum_s)
    for name, value in (("timeout", timeout_s), ("poll interval", poll_interval_s)):
        if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"Bench {name} must be finite and positive")
    if timeout_s > maximum_s or poll_interval_s > timeout_s:
        raise ValueError("Bench timing exceeds its deadline or monitor lifetime")
    output_directory = Path(output_directory)
    output_directory.mkdir(parents=True, exist_ok=False)
    report: dict[str, Any] = {
        "schema_version": 1,
        "timing_mode": "cyclic",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "program_fingerprint": program.fingerprint(),
        "wiring_revision": wiring_revision,
        "execution_complete": False,
        "electrically_qualified": False,
        "hardware": None,
        "configuration_digest": None,
        "status": None,
        "errors": [],
        "cleanup_confirmed": False,
    }
    _save_json(output_directory / "program.json", program.to_dict())
    _save_json(output_directory / "execution.json", report)
    executor = None
    terminal_status = None
    artifact_error = None
    try:
        if executor_factory is None:
            from navigate.model.devices.daq.ni_cyclic import NICyclicExecutor

            executor = NICyclicExecutor(program, monotonic=monotonic)
        else:
            executor = executor_factory(program)
        executor.prepare()
        if executor.hardware is None:
            raise RuntimeError("NI preparation returned no hardware identity")
        report["hardware"] = executor.hardware.to_dict()
        report["configuration_digest"] = configuration_digest(
            program, report["hardware"], wiring_revision
        )
        _save_json(output_directory / "execution.json", report)
        previous = monotonic()
        if not math.isfinite(previous):
            raise RuntimeError("Bench clock must be finite")
        deadline = previous + timeout_s
        executor.arm()
        executor.enable_outputs()
        print(
            "ARMED: supply one scan-start edge and the encoder train now.", flush=True
        )
        while True:
            status = executor.poll()
            report["status"] = status.to_dict()
            now = monotonic()
            if not math.isfinite(now) or now < previous:
                raise RuntimeError("Bench clock did not remain monotonic")
            if now >= deadline:
                raise TimeoutError("Cyclic bench deadline expired")
            if status.errors or _observations_complete(program, status):
                break
            sleep(min(poll_interval_s, deadline - now))
            if monotonic() <= now:
                raise RuntimeError(
                    "Bench clock did not advance during its bounded wait"
                )
            previous = now
        terminal_status = executor.finish()
        report["status"] = terminal_status.to_dict()
        report["errors"].extend(terminal_status.errors)
        finished_at = monotonic()
        if not math.isfinite(finished_at) or finished_at < now:
            raise RuntimeError(
                "Bench clock did not remain monotonic during finalization"
            )
        if finished_at >= deadline:
            raise TimeoutError("Cyclic bench deadline expired during finalization")
    except KeyboardInterrupt:
        report["errors"].append("Bench execution cancelled")
    except Exception as exc:  # noqa: BLE001 - retain failed execution artifacts
        report["errors"].append(str(exc) or type(exc).__name__)
    finally:
        if executor is not None:
            try:
                report["cleanup_confirmed"] = executor.close() is True
                if not report["cleanup_confirmed"]:
                    report["errors"].append("NI cleanup remains unconfirmed")
            except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001
                report["errors"].append(
                    f"NI cleanup failed: {str(exc) or type(exc).__name__}"
                )
            try:
                observation = executor.snapshot(include_ticks=True)
                report["status"] = observation.to_dict()
                report["errors"].extend(
                    error
                    for error in observation.errors
                    if error not in report["errors"]
                )
            except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001
                report["errors"].append(
                    f"Final observation unavailable: {str(exc) or type(exc).__name__}"
                )
        report["execution_complete"] = (
            terminal_status is not None
            and not report["errors"]
            and report["cleanup_confirmed"]
            and terminal_status.outputs_inhibited is True
            and _observations_complete(program, terminal_status)
            and terminal_status.ao_samples_generated == program.total_samples
            and terminal_status.do_samples_generated == program.total_samples
            and terminal_status.monitoring is not None
            and terminal_status.monitoring.quality == "valid"
        )
        try:
            _save_json(output_directory / "execution.json", report)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001
            artifact_error = exc
    if executor is not None and not report["cleanup_confirmed"]:
        raise BenchCleanupError(executor, report, output_directory) from artifact_error
    if artifact_error is not None:
        raise artifact_error
    return report


def main(argv: list[str] | None = None) -> int:
    """Validate a cyclic program or explicitly run it on a dedicated NI bench."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--wiring-revision", default="")
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--poll-interval", type=float, default=0.01)
    parser.add_argument("--enable-outputs", action="store_true")
    args = parser.parse_args(argv)
    program = CyclicProgram.from_dict(_load_json(args.program))
    if not args.enable_outputs:
        print(
            json.dumps(
                {
                    "program_valid": True,
                    "hardware_opened": False,
                    "program_fingerprint": program.fingerprint(),
                }
            )
        )
        return 0
    try:
        report = execute_cyclic_bench(
            program,
            args.output,
            wiring_revision=args.wiring_revision,
            timeout_s=args.timeout,
            poll_interval_s=args.poll_interval,
        )
    except BenchCleanupError as error:
        recover_cleanup(error)
        return 1
    return 0 if report["execution_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
