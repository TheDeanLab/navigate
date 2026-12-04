"""Cyclic bench artifacts preserve independent timing evidence and failures."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from types import SimpleNamespace

import pytest

from navigate.tools import ni_cyclic_bench as bench
from test.model.devices.daq.test_cyclic_program import make_monitor, make_program
from test.tools.test_ni_encoder_bench import Clock


@dataclass(frozen=True)
class Monitoring:
    quality: str = "valid"
    raw_ticks: tuple[int, ...] = (2000, 14000, 26000, 38000, 50000)


@dataclass(frozen=True)
class Status:
    position_events: int = 5
    frame_launches: int = 5
    camera_exposures: int | None = None
    ao_done: bool = True
    do_done: bool = True
    ao_samples_generated: int = 30
    do_samples_generated: int = 30
    monitor_sample_count: int = 5
    monitor_acquired_count: int = 5
    monitoring: Monitoring = Monitoring()
    outputs_inhibited: bool = True
    errors: tuple[str, ...] = ()

    def to_dict(self):
        return asdict(self)


class Executor:
    def __init__(self, *, statuses=None, final=None, failure=None, cleanup=True):
        self.statuses = list(statuses or [Status()])
        self.final = final or self.statuses[-1]
        self.failure = failure
        self.cleanup = cleanup
        self.calls = []
        self.hardware = SimpleNamespace(to_dict=lambda: {"device": "TEST_ONLY"})

    def _call(self, name):
        self.calls.append(name)
        if self.failure == name:
            raise RuntimeError(f"injected {name}")
        if self.failure == "cancel" and name == "poll":
            raise KeyboardInterrupt

    def prepare(self):
        self._call("prepare")

    def arm(self):
        self._call("arm")

    def enable_outputs(self):
        self._call("enable_outputs")

    def poll(self):
        self._call("poll")
        if len(self.statuses) > 1:
            return self.statuses.pop(0)
        return self.statuses[0]

    def finish(self):
        self._call("finish")
        return self.final

    def close(self):
        self._call("close")
        return self.cleanup

    def snapshot(self, *, include_ticks=False):
        return self.final


def run(tmp_path, executor, *, program=None, clock=None, **changes):
    clock = clock or Clock()
    return bench.execute_cyclic_bench(
        program or make_program(),
        tmp_path / "run",
        wiring_revision="bench-A",
        executor_factory=lambda program: executor,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        **changes,
    )


def test_validation_never_opens_hardware_or_creates_output(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "program.json"
    path.write_text(json.dumps(make_program().to_dict()))

    def forbidden(*args, **kwargs):
        pytest.fail("Validation cannot open hardware")

    monkeypatch.setattr(bench, "execute_cyclic_bench", forbidden)
    output = tmp_path / "untouched"
    assert bench.main([str(path), "--output", str(output)]) == 0
    assert not output.exists()
    assert json.loads(capsys.readouterr().out)["hardware_opened"] is False


def test_complete_run_preserves_program_raw_ticks_and_never_qualifies(tmp_path):
    executor = Executor()
    report = run(tmp_path, executor)
    assert report["execution_complete"]
    assert report["cleanup_confirmed"]
    assert not report["electrically_qualified"]
    assert report["timing_mode"] == "cyclic"
    assert report["configuration_digest"]
    saved = json.loads((tmp_path / "run" / "execution.json").read_text())
    assert saved["status"]["monitoring"]["raw_ticks"] == [
        2000,
        14000,
        26000,
        38000,
        50000,
    ]
    assert saved["program_fingerprint"] == make_program().fingerprint()
    assert executor.calls == [
        "prepare",
        "arm",
        "enable_outputs",
        "poll",
        "finish",
        "close",
    ]


def test_encoder_expectation_is_independent_of_frame_count(tmp_path):
    program = make_program(monitor=make_monitor(expected_events=7, interval_ns=400_000))
    status = replace(
        Status(), position_events=7, monitor_sample_count=7, monitor_acquired_count=7
    )
    report = run(tmp_path, Executor(final=status, statuses=[status]), program=program)
    assert report["execution_complete"]
    assert report["status"]["position_events"] != report["status"]["frame_launches"]


def test_finite_output_waits_for_timestamp_drain_and_late_camera_feedback(tmp_path):
    from navigate.model.devices.daq.encoder_program import EdgeCounter

    base = make_program()
    program = replace(
        base,
        counters=base.counters
        + (EdgeCounter("camera_exposure", "Dev2/ctr2", "/Dev2/PFI2"),),
    )
    complete = replace(Status(), camera_exposures=5)
    executor = Executor(
        statuses=[
            replace(complete, monitor_sample_count=4),
            replace(complete, camera_exposures=4),
            complete,
        ]
    )
    assert run(tmp_path, executor, program=program)["execution_complete"]
    assert executor.calls.count("poll") == 3
    assert executor.calls.count("arm") == 1


@pytest.mark.parametrize(
    "failure", ["prepare", "arm", "enable_outputs", "poll", "finish", "cancel"]
)
def test_errors_and_cancellation_preserve_failed_artifacts_and_cleanup(
    tmp_path, failure
):
    executor = Executor(failure=failure)
    report = run(tmp_path, executor)
    assert not report["execution_complete"]
    assert report["errors"]
    assert executor.calls[-1] == "close"
    assert json.loads((tmp_path / "run" / "execution.json").read_text())["errors"]


@pytest.mark.parametrize(
    "change",
    [
        {"monitoring": Monitoring(quality="invalid")},
        {"monitoring": Monitoring(quality="incomplete")},
        {"ao_samples_generated": 29},
        {"do_samples_generated": 31},
        {"outputs_inhibited": False},
        {"errors": ("measured phase disagreement",)},
    ],
)
def test_finite_counts_alone_cannot_make_an_attempt_valid(tmp_path, change):
    report = run(tmp_path, Executor(final=replace(Status(), **change)))
    assert not report["execution_complete"]


def test_timeout_preserves_partial_capture_and_does_not_rearm(tmp_path):
    status = replace(
        Status(),
        ao_done=False,
        monitor_sample_count=2,
        monitoring=Monitoring("incomplete", (2000, 14000)),
    )
    executor = Executor(statuses=[status])
    report = run(tmp_path, executor, timeout_s=0.02)
    assert not report["execution_complete"]
    assert any("deadline" in error for error in report["errors"])
    assert executor.calls.count("arm") == 1
    assert report["status"]["monitoring"]["raw_ticks"] == (2000, 14000)


def test_timeout_exports_raw_ticks_even_when_poll_only_contains_summary(tmp_path):
    partial = replace(
        Status(),
        ao_done=False,
        monitor_sample_count=2,
        monitoring=Monitoring("incomplete", ()),
    )
    captured = replace(partial, monitoring=Monitoring("incomplete", (2000, 14000)))
    executor = Executor(statuses=[partial], final=captured)
    report = run(tmp_path, executor, timeout_s=0.02)
    assert not report["execution_complete"]
    assert report["status"]["monitoring"]["raw_ticks"] == (2000, 14000)


def test_cleanup_failure_retains_exact_owner_and_sticky_failure(tmp_path):
    executor = Executor(cleanup=False)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run(tmp_path, executor)
    assert caught.value.executor is executor
    executor.cleanup = True
    assert caught.value.retry_cleanup()
    assert not caught.value.report["execution_complete"]
    assert executor.calls.count("arm") == 1


def test_cleanup_interruption_retains_owner_raw_ticks_and_recovery(
    tmp_path, monkeypatch
):
    executor = Executor()

    def interrupt():
        raise KeyboardInterrupt

    monkeypatch.setattr(executor, "close", interrupt)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run(tmp_path, executor)
    error = caught.value
    assert error.executor is executor
    saved = json.loads((tmp_path / "run" / "execution.json").read_text())
    assert "KeyboardInterrupt" in " ".join(saved["errors"])
    assert saved["status"]["monitoring"]["raw_ticks"]
    assert not error.retry_cleanup()
    assert error.executor is executor
    monkeypatch.setattr(executor, "close", lambda: True)
    assert error.retry_cleanup()
    assert not error.report["execution_complete"]


def test_failed_report_write_does_not_discard_unresolved_hardware(
    tmp_path, monkeypatch
):
    original = bench._save_json
    calls = []

    def fail_final(path, value):
        calls.append(path)
        if len(calls) >= 4:
            raise OSError("disk full")
        original(path, value)

    monkeypatch.setattr(bench, "_save_json", fail_final)
    executor = Executor(cleanup=False)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run(tmp_path, executor)
    assert caught.value.executor is executor
    assert isinstance(caught.value.__cause__, OSError)


@pytest.mark.parametrize(
    "changes",
    [
        {"timeout_s": 2.0},
        {"timeout_s": 0.0},
        {"timeout_s": True},
        {"timeout_s": float("inf")},
        {"poll_interval_s": float("nan")},
        {"poll_interval_s": 2.0},
    ],
)
def test_invalid_wait_settings_fail_before_hardware_or_output_creation(
    tmp_path, changes
):
    executor = Executor()
    with pytest.raises(ValueError):
        run(tmp_path, executor, **changes)
    assert not executor.calls
    assert not (tmp_path / "run").exists()


def test_stalled_host_clock_cannot_loop_forever(tmp_path):
    class Stalled(Clock):
        def sleep(self, delay):
            pass

    report = run(
        tmp_path, Executor(statuses=[replace(Status(), ao_done=False)]), clock=Stalled()
    )
    assert not report["execution_complete"]
    assert any("did not advance" in error for error in report["errors"])


def test_finalization_that_overruns_the_deadline_cannot_report_success(tmp_path):
    clock = Clock()

    class SlowFinish(Executor):
        def finish(self):
            clock.now = 0.5
            return super().finish()

    report = run(tmp_path, SlowFinish(), clock=clock, timeout_s=0.1)
    assert not report["execution_complete"]
    assert report["cleanup_confirmed"]
    assert any(
        "deadline expired during finalization" in error for error in report["errors"]
    )


def test_existing_run_directory_is_never_overwritten(tmp_path):
    run(tmp_path, Executor())
    executor = Executor()
    with pytest.raises(FileExistsError):
        run(tmp_path, executor)
    assert not executor.calls


def test_cli_passes_explicit_enable_and_recovers_same_owner(tmp_path, monkeypatch):
    path = tmp_path / "program.json"
    path.write_text(json.dumps(make_program().to_dict()))
    executor = Executor(cleanup=False)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run(tmp_path, executor)
    recovered = []

    def unresolved(*args, **kwargs):
        assert kwargs["wiring_revision"] == "A"
        raise caught.value

    monkeypatch.setattr(bench, "execute_cyclic_bench", unresolved)
    monkeypatch.setattr(bench, "recover_cleanup", recovered.append)
    assert (
        bench.main(
            [
                str(path),
                "--output",
                str(tmp_path / "cli"),
                "--enable-outputs",
                "--wiring-revision",
                "A",
            ]
        )
        == 1
    )
    assert recovered == [caught.value]


@pytest.mark.parametrize("fault", [None, "phase", "read"])
def test_injected_ni_executor_runs_through_saved_bench_artifacts(tmp_path, fault):
    from test.model.devices.daq.test_ni_cyclic import (
        make_executor,
    )
    from test.model.devices.daq.test_ni_cyclic import (
        make_program as ni_program,
    )

    class AcquisitionClock(Clock):
        completed = False

        def sleep(self, delay):
            super().sleep(delay)
            if self.completed:
                return
            self.completed = True
            ticks = None
            if fault == "phase":
                ticks = (2201, 14201, 26201, 38201, 50201)
            driver.complete(ticks=ticks)
            if fault == "read":
                driver.failures.add(("encoder_monitor", "read_buffer"))

    clock = AcquisitionClock()
    program = ni_program()
    executor, driver, released, _ = make_executor(program, monotonic=clock.monotonic)
    report = run(tmp_path, executor, program=program, clock=clock)
    saved = json.loads((tmp_path / "run" / "execution.json").read_text())
    assert saved["execution_complete"] is (fault is None)
    assert not saved["electrically_qualified"]
    assert saved["status"]["monitoring"]["quality"] == (
        "valid" if fault is None else "invalid"
    )
    assert saved["hardware"]["monitor"]["timestamp_reference"] == "recognized_arm_start"
    if fault != "read":
        assert len(saved["status"]["monitoring"]["raw_ticks"]) == 5
    if fault is None:
        assert saved["status"]["monitoring"]["drained"] is True
        assert saved["status"]["monitoring"]["arm_elapsed_ns"] >= 2_500_000
    for role in ("ao", "do"):
        assert len(driver.latest[role].writes) == 1
        assert driver.events.count((role, "start")) == 1
    assert report["cleanup_confirmed"]
    assert released == [True]
