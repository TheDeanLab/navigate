"""Electrical evidence checks use fixtures, never connected NI hardware."""

import hashlib
import json
from dataclasses import FrozenInstanceError, replace

import pytest

from navigate.model.devices.daq.encoder_qualification import (
    CaptureArtifact,
    ElectricalCase,
    EndpointCapture,
    EventTrace,
    FaultCapture,
    QualificationEvidence,
    QualificationRequirements,
    configuration_digest,
    evaluate_qualification,
)

RAW = b"instrument capture fixture; not hardware qualification"
ARTIFACTS = {"capture.bin": RAW}
DIGEST = configuration_digest({"device": "fixture", "waveform_sha256": "a" * 64})


def requirements(**changes):
    value = QualificationRequirements(
        DIGEST,
        minimum_source_interval_ns=200,
        waveform_duration_ns=100,
        rearm_margin_ns=10,
        max_launch_delay_ns=10,
        camera_delay_ns=5,
        max_camera_skew_ns=2,
        camera_pulse_width_ns=(8, 12),
        max_exposure_delay_ns=50,
        max_analog_error_v=0.01,
        off_voltage_limit_v=0.1,
        max_stop_latency_ns=20,
        off_observation_ns=30,
        illumination_terminals=("illumination-output",),
        minimum_event_count=3,
    )
    return replace(value, **changes)


def trace(terminal, ids, times, widths=()):
    return EventTrace(terminal, "scope-clock", ids, times, widths)


def endpoint(planned_frames, **changes):
    ids = tuple(range(planned_frames + 1))
    times = tuple(100 + 200 * index for index in ids)
    value = EndpointCapture(
        planned_frames,
        source=trace("encoder-input", ids, times),
        launches=trace("AO-start-observation", ids, tuple(time + 2 for time in times)),
        camera_triggers=trace(
            "camera-trigger-output",
            ids[:-1],
            tuple(time + 7 for time in times[:-1]),
            (10,) * planned_frames,
        ),
        observation_end_ns=times[-1] + 150,
        artifact_ids=("capture.bin",),
        first_waveform_complete=True,
        last_waveform_complete=True,
        analog_max_error_v=0.005,
        final_off_voltage_v=0.01,
        capture_complete=True,
        illumination_gates=(
            trace(
                "illumination-output",
                ids[:-1],
                tuple(time + 12 for time in times[:-1]),
                (20,) * planned_frames,
            ),
        ),
    )
    return replace(value, **changes)


def case(name="normal", **changes):
    ids = (0, 1, 2, 3) if name == "early" else (0, 1, 2)
    times = (100, 150, 300, 500) if name == "early" else (100, 300, 500)
    accepted = (0, 2, 3) if name == "early" else ids
    value = ElectricalCase(
        name,
        source=trace("encoder-input", ids, times),
        launches=trace("AO-start-observation", accepted, (102, 302, 502)),
        camera_triggers=trace(
            "camera-trigger-output", accepted, (107, 307, 507), (10, 10, 10)
        ),
        camera_exposures=trace("camera-exposure-output", accepted, (117, 317, 517)),
        artifact_ids=("capture.bin",),
        analog_max_error_v=0.005,
        first_waveform_complete=True,
        last_waveform_complete=True,
        final_off_voltage_v=0.01,
        extra_output_after_end=False,
        waveform_uploads=1,
        software_restarts=0,
        host_load_observed=True,
        capture_complete=True,
        endpoint_runs=(endpoint(1), endpoint(2)) if name == "first_last" else (),
    )
    return replace(value, **changes)


def fault(name="cancel", **changes):
    value = FaultCapture(
        name,
        ("capture.bin",),
        fault_time_ns=100,
        observed_start_ns=0,
        observed_end_ns=200,
        illumination_intervals_ns=((90, 110),),
        off_voltage_v=0.01,
        capture_complete=True,
    )
    return replace(value, **changes)


def evidence(**changes):
    value = QualificationEvidence(
        DIGEST,
        cases=tuple(
            case(name) for name in ("normal", "early", "first_last", "host_load")
        ),
        faults=tuple(fault(name) for name in requirements().required_faults),
        artifacts=(CaptureArtifact("capture.bin", hashlib.sha256(RAW).hexdigest()),),
        route_readbacks_match=True,
        onboard_only_readback=True,
        measurement_origin="hardware",
    )
    return replace(value, **changes)


