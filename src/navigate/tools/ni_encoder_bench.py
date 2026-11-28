# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Explicit standalone NI bench execution and offline electrical-evidence checks.

Run only with Navigate closed and the independent inhibit wired and checked.
The default run command validates a program without importing the NI driver.
No command starts an ASI stage or qualifies the microscope acquisition mode.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from navigate.model.devices.daq.encoder_program import EncoderProgram

_MAX_JSON_BYTES = 64 * 1024 * 1024
_MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
_MAX_TOTAL_ARTIFACT_BYTES = 256 * 1024 * 1024


def _read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as source:
        value = source.read(limit + 1)
    if len(value) > limit:
        raise ValueError("Bench input exceeds the bounded input size")
    return value


def _load_json(path: Path) -> dict[str, Any]:
    value = json.loads(_read_bounded(path, _MAX_JSON_BYTES))
    if not isinstance(value, dict):
        raise TypeError("Bench JSON must contain an object")
    return value


def _save_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(path.suffix + ".partial")
    with temporary.open("w", encoding="utf-8") as output:
        json.dump(value, output, indent=2, allow_nan=False)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


class BenchCleanupError(RuntimeError):
    """Keep an unresolved executor alive and available for explicit cleanup retry."""

    def __init__(self, executor: Any, report: dict[str, Any], output: Path) -> None:
        super().__init__(
            f"NI cleanup is unconfirmed; failed execution report: {output}"
        )
        self.executor = executor
        self.report = report
        self.output_directory = output

    def retry_cleanup(self) -> bool:
        """Retry the same owner's cleanup without changing failed-run status."""
        try:
            confirmed = self.executor.close() is True
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001
            confirmed = False
            self.report["errors"].append(
                f"Cleanup retry failed: {str(exc) or type(exc).__name__}"
            )
        self.report["cleanup_confirmed"] = confirmed
        self.report["execution_complete"] = False
        try:
            _save_json(self.output_directory / "execution.json", self.report)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001
            message = (
                "Cleanup recovery report could not be saved: "
                f"{str(exc) or type(exc).__name__}"
            )
            if message not in self.report["errors"]:
                self.report["errors"].append(message)
        return confirmed


class BenchProgram(Protocol):
    """A versioned immutable program represented in a bench manifest."""

    def to_dict(self) -> dict[str, Any]:
        """Return the complete program and timing specification."""
        ...


def configuration_digest(
    program: BenchProgram, hardware: Mapping[str, Any], wiring_revision: str
) -> str:
    """Bind measured device/readback identity to the exact program and wiring."""
    if not isinstance(wiring_revision, str) or not wiring_revision.strip():
        raise ValueError("Electrical bench runs require a wiring revision")
    value = {
        "program": program.to_dict(),
        "hardware": dict(hardware),
        "wiring_revision": wiring_revision,
    }
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def recover_cleanup(error: BenchCleanupError) -> None:
    """Retain one unresolved owner while offering only possible cleanup retries."""
    print(str(error), file=sys.stderr, flush=True)
    while True:
        if getattr(error.executor, "requires_external_recovery", False) is True:
            print(
                "Native task release could not be confirmed. Keep the physical "
                "inhibit engaged and resolve the driver state before another "
                "run; this process cannot certify recovery by retrying close.",
                file=sys.stderr,
                flush=True,
            )
            return
        if not sys.stdin.isatty():
            return
        try:
            answer = input(
                "Press Enter to retry cleanup, "
                "or type exit to leave it unconfirmed: "
            )
        except (EOFError, KeyboardInterrupt):
            return
        if answer.strip().lower() == "exit":
            return
        if error.retry_cleanup():
            print("Cleanup confirmed; the recorded bench run remains failed.")
            return
        print("Cleanup is still unconfirmed.", file=sys.stderr, flush=True)


