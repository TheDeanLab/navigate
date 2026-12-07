"""The bench harness never mistakes execution or synthetic data for qualification."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from navigate.model.devices.daq.ni_encoder import NIEncoderStatus
from navigate.tools import ni_encoder_bench as bench
from test.model.devices.daq.test_encoder_program import make_program


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.now += delay


class Executor:
    def __init__(self, program, *, fail=None, done_after=1, close_result=True):
        self.program = program
        self.fail = fail
        self.done_after = done_after
        self.close_result = close_result
        self.calls = []
        self.polls = 0
        self.hardware = SimpleNamespace(
            to_dict=lambda: {"device": "FAKE_ONLY", "serial": 1}
        )
        self.status = NIEncoderStatus(
            "closed",
            position_events=program.expected_frames,
            frame_launches=program.expected_frames,
            do_done=True,
            outputs_inhibited=True,
        )

    def _call(self, name):
        self.calls.append(name)
        if name == self.fail:
            raise OSError(f"Injected {name} failure")

    def prepare(self):
        self._call("prepare")

    def arm(self):
        self._call("arm")

    def enable_outputs(self):
        self._call("enable_outputs")

    def poll(self):
        self._call("poll")
        self.polls += 1
        return replace(self.status, do_done=self.polls >= self.done_after)

    def finish(self):
        self._call("finish")
        return self.status

    def close(self):
        self._call("close")
        return self.close_result


def run_bench(tmp_path, executor, *, clock=None, **changes):
    clock = clock or Clock()
    return bench.execute_bench(
        executor.program,
        tmp_path / "capture",
        wiring_revision="fixture-A",
        executor_factory=lambda program: executor,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        timeout_s=0.3,
        poll_interval_s=0.1,
        **changes,
    )


def test_complete_mock_execution_saves_configuration_but_never_electrical_pass(
    tmp_path,
):
    executor = Executor(make_program())
    report = run_bench(tmp_path, executor)
    assert executor.calls == [
        "prepare",
        "arm",
        "enable_outputs",
        "poll",
        "finish",
        "close",
    ]
    assert report["execution_complete"]
    assert not report["electrically_qualified"]
    assert len(report["configuration_digest"]) == 64
    saved = json.loads((tmp_path / "capture" / "execution.json").read_text())
    assert saved == json.loads(json.dumps(report))
    assert json.loads(
        (tmp_path / "capture" / "program.json").read_text()
    ) == json.loads(json.dumps(executor.program.to_dict()))


@pytest.mark.parametrize(
    "method", ["prepare", "arm", "enable_outputs", "poll", "finish"]
)
def test_every_partial_execution_failure_attempts_cleanup_and_preserves_report(
    tmp_path, method
):
    executor = Executor(make_program(), fail=method)
    report = run_bench(tmp_path, executor)
    assert executor.calls[-1] == "close"
    assert report["cleanup_confirmed"]
    assert not report["execution_complete"]
    assert any(method in error for error in report["errors"])
    assert (tmp_path / "capture" / "execution.json").exists()


def test_missing_trigger_train_times_out_on_host_clock_without_retrying_hardware(
    tmp_path,
):
    executor = Executor(make_program(), done_after=10_000)
    clock = Clock()
    report = run_bench(tmp_path, executor, clock=clock)
    assert clock.now == pytest.approx(0.3)
    assert not report["execution_complete"]
    assert any("deadline" in error for error in report["errors"])
    assert executor.calls.count("arm") == 1
    assert executor.calls[-1] == "close"


@pytest.mark.parametrize("confirmed", [False, 1, "closed"])
def test_unconfirmed_cleanup_cannot_publish_execution_success(tmp_path, confirmed):
    executor = Executor(make_program(), close_result=confirmed)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run_bench(tmp_path, executor)
    report = caught.value.report
    assert not report["execution_complete"]
    assert not report["cleanup_confirmed"]
    assert caught.value.executor is executor
    executor.close_result = True
    assert caught.value.retry_cleanup()
    assert report["cleanup_confirmed"]
    assert not report["execution_complete"]
    assert json.loads((tmp_path / "capture" / "execution.json").read_text())[
        "cleanup_confirmed"
    ]


def test_close_exception_is_recorded_after_data_completion(tmp_path):
    executor = Executor(make_program(), fail="close")
    with pytest.raises(bench.BenchCleanupError) as caught:
        run_bench(tmp_path, executor)
    report = caught.value.report
    assert not report["execution_complete"]
    assert any("cleanup failed" in error for error in report["errors"])
    executor.fail = None
    assert caught.value.retry_cleanup()


def test_frozen_host_clock_cannot_leave_the_bench_loop_running_forever(tmp_path):
    clock = Clock()
    clock.sleep = lambda delay: None
    executor = Executor(make_program(), done_after=10_000)
    report = run_bench(tmp_path, executor, clock=clock)
    assert not report["execution_complete"]
    assert any("clock did not advance" in error for error in report["errors"])
    assert executor.calls[-1] == "close"


def test_camera_exposure_loopback_is_drained_after_digital_output_completes(tmp_path):
    from navigate.model.devices.daq.encoder_program import EdgeCounter

    original = make_program()
    program = replace(
        original,
        counters=(
            *original.counters,
            EdgeCounter("camera_exposure", "Dev2/ctr2", "/Dev2/PFI2"),
        ),
    )
    executor = Executor(program)
    executor.status = replace(executor.status, camera_exposures=5)

    def late_exposure():
        executor.polls += 1
        return replace(
            executor.status, camera_exposures=4 if executor.polls == 1 else 5
        )

    executor.poll = late_exposure
    clock = Clock()
    report = run_bench(tmp_path, executor, clock=clock)
    assert report["execution_complete"]
    assert executor.polls == 2
    assert clock.now == pytest.approx(0.1)


def test_endpoint_probe_keeps_analog_engine_armed_for_extra_input_after_digital_end(
    tmp_path,
):
    executor = Executor(make_program())

    def probe():
        executor.polls += 1
        if executor.polls == 1:
            return executor.status
        executor.status = replace(
            executor.status,
            position_events=6,
            errors=("Unexpected extra position edge",),
        )
        return executor.status

    executor.poll = probe
    clock = Clock()
    report = run_bench(tmp_path, executor, clock=clock, probe_extra_input=True)
    assert executor.polls == 2
    assert clock.now == pytest.approx(0.1)
    assert report["endpoint_probe"]
    assert not report["execution_complete"]
    assert not report["electrically_qualified"]
    assert report["status"]["frame_launches"] == 5
    assert report["status"]["position_events"] == 6


def test_endpoint_probe_with_no_extra_input_cannot_end_as_a_valid_acquisition(tmp_path):
    executor = Executor(make_program())
    report = run_bench(tmp_path, executor, probe_extra_input=True)
    assert not report["execution_complete"]
    assert any("deadline" in error for error in report["errors"])


@pytest.mark.parametrize(
    "changes",
    [
        {"position_events": None},
        {"frame_launches": 4},
        {"outputs_inhibited": False},
        {"do_done": False, "errors": ("bad",)},
        {"errors": ("counter mismatch",)},
    ],
)
def test_missing_or_inconsistent_execution_evidence_cannot_pass(tmp_path, changes):
    executor = Executor(make_program())
    executor.status = replace(executor.status, **changes)
    report = run_bench(tmp_path, executor)
    assert not report["execution_complete"]


def test_cancellation_preserves_a_failed_run_and_attempts_cleanup(tmp_path):
    executor = Executor(make_program())

    def interrupted():
        raise KeyboardInterrupt()

    executor.poll = interrupted
    report = run_bench(tmp_path, executor)
    assert not report["execution_complete"]
    assert report["errors"] == ["Bench execution cancelled"]
    assert executor.calls[-1] == "close"


def test_default_cli_validates_without_driver_factory_or_output_creation(
    tmp_path, monkeypatch
):
    program_path = tmp_path / "program.json"
    program_path.write_text(json.dumps(make_program().to_dict()))

    def forbidden(*args, **kwargs):
        pytest.fail("A validation command must not operate hardware")

    monkeypatch.setattr(bench, "execute_bench", forbidden)
    output = tmp_path / "no-hardware"
    assert bench.main(["run", str(program_path), "--output", str(output)]) == 0
    assert not output.exists()


def test_existing_bench_directory_is_not_overwritten_or_rearmed(tmp_path):
    executor = Executor(make_program())
    run_bench(tmp_path, executor)
    calls = list(executor.calls)
    with pytest.raises(FileExistsError):
        run_bench(tmp_path, executor)
    assert executor.calls == calls


def test_hardware_and_wiring_identity_are_included_in_qualification_binding():
    program = make_program()
    original = bench.configuration_digest(program, {"serial": 1}, "A")
    assert original != bench.configuration_digest(program, {"serial": 2}, "A")
    assert original != bench.configuration_digest(program, {"serial": 1}, "B")
    assert original != bench.configuration_digest(
        replace(program, expected_frames=10), {"serial": 1}, "A"
    )


def test_empty_wiring_revision_fails_before_any_task_or_output_creation(tmp_path):
    with pytest.raises(ValueError, match="wiring revision"):
        bench.execute_bench(make_program(), tmp_path / "unwired", wiring_revision="")
    assert not (tmp_path / "unwired").exists()


def test_finite_positive_deadlines_are_required_before_hardware(tmp_path):
    with pytest.raises(ValueError):
        bench.execute_bench(
            make_program(),
            tmp_path / "bad-time",
            wiring_revision="A",
            timeout_s=float("nan"),
        )
    assert not (tmp_path / "bad-time").exists()


def evidence_files(tmp_path, *, origin="hardware", artifact_name="capture.bin"):
    from navigate.model.devices.daq.encoder_qualification import CaptureArtifact
    from test.model.devices.daq.test_encoder_qualification import (
        RAW,
        evidence,
        requirements,
    )

    value = evidence(measurement_origin=origin)
    if artifact_name != "capture.bin":
        value = replace(
            value,
            artifacts=(CaptureArtifact(artifact_name, value.artifacts[0].sha256),),
        )
    requirements_path = tmp_path / "requirements.json"
    evidence_path = tmp_path / "evidence.json"
    requirements_path.write_text(json.dumps(requirements().to_dict()))
    evidence_path.write_text(json.dumps(value.to_dict()))
    (tmp_path / "capture.bin").write_bytes(RAW)
    return requirements_path, evidence_path


def test_offline_check_hashes_attached_captures_and_reports_independent_scopes(
    tmp_path,
):
    requirements_path, evidence_path = evidence_files(tmp_path)
    report = bench.check_evidence(requirements_path, evidence_path, tmp_path)
    assert len(report["scopes"]) == 3
    assert {scope["status"] for scope in report["scopes"]} == {"passed"}
    (tmp_path / "capture.bin").write_bytes(b"changed data")
    report = bench.check_evidence(requirements_path, evidence_path, tmp_path)
    assert {scope["status"] for scope in report["scopes"]} == {"failed"}


def test_missing_capture_remains_incomplete_in_saved_offline_report(tmp_path):
    requirements_path, evidence_path = evidence_files(tmp_path)
    (tmp_path / "capture.bin").unlink()
    output = tmp_path / "qualification.json"
    code = bench.main(
        [
            "check",
            str(requirements_path),
            str(evidence_path),
            "--artifacts",
            str(tmp_path),
            "--output",
            str(output),
        ]
    )
    assert code == 1
    assert {scope["status"] for scope in json.loads(output.read_text())["scopes"]} == {
        "incomplete"
    }


def test_synthetic_measurements_cannot_be_accepted_by_the_offline_cli(tmp_path):
    requirements_path, evidence_path = evidence_files(tmp_path, origin="synthetic")
    output = tmp_path / "qualification.json"
    assert (
        bench.main(
            [
                "check",
                str(requirements_path),
                str(evidence_path),
                "--artifacts",
                str(tmp_path),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert all(
        scope["status"] == "incomplete"
        for scope in json.loads(output.read_text())["scopes"]
    )


@pytest.mark.parametrize(
    "name", ["../capture.bin", "/capture.bin", "nested/capture.bin", "..\\capture.bin"]
)
def test_capture_attachment_names_cannot_escape_selected_directory(tmp_path, name):
    requirements_path, evidence_path = evidence_files(tmp_path, artifact_name=name)
    with pytest.raises(ValueError, match="simple local filenames"):
        bench.check_evidence(requirements_path, evidence_path, tmp_path)


def test_existing_evidence_report_is_never_overwritten(tmp_path):
    requirements_path, evidence_path = evidence_files(tmp_path)
    output = tmp_path / "qualification.json"
    output.write_text("original result")
    with pytest.raises(FileExistsError):
        bench.main(
            [
                "check",
                str(requirements_path),
                str(evidence_path),
                "--artifacts",
                str(tmp_path),
                "--output",
                str(output),
            ]
        )
    assert output.read_text() == "original result"


def test_input_limits_are_applied_to_actual_bytes_without_relying_on_stat(
    tmp_path, monkeypatch
):
    source = tmp_path / "growing.json"
    source.write_bytes(b'{"long": "a growing capture"}')
    monkeypatch.setattr(bench, "_MAX_JSON_BYTES", 8)
    with pytest.raises(ValueError, match="bounded input size"):
        bench._load_json(source)


def test_failed_result_write_does_not_discard_an_unresolved_executor(
    tmp_path, monkeypatch
):
    executor = Executor(make_program(), close_result=False)
    original = bench._save_json
    calls = []

    def disk_full(path, value):
        calls.append(path)
        if len(calls) >= 4:
            raise OSError("disk full")
        original(path, value)

    monkeypatch.setattr(bench, "_save_json", disk_full)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run_bench(tmp_path, executor)
    assert caught.value.executor is executor
    assert isinstance(caught.value.__cause__, OSError)
    assert not caught.value.retry_cleanup()
    assert caught.value.executor is executor
    assert any("could not be saved" in error for error in caught.value.report["errors"])
    monkeypatch.setattr(bench, "_save_json", original)
    executor.close_result = True
    assert caught.value.retry_cleanup()


def test_cli_retries_the_same_cleanup_owner_without_rearming_a_failed_run(
    tmp_path, monkeypatch
):
    program = make_program()
    program_path = tmp_path / "program.json"
    program_path.write_text(json.dumps(program.to_dict()))
    executor = Executor(program, close_result=False)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run_bench(tmp_path, executor)
    owner = caught.value

    def pending(*args, **kwargs):
        raise owner

    def resume(prompt):
        executor.close_result = True
        return ""

    monkeypatch.setattr(bench, "execute_bench", pending)
    monkeypatch.setattr(bench.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", resume)
    before = executor.calls.count("arm")
    assert (
        bench.main(
            [
                "run",
                str(program_path),
                "--output",
                str(tmp_path / "capture"),
                "--enable-outputs",
                "--wiring-revision",
                "A",
            ]
        )
        == 1
    )
    assert executor.calls.count("arm") == before
    assert owner.report["cleanup_confirmed"]
    assert not owner.report["execution_complete"]


@pytest.mark.parametrize("failure_during_retry", [False, True])
def test_cli_does_not_offer_noop_retry_after_native_handle_loss(
    tmp_path, monkeypatch, capsys, failure_during_retry
):
    program_path = tmp_path / "program.json"
    program_path.write_text(json.dumps(make_program().to_dict()))
    executor = Executor(make_program(), close_result=False)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run_bench(tmp_path, executor)
    owner = caught.value
    executor.requires_external_recovery = not failure_during_retry

    def unresolved(*args, **kwargs):
        raise owner

    prompts = []

    def retry_once(prompt):
        if executor.requires_external_recovery:
            pytest.fail("A lost native handle cannot be recovered by a no-op retry")
        prompts.append(prompt)
        return ""

    def lose_handle():
        executor.requires_external_recovery = True
        return False

    monkeypatch.setattr(bench, "execute_bench", unresolved)
    monkeypatch.setattr(bench.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", retry_once)
    monkeypatch.setattr(executor, "close", lose_handle)
    assert (
        bench.main(
            [
                "run",
                str(program_path),
                "--output",
                str(tmp_path / "capture"),
                "--enable-outputs",
                "--wiring-revision",
                "A",
            ]
        )
        == 1
    )
    assert len(prompts) == int(failure_during_retry)
    assert not owner.report["cleanup_confirmed"]
    assert not owner.report["execution_complete"]
    assert "cannot certify recovery" in capsys.readouterr().err


def test_interrupted_cleanup_and_retry_preserve_unresolved_executor(
    tmp_path, monkeypatch
):
    executor = Executor(make_program())

    def interrupt():
        raise KeyboardInterrupt

    monkeypatch.setattr(executor, "close", interrupt)
    with pytest.raises(bench.BenchCleanupError) as caught:
        run_bench(tmp_path, executor)
    assert caught.value.executor is executor
    assert "KeyboardInterrupt" in " ".join(caught.value.report["errors"])
    assert not caught.value.retry_cleanup()
    assert caught.value.executor is executor
    monkeypatch.setattr(executor, "close", lambda: True)
    assert caught.value.retry_cleanup()
    assert not caught.value.report["execution_complete"]