def evaluate(value=None, limits=None, attachments=ARTIFACTS):
    return evaluate_qualification(
        requirements() if limits is None else limits,
        evidence() if value is None else value,
        artifact_bytes=attachments,
    )


def with_case(replacement):
    original = evidence()
    return replace(
        original,
        cases=tuple(
            replacement if item.name == replacement.name else item
            for item in original.cases
        ),
    )


def with_fault(replacement):
    original = evidence()
    return replace(
        original,
        faults=tuple(
            replacement if item.name == replacement.name else item
            for item in original.faults
        ),
    )


def test_complete_supplied_measurements_pass_each_independent_scope():
    report = evaluate()
    assert {result.status for result in report.scopes} == {"passed"}
    assert all(not result.findings for result in report.scopes)
    assert json.loads(json.dumps(report.to_dict()))["schema_version"] == 1
    with pytest.raises(KeyError):
        report.scope("physical_acquisition_enabled")


@pytest.mark.parametrize("origin", ["synthetic", "unverified"])
def test_synthetic_or_unverified_observations_never_qualify_hardware(origin):
    report = evaluate(evidence(measurement_origin=origin))
    assert {result.status for result in report.scopes} == {"incomplete"}


def test_configuration_hash_covers_waveforms_and_is_mapping_order_independent():
    first = {"routes": ["PFI0", "ao/SampleClock"], "waveform_sha256": "a" * 64}
    second = dict(reversed(list(first.items())))
    assert configuration_digest(first) == configuration_digest(second)
    second["waveform_sha256"] = "b" * 64
    assert configuration_digest(first) != configuration_digest(second)
    with pytest.raises(ValueError):
        configuration_digest({"rate": float("nan")})


def test_different_configuration_or_waveform_digest_fails_every_scope():
    report = evaluate(evidence(configuration_digest="b" * 64))
    assert {result.status for result in report.scopes} == {"failed"}


@pytest.mark.parametrize(
    "attachments,status",
    [(None, "incomplete"), ({}, "incomplete"), ({"capture.bin": b"changed"}, "failed")],
)
def test_missing_or_changed_capture_bytes_cannot_pass(attachments, status):
    assert {result.status for result in evaluate(attachments=attachments).scopes} == {
        status
    }


@pytest.mark.parametrize("field", ["overflow", "ambiguous"])
def test_unreliable_capture_is_incomplete_instead_of_matching_count_success(field):
    changed = case(**{field: True})
    report = evaluate(with_case(changed))
    assert report.scope("daq_electrical").status == "incomplete"
    assert report.scope("camera_acceptance").status == "incomplete"
    assert report.scope("illumination_fault_gate").status == "passed"


def test_capture_complete_flag_is_required():
    report = evaluate(with_case(case(capture_complete=None)))
    assert report.scope("daq_electrical").status == "incomplete"


def test_equal_counts_with_different_accepted_source_events_fail():
    original = case("early")
    changed = replace(
        original, camera_triggers=replace(original.camera_triggers, event_ids=(0, 1, 3))
    )
    result = evaluate(with_case(changed)).scope("daq_electrical")
    assert result.status == "failed"
    assert any("different source events" in finding for finding in result.findings)


def test_wrong_source_labels_fail_even_when_launch_and_camera_labels_agree():
    original = case("early")
    changed = replace(
        original,
        launches=replace(original.launches, event_ids=(0, 1, 3)),
        camera_triggers=replace(original.camera_triggers, event_ids=(0, 1, 3)),
    )
    result = evaluate(with_case(changed)).scope("daq_electrical")
    assert result.status == "failed"
    assert any(
        "does not match its source edge" in finding for finding in result.findings
    )


def test_overlapping_source_match_windows_are_incomplete():
    report = evaluate(limits=requirements(max_launch_delay_ns=250))
    assert report.scope("daq_electrical").status == "incomplete"
    assert any(
        "ambiguous source match" in finding
        for finding in report.scope("daq_electrical").findings
    )


@pytest.mark.parametrize("field", ["source", "launches", "camera_triggers"])
def test_missing_independent_event_stream_is_incomplete(field):
    assert (
        evaluate(with_case(case(**{field: None}))).scope("daq_electrical").status
        == "incomplete"
    )


def test_missing_camera_exposure_observations_do_not_invalidate_daq_only_result():
    original = evidence()
    changed = replace(
        original,
        cases=tuple(replace(item, camera_exposures=None) for item in original.cases),
    )
    report = evaluate(changed)
    assert report.scope("daq_electrical").status == "passed"
    assert report.scope("camera_acceptance").status == "incomplete"