def execute_bench(
    program: EncoderProgram,
    output_directory: Path,
    *,
    wiring_revision: str,
    timeout_s: float = 30.0,
    poll_interval_s: float = 0.01,
    probe_extra_input: bool = False,
    executor_factory: Callable[..., Any] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one explicitly enabled electrical bench sweep and preserve failures.

    Parameters
    ----------
    program : EncoderProgram
        Validated physical assignments and preloaded waveforms.
    output_directory : Path
        New local artifact directory; existing runs are never overwritten.
    wiring_revision : str
        Operator's identifier for the exact wiring under test.
    timeout_s, poll_interval_s : float
        Bounded host polling settings. Hardware timing never depends on these.
    probe_extra_input : bool, optional
        Keep AO armed after the finite digital budget for an adversarial extra
        input capture. Such a probe is never a valid acquisition attempt.
    executor_factory : callable, optional
        NI executor constructor; injection is used by tests without hardware.
    monotonic, sleep : callable, optional
        Host wait functions, replaceable for deterministic harness tests.

    Returns
    -------
    dict
        Execution counts, driver readbacks, cleanup status, and configuration
        digest. Successful execution does not establish electrical qualification.

    Raises
    ------
    BenchCleanupError
        Cleanup remains unconfirmed. The exception retains the executor and
        exposes retry_cleanup(); callers must keep it until recovery succeeds.
    """
    if not isinstance(program, EncoderProgram):
        raise TypeError("Expected an EncoderProgram")
    if not isinstance(probe_extra_input, bool):
        raise TypeError("probe_extra_input must be boolean")
    configuration_digest(program, {}, wiring_revision)
    for name, value in (("timeout", timeout_s), ("poll interval", poll_interval_s)):
        if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"Bench {name} must be finite and positive")
    if poll_interval_s > timeout_s:
        raise ValueError("Poll interval cannot exceed the bench deadline")
    output_directory = Path(output_directory)
    output_directory.mkdir(parents=True, exist_ok=False)
    report: dict[str, Any] = {
        "schema_version": 1,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "program_fingerprint": program.fingerprint(),
        "wiring_revision": wiring_revision,
        "execution_complete": False,
        "endpoint_probe": probe_extra_input,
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
            from navigate.model.devices.daq.ni_encoder import NIEncoderExecutor

            executor_factory = NIEncoderExecutor
        executor = executor_factory(program)
        executor.prepare()
        if executor.hardware is None:
            raise RuntimeError("NI preparation returned no hardware identity")
        hardware = executor.hardware.to_dict()
        report["hardware"] = hardware
        report["configuration_digest"] = configuration_digest(
            program, hardware, wiring_revision
        )
        _save_json(output_directory / "execution.json", report)
        executor.arm()
        executor.enable_outputs()
        print("ARMED: supply the planned external trigger train now.", flush=True)
        deadline = monotonic() + timeout_s
        previous = monotonic()
        while True:
            status = executor.poll()
            report["status"] = status.to_dict()
            counts = {
                "position": status.position_events,
                "frame_launch": status.frame_launches,
                "camera_exposure": status.camera_exposures,
            }
            if status.errors or (
                status.do_done
                and not probe_extra_input
                and all(
                    counts[item.role] == program.expected_frames
                    for item in program.counters
                )
            ):
                break
            now = monotonic()
            if now < previous or not math.isfinite(now):
                raise RuntimeError("Bench clock did not remain monotonic")
            if now >= deadline:
                raise TimeoutError("Encoder bench deadline expired")
            sleep(min(poll_interval_s, deadline - now))
            if monotonic() <= now:
                raise RuntimeError(
                    "Bench clock did not advance during its bounded wait"
                )
            previous = now
        terminal_status = executor.finish()
        report["status"] = terminal_status.to_dict()
        report["errors"].extend(terminal_status.errors)
    except KeyboardInterrupt:
        report["errors"].append("Bench execution cancelled")
    except Exception as exc:  # noqa: BLE001 - preserve failed bench artifacts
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
        report["execution_complete"] = (
            terminal_status is not None
            and not probe_extra_input
            and not report["errors"]
            and report["cleanup_confirmed"]
            and terminal_status.do_done is True
            and terminal_status.outputs_inhibited is True
            and terminal_status.position_events == program.expected_frames
            and terminal_status.frame_launches == program.expected_frames
            and (
                not any(item.role == "camera_exposure" for item in program.counters)
                or terminal_status.camera_exposures == program.expected_frames
            )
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


def check_evidence(
    requirements_path: Path, evidence_path: Path, artifacts_directory: Path
) -> dict[str, Any]:
    """Evaluate offline captured signals with bounded, local artifact loading."""
    from navigate.model.devices.daq.encoder_qualification import (
        QualificationEvidence,
        QualificationRequirements,
        evaluate_qualification,
    )

    requirements = QualificationRequirements.from_dict(_load_json(requirements_path))
    evidence = QualificationEvidence.from_dict(_load_json(evidence_path))
    artifact_bytes = {}
    root = artifacts_directory.resolve()
    total = 0
    for artifact in evidence.artifacts:
        name = artifact.artifact_id
        if not name or Path(name).name != name or name in (".", "..") or "\\" in name:
            raise ValueError("Artifact IDs must be simple local filenames")
        path = (root / name).resolve()
        if path.parent != root:
            raise ValueError("Artifact resolves outside the selected capture directory")
        if not path.exists():
            # Missing captures are reported as incomplete by the pure checker.
            continue
        content = _read_bounded(
            path, min(_MAX_ARTIFACT_BYTES, _MAX_TOTAL_ARTIFACT_BYTES - total)
        )
        total += len(content)
        artifact_bytes[name] = content
    return evaluate_qualification(
        requirements, evidence, artifact_bytes=artifact_bytes
    ).to_dict()


def main(argv: list[str] | None = None) -> int:
    """Validate a program, explicitly execute it, or check captured evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Validate; enable hardware only explicitly")
    run.add_argument("program", type=Path)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--wiring-revision", default="")
    run.add_argument("--timeout", type=float, default=30.0)
    run.add_argument("--poll-interval", type=float, default=0.01)
    run.add_argument("--enable-outputs", action="store_true")
    run.add_argument(
        "--probe-extra-input",
        action="store_true",
        help="Keep AO armed after the finite DO budget for an N+1 endpoint capture",
    )
    check = commands.add_parser("check", help="Evaluate captured electrical evidence")
    check.add_argument("requirements", type=Path)
    check.add_argument("evidence", type=Path)
    check.add_argument("--artifacts", type=Path, required=True)
    check.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "run":
        program = EncoderProgram.from_dict(_load_json(args.program))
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
            report = execute_bench(
                program,
                args.output,
                wiring_revision=args.wiring_revision,
                timeout_s=args.timeout,
                poll_interval_s=args.poll_interval,
                probe_extra_input=args.probe_extra_input,
            )
        except BenchCleanupError as error:
            recover_cleanup(error)
            return 1
        return 0 if report["execution_complete"] else 1
    if args.output.exists():
        raise FileExistsError("An evidence report must use a new output path")
    report = check_evidence(args.requirements, args.evidence, args.artifacts)
    _save_json(args.output, report)
    print(json.dumps(report, indent=2))
    scopes = report.get("scopes", ())
    return 0 if scopes and all(scope["status"] == "passed" for scope in scopes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