def test_camera_rejection_cannot_pass_with_consecutive_remaining_images():
    original = case()
    exposures = replace(
        original.camera_exposures, event_ids=(0, 2), times_ns=(117, 517)
    )
    report = evaluate(with_case(replace(original, camera_exposures=exposures)))
    assert report.scope("daq_electrical").status == "passed"
    assert report.scope("camera_acceptance").status == "failed"


@pytest.mark.parametrize(
    "change", ["duplicate", "unordered", "unmapped_clock", "shared_terminal"]
)
def test_trace_identity_quality_is_checked(change):
    original = case()
    launch = original.launches
    if change == "duplicate":
        launch = replace(launch, event_ids=(0, 0, 2))
    elif change == "unordered":
        launch = replace(launch, times_ns=(102, 502, 302))
    elif change == "unmapped_clock":
        launch = replace(launch, clock_id="another-clock")
    else:
        launch = replace(launch, terminal=original.source.terminal)
    report = evaluate(with_case(replace(original, launches=launch)))
    assert report.scope("daq_electrical").status != "passed"


@pytest.mark.parametrize(
    "field,value",
    [
        ("first_waveform_complete", False),
        ("last_waveform_complete", False),
        ("extra_output_after_end", True),
        ("waveform_uploads", 2),
        ("software_restarts", 1),
        ("analog_max_error_v", 0.02),
        ("final_off_voltage_v", 0.2),
    ],
)
def test_waveform_fidelity_endpoints_and_arm_once_observations_are_required(
    field, value
):
    assert (
        evaluate(with_case(case(**{field: value}))).scope("daq_electrical").status
        == "failed"
    )


@pytest.mark.parametrize(
    "field",
    [
        "analog_max_error_v",
        "final_off_voltage_v",
        "first_waveform_complete",
        "last_waveform_complete",
        "extra_output_after_end",
        "waveform_uploads",
        "software_restarts",
    ],
)
def test_missing_waveform_measurement_is_incomplete(field):
    assert (
        evaluate(with_case(case(**{field: None}))).scope("daq_electrical").status
        == "incomplete"
    )


@pytest.mark.parametrize("kind", ["width", "skew", "rearm", "exposure"])
def test_measured_timing_outside_declared_limits_fails(kind):
    original = case()
    if kind == "width":
        changed = replace(
            original,
            camera_triggers=replace(original.camera_triggers, widths_ns=(20, 20, 20)),
        )
    elif kind == "skew":
        changed = replace(
            original,
            camera_triggers=replace(original.camera_triggers, times_ns=(112, 312, 512)),
        )
    elif kind == "rearm":
        changed = replace(
            original, launches=replace(original.launches, times_ns=(102, 202, 502))
        )
    else:
        changed = replace(
            original,
            camera_exposures=replace(
                original.camera_exposures, times_ns=(200, 400, 600)
            ),
        )
    report = evaluate(with_case(changed))
    assert (
        report.scope(
            "camera_acceptance" if kind == "exposure" else "daq_electrical"
        ).status
        == "failed"
    )


def test_timing_uncertainty_crossing_limit_is_incomplete():
    original = case()
    changed = replace(
        original, camera_triggers=replace(original.camera_triggers, uncertainty_ns=2)
    )
    assert evaluate(with_case(changed)).scope("daq_electrical").status == "incomplete"


@pytest.mark.parametrize("field", ["route_readbacks_match", "onboard_only_readback"])
@pytest.mark.parametrize("value,status", [(None, "incomplete"), (False, "failed")])
def test_configuration_readbacks_are_required(field, value, status):
    assert evaluate(evidence(**{field: value})).scope("daq_electrical").status == status


def test_longer_intervals_and_short_runs_do_not_qualify_a_higher_rate():
    report = evaluate(limits=requirements(minimum_event_count=1000))
    assert report.scope("daq_electrical").status == "incomplete"
    report = evaluate(limits=requirements(minimum_source_interval_ns=150))
    assert report.scope("daq_electrical").status == "incomplete"


def test_host_load_case_needs_observed_host_load():
    assert (
        evaluate(with_case(case("host_load", host_load_observed=None)))
        .scope("daq_electrical")
        .status
        == "incomplete"
    )


def test_early_case_requires_a_busy_trigger_and_matching_rejection():
    original = case()
    changed = replace(original, name="early")
    assert evaluate(with_case(changed)).scope("daq_electrical").status == "failed"


def test_close_rejected_inputs_during_idle_time_are_not_busy_rejection_evidence():
    changed = case(
        "early",
        source=trace("encoder-input", (0, 1, 2, 3, 4), (100, 300, 350, 500, 700)),
        launches=trace("AO-start-observation", (0, 3, 4), (102, 502, 702)),
        camera_triggers=trace(
            "camera-trigger-output", (0, 3, 4), (107, 507, 707), (10, 10, 10)
        ),
        camera_exposures=trace("camera-exposure-output", (0, 3, 4), (117, 517, 717)),
    )
    report = evaluate(with_case(changed)).scope("daq_electrical")
    assert report.status == "failed"
    assert any(
        "rejected while demonstrably ready" in finding for finding in report.findings
    )


def test_uncertain_rejection_at_waveform_end_does_not_prove_in_playback_rejection():
    changed = case("early")
    changed = replace(
        changed,
        source=replace(changed.source, times_ns=(100, 202, 300, 500), uncertainty_ns=1),
    )
    report = evaluate(with_case(changed)).scope("daq_electrical")
    assert report.status == "incomplete"
    assert any("no rejected source edge" in finding for finding in report.findings)


def test_exposure_labels_cannot_disambiguate_overlapping_trigger_windows():
    changed = case()
    changed = replace(
        changed,
        camera_exposures=replace(changed.camera_exposures, times_ns=(317, 517, 717)),
    )
    report = evaluate(
        with_case(changed), limits=requirements(max_exposure_delay_ns=250)
    )
    assert report.scope("daq_electrical").status == "passed"
    assert report.scope("camera_acceptance").status == "incomplete"
    assert any(
        "ambiguous event correspondence" in finding
        for finding in report.scope("camera_acceptance").findings
    )


def test_camera_trigger_labels_cannot_disambiguate_overlapping_launch_windows():
    report = evaluate(limits=requirements(max_camera_skew_ns=250)).scope(
        "daq_electrical"
    )
    assert report.status == "incomplete"
    assert any(
        "camera trigger: ambiguous event correspondence" in finding
        for finding in report.findings
    )


@pytest.mark.parametrize("missing", ["normal", "early", "first_last", "host_load"])
def test_all_required_cases_must_be_supplied(missing):
    original = evidence()
    report = evaluate(
        replace(
            original,
            cases=tuple(item for item in original.cases if item.name != missing),
        )
    )
    assert report.scope("daq_electrical").status == "incomplete"


@pytest.mark.parametrize("frame_count", [1, 2])
def test_both_single_and_two_frame_endpoint_captures_are_required(frame_count):
    changed = case("first_last", endpoint_runs=(endpoint(frame_count),))
    assert evaluate(with_case(changed)).scope("daq_electrical").status == "incomplete"


def test_false_extra_output_flag_does_not_replace_positive_extra_input_evidence():
    run = endpoint(1)
    run = replace(run, source=replace(run.source, event_ids=(0,), times_ns=(100,)))
    changed = case("first_last", endpoint_runs=(run, endpoint(2)))
    report = evaluate(with_case(changed)).scope("daq_electrical")
    assert report.status == "incomplete"
    assert any("no extra source edge" in finding for finding in report.findings)


def test_extra_camera_endpoint_event_fails_even_with_false_summary_flag():
    run = endpoint(1)
    run = replace(
        run,
        launches=trace("AO-start-observation", (0, 1), (102, 302)),
        camera_triggers=trace("camera-trigger-output", (0, 1), (107, 307), (10, 10)),
    )
    changed = case(
        "first_last", endpoint_runs=(run, endpoint(2)), extra_output_after_end=False
    )
    assert evaluate(with_case(changed)).scope("daq_electrical").status == "failed"


@pytest.mark.parametrize(
    "change",
    ["busy_input", "short_observation", "missing_analog", "missing_width", "overflow"],
)
def test_endpoint_capture_needs_complete_post_rearm_observation(change):
    run = endpoint(1)
    if change == "busy_input":
        run = replace(run, source=replace(run.source, times_ns=(100, 150)))
    elif change == "short_observation":
        run = replace(run, observation_end_ns=310)
    elif change == "missing_analog":
        run = replace(run, analog_max_error_v=None)
    elif change == "missing_width":
        run = replace(run, camera_triggers=replace(run.camera_triggers, widths_ns=()))
    else:
        run = replace(run, overflow=True)
    assert evaluate(
        with_case(case("first_last", endpoint_runs=(run, endpoint(2))))
    ).scope("daq_electrical").status == (
        "failed" if change == "busy_input" else "incomplete"
    )


def test_link_loss_evidence_does_not_substitute_for_power_loss():
    original = evidence()
    changed = replace(
        original,
        faults=tuple(item for item in original.faults if item.name != "power_loss"),
    )
    result = evaluate(changed).scope("illumination_fault_gate")
    assert result.status == "incomplete"
    assert any("power_loss" in finding for finding in result.findings)


@pytest.mark.parametrize(
    "spacing,uncertainty,status", [(100, 0, "failed"), (110, 1, "incomplete")]
)
def test_endpoint_launch_spacing_includes_rearm_and_measurement_uncertainty(
    spacing, uncertainty, status
):
    run = endpoint(2)
    run = replace(
        run,
        source=replace(run.source, times_ns=(100, 100 + spacing, 500)),
        launches=replace(
            run.launches, times_ns=(102, 102 + spacing, 502), uncertainty_ns=uncertainty
        ),
        camera_triggers=replace(run.camera_triggers, times_ns=(107, 107 + spacing)),
        illumination_gates=(
            replace(run.illumination_gates[0], times_ns=(112, 112 + spacing)),
        ),
    )
    report = evaluate(
        with_case(case("first_last", endpoint_runs=(endpoint(1), run)))
    ).scope("daq_electrical")
    assert report.status == status
    assert any(
        "endpoint_2_frames/rearm interval" in finding for finding in report.findings
    )


def test_endpoint_source_matches_must_be_unique_even_with_matching_event_labels():
    report = evaluate(limits=requirements(max_launch_delay_ns=220)).scope(
        "daq_electrical"
    )
    assert report.status == "incomplete"
    assert any(
        "endpoint_2_frames: ambiguous source match" in finding
        for finding in report.findings
    )


def test_post_budget_ao_launch_proves_probe_reached_still_armed_hardware():
    run = endpoint(1)
    run = replace(run, launches=replace(run.launches, event_ids=(0,), times_ns=(102,)))
    report = evaluate(
        with_case(case("first_last", endpoint_runs=(run, endpoint(2))))
    ).scope("daq_electrical")
    assert report.status == "failed"
    assert any("extra input while armed" in finding for finding in report.findings)


@pytest.mark.parametrize(
    "change,status",
    [
        ("missing", "incomplete"),
        ("extra", "failed"),
        ("outside", "failed"),
        ("no_widths", "incomplete"),
        ("clock", "incomplete"),
    ],
)
def test_endpoint_illumination_requires_finite_aligned_gate_measurements(
    change, status
):
    run = endpoint(1)
    gate = run.illumination_gates[0]
    if change == "missing":
        gates = ()
    elif change == "extra":
        gates = (
            replace(gate, event_ids=(0, 1), times_ns=(112, 312), widths_ns=(20, 20)),
        )
    elif change == "outside":
        gates = (replace(gate, widths_ns=(120,)),)
    elif change == "no_widths":
        gates = (replace(gate, widths_ns=()),)
    else:
        gates = (replace(gate, clock_id="another-clock"),)
    changed = case(
        "first_last",
        endpoint_runs=(replace(run, illumination_gates=gates), endpoint(2)),
    )
    assert evaluate(with_case(changed)).scope("daq_electrical").status == status


def test_endpoint_must_observe_every_programmed_illumination_line():
    report = evaluate(
        limits=requirements(
            illumination_terminals=("illumination-output", "second-illumination-output")
        )
    )
    assert report.scope("daq_electrical").status == "incomplete"


@pytest.mark.parametrize("endpoint_case", [False, True])
def test_camera_high_interval_must_end_within_its_generated_waveform(endpoint_case):
    if endpoint_case:
        run = endpoint(1)
        run = replace(
            run, camera_triggers=replace(run.camera_triggers, widths_ns=(120,))
        )
        changed = case("first_last", endpoint_runs=(run, endpoint(2)))
    else:
        changed = case()
        changed = replace(
            changed,
            camera_triggers=replace(changed.camera_triggers, widths_ns=(120, 120, 120)),
        )
    result = evaluate(
        with_case(changed), limits=requirements(camera_pulse_width_ns=(8, 200))
    ).scope("daq_electrical")
    assert result.status == "failed"
    assert any("camera fall" in finding for finding in result.findings)


def test_extra_events_remain_invalid_for_an_ordinary_acquisition_case():
    original = case()
    changed = replace(
        original,
        source=replace(
            original.source, event_ids=(0, 1, 2, 3), times_ns=(100, 300, 500, 700)
        ),
        launches=replace(
            original.launches, event_ids=(0, 1, 2, 3), times_ns=(102, 302, 502, 702)
        ),
    )
    assert evaluate(with_case(changed)).scope("daq_electrical").status == "failed"


@pytest.mark.parametrize(
    "field,value",
    [
        ("illumination_intervals_ns", ((90, 125),)),
        ("illumination_intervals_ns", ((90, 110), (160, 170))),
        ("off_voltage_v", 0.2),
    ],
)
def test_fault_light_persistence_restart_or_high_dark_voltage_fails(field, value):
    report = evaluate(with_fault(fault(**{field: value})))
    assert report.scope("illumination_fault_gate").status == "failed"
    assert report.scope("daq_electrical").status == "passed"


@pytest.mark.parametrize(
    "field,value",
    [
        ("fault_time_ns", None),
        ("observed_start_ns", None),
        ("observed_end_ns", None),
        ("off_voltage_v", None),
        ("observed_end_ns", 140),
        ("illumination_intervals_ns", ()),
        ("capture_complete", False),
        ("overflow", True),
        ("ambiguous", True),
    ],
)
def test_incomplete_fault_capture_never_certifies_shutdown(field, value):
    assert (
        evaluate(with_fault(fault(**{field: value})))
        .scope("illumination_fault_gate")
        .status
        == "incomplete"
    )


def test_missing_fault_case_leaves_illumination_scope_incomplete():
    original = evidence()
    assert (
        evaluate(replace(original, faults=original.faults[:-1]))
        .scope("illumination_fault_gate")
        .status
        == "incomplete"
    )


def test_json_round_trip_defensively_copies_all_nested_sequences():
    original = evidence()
    data = original.to_dict()
    restored = QualificationEvidence.from_dict(data)
    assert restored == original
    data["cases"][0]["source"]["times_ns"][0] = 999
    data["faults"][0]["illumination_intervals_ns"][0][0] = 999
    assert restored == original
    assert (
        QualificationRequirements.from_dict(requirements().to_dict()) == requirements()
    )
    with pytest.raises(FrozenInstanceError):
        restored.measurement_origin = "synthetic"


@pytest.mark.parametrize("kind", [QualificationRequirements, QualificationEvidence])
@pytest.mark.parametrize("version", [None, 2, True, "1"])
def test_missing_or_invalid_schema_versions_are_rejected(kind, version):
    data = (
        requirements() if kind is QualificationRequirements else evidence()
    ).to_dict()
    if version is None:
        del data["schema_version"]
    else:
        data["schema_version"] = version
    with pytest.raises(ValueError):
        kind.from_dict(data)


@pytest.mark.parametrize("location", ["top", "case", "trace", "fault", "artifact"])
def test_unknown_json_keys_are_rejected_at_every_level(location):
    data = evidence().to_dict()
    target = {
        "top": data,
        "case": data["cases"][0],
        "trace": data["cases"][0]["source"],
        "fault": data["faults"][0],
        "artifact": data["artifacts"][0],
    }[location]
    target["unexpected"] = True
    with pytest.raises(TypeError):
        QualificationEvidence.from_dict(data)


@pytest.mark.parametrize(
    "change",
    [
        {"minimum_source_interval_ns": True},
        {"rearm_margin_ns": 0},
        {"minimum_source_interval_ns": 105},
        {"max_analog_error_v": float("nan")},
        {"off_voltage_limit_v": float("inf")},
        {"camera_pulse_width_ns": (12, 8)},
        {"required_faults": ("cancel",)},
        {"minimum_event_count": 1},
        {"configuration_digest": "not-a-hash"},
    ],
)
def test_invalid_requirements_are_rejected(change):
    with pytest.raises((TypeError, ValueError)):
        requirements(**change)


def test_evidence_types_duplicate_identities_and_nonfinite_values_are_rejected():
    with pytest.raises(TypeError):
        evidence(cases="normal")
    with pytest.raises(ValueError):
        evidence(cases=(case(), case()))
    with pytest.raises(TypeError):
        case(capture_complete=1)
    with pytest.raises(ValueError):
        case(analog_max_error_v=float("nan"))
    with pytest.raises(ValueError):
        trace("input", (0, 1), (1,))
    with pytest.raises(ValueError):
        fault(illumination_intervals_ns=((10, 5),))
    with pytest.raises(TypeError):
        evaluate(attachments={"capture.bin": "not bytes"})
