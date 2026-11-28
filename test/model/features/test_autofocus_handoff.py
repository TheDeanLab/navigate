"""Stage autofocus completes analysis and motion before handing off an origin."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.model.autofocus_reference import (
    AutofocusStageReference,
    resolve_autofocus_focus,
)
from navigate.model.features.autofocus import Autofocus
from navigate.model.utils.exceptions import UserVisibleException


@pytest.fixture
def handoff_model():
    settings = {
        "coarse_selected": True,
        "coarse_range": 4,
        "coarse_step_size": 2,
        "fine_selected": False,
        "fine_range": 0,
        "fine_step_size": 1,
    }
    scope = SimpleNamespace(
        microscope_name="scope",
        current_channel=1,
        stages={"f": SimpleNamespace(stage_limits=True, f_min=90, f_max=110)},
        autofocus_stage_reference=None,
    )
    scope.prepare_channel = lambda key: setattr(scope, "current_channel", int(key[8:]))
    scope.prepare_next_channel = lambda: setattr(scope, "current_channel", 2)
    model = SimpleNamespace(
        active_microscope=scope,
        active_microscope_name="scope",
        stop_acquisition=False,
        logger=Mock(),
        event_queue=Queue(),
        configuration={
            "experiment": {
                "StageParameters": {"x": 0, "y": 0, "z": 0, "theta": 0, "f": 100},
                "MicroscopeState": {
                    "microscope_name": "scope",
                    "channels": {
                        "channel_1": {"is_selected": True, "defocus": 0},
                        "channel_2": {"is_selected": True, "defocus": 3},
                    },
                },
                "AutoFocusParameters": {"scope": {"stage": {"f": settings}}},
            }
        },
    )
    moves = []

    def move_stage(target, wait_until_done=False):
        assert wait_until_done
        scope.autofocus_stage_reference = None
        moves.append(target)
        return True

    model.move_stage = move_stage
    return model, moves, settings


def final_frame(model, *, channel=None, focus=103.0, **kwargs):
    feature = Autofocus(model, target_channel=channel, **kwargs)
    feature.pre_func_signal()
    feature.signal_id = feature.total_frame_num
    feature.autofocus_pos_queue.put(focus)
    feature.in_func_signal()
    feature.get_frames_num = feature.total_frame_num + 1
    feature.plot_data = [[101, 1], [103, 10], [105, 2]]
    feature.focus_pos = focus
    return feature


def test_handoff_waits_for_analysis_and_records_actual_untargeted_channel(
    handoff_model,
):
    model, moves, _ = handoff_model
    feature = final_frame(model)
    assert model.active_microscope.autofocus_stage_reference is None
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(feature.end_func_signal)
        try:
            assert not pending.done()
            feature.end_func_data()
            assert pending.result(timeout=2)
        finally:
            model.stop_acquisition = True
    assert moves == [{"f_abs": 103.0}]
    assert model.active_microscope.autofocus_stage_reference == AutofocusStageReference(
        "scope", "f", "channel_2", 103.0
    )
    assert feature._finalization_done.is_set()


@pytest.mark.parametrize("fit", ["robust", "spline"])
def test_fitted_result_is_moved_before_publication_and_only_once(handoff_model, fit):
    model, moves, settings = handoff_model
    settings[f"{fit}_fit"] = True
    feature = final_frame(model, channel="channel_2")
    setattr(feature, f"{fit}_autofocus", Mock(return_value=([], 104.25, 0.99)))

    feature.end_func_data()
    assert moves == [{"f_abs": 103.0}]
    assert model.active_microscope.autofocus_stage_reference is None
    feature.end_func_signal()
    feature.end_func_signal()

    assert moves == [{"f_abs": 103.0}, {"f_abs": 104.25}]
    reference = model.active_microscope.autofocus_stage_reference
    assert reference.position == 104.25
    assert reference.channel == "channel_2"
    completed = [
        event for event in model.event_queue.queue if event[0] == "autofocus_complete"
    ]
    assert len(completed) == 1
    assert completed[0][1]["focus_position"] == 104.25


@pytest.mark.parametrize("focus", [float("nan"), 120.0])
def test_invalid_fit_never_moves_or_publishes_origin(handoff_model, focus):
    model, moves, settings = handoff_model
    settings["spline_fit"] = True
    feature = final_frame(model)
    feature.spline_autofocus = Mock(return_value=([], focus, 1))
    feature.end_func_data()

    with pytest.raises(UserVisibleException):
        feature.end_func_signal()

    assert moves == [{"f_abs": 103.0}]
    assert model.active_microscope.autofocus_stage_reference is None
    assert feature._finalization_done.is_set()


def test_rejected_peak_stops_handoff(handoff_model):
    model, _, settings = handoff_model
    settings["test_significance"] = True
    feature = final_frame(model)
    feature.plot_data = [[101, 1], [103, 1], [105, 1]]
    feature.end_func_data()

    with pytest.raises(UserVisibleException, match="accepted focus"):
        feature.end_func_signal()

    assert model.active_microscope.autofocus_stage_reference is None


def test_stop_releases_waiter_and_new_scan_does_not_reuse_result(handoff_model):
    model, moves, _ = handoff_model
    feature = final_frame(model)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(feature.end_func_signal)
        model.stop_acquisition = True
        assert pending.result(timeout=2)
    assert model.active_microscope.autofocus_stage_reference is None
    assert moves == [{"f_abs": 103.0}]
    assert feature._finalization_done.is_set()

    model.stop_acquisition = False
    feature.pre_func_signal()
    assert not feature._result_ready.is_set()
    assert not feature._finalization_done.is_set()
    assert feature._result_focus is None


def test_failed_fitted_move_does_not_publish_success(handoff_model):
    model, _, settings = handoff_model
    settings["spline_fit"] = True
    feature = final_frame(model, channel="channel_2")
    feature.spline_autofocus = Mock(return_value=([], 104.0, 1))
    feature.end_func_data()
    model.move_stage = Mock(return_value=False)

    with pytest.raises(UserVisibleException, match="could not move"):
        feature.end_func_signal()

    assert model.active_microscope.autofocus_stage_reference is None
    assert not any(
        event[0] == "autofocus_complete" for event in model.event_queue.queue
    )


def test_signal_calibration_is_ready_for_stack_before_gui_processes_events(
    handoff_model,
):
    model, _, _ = handoff_model
    channels = model.configuration["experiment"]["MicroscopeState"]["channels"]
    channels["channel_2"]["defocus"] = 0
    reference = final_frame(
        model, channel="channel_1", focus=100, calibration_action="capture_reference"
    )
    reference.end_func_data()
    reference.end_func_signal()
    target = final_frame(
        model,
        channel="channel_2",
        focus=103,
        calibration_action="populate_defocus",
        reference_channel="channel_1",
    )
    target.end_func_data()
    target.end_func_signal()

    assert channels["channel_2"]["defocus"] == 3
    assert resolve_autofocus_focus(model.active_microscope, "f", 103, channels) == 100
    completed = [
        event[1]
        for event in model.event_queue.queue
        if event[0] == "autofocus_complete"
    ]
    assert len(completed) == 2
    assert all(event["calibration_applied"] for event in completed)


def data_loop_model(model, feature, *, timeout=False):
    """Connect a final autofocus frame to the real data-loop completion path."""
    from navigate.model.model import Model

    model.active_microscope.camera = SimpleNamespace(
        get_new_frame=Mock(return_value=[] if timeout else [0])
    )
    model.ask_to_pause_data_thread = False
    model.camera_wait_iterations = 1
    model.imaging_mode = "autofocus"
    model.pause_data_ready_lock = Mock(locked=Mock(return_value=False))
    frame_forwarded = Event()
    model.show_img_pipe = SimpleNamespace(
        send=lambda value: frame_forwarded.set() if value == 0 else None
    )
    model.signal_acquisition_complete = False
    model.end_acquisition = Mock()
    model.data_container = SimpleNamespace(
        end_flag=False,
        is_closed=False,
        run=lambda _: feature.end_func_data(),
    )
    model._should_drain_signal_completed_frames = lambda: False
    return Model, frame_forwarded


def test_counted_data_cleanup_waits_for_final_focus_move(handoff_model):
    model, moves, settings = handoff_model
    settings["spline_fit"] = True
    feature = final_frame(model, channel="channel_2")
    feature.spline_autofocus = Mock(return_value=([], 104.0, 1))
    Model, frame_forwarded = data_loop_model(model, feature)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(Model.run_data_process, model, 1)
        try:
            assert frame_forwarded.wait(timeout=2)
            model.end_acquisition.assert_not_called()
            assert not model.stop_acquisition
            feature.end_func_signal()
            pending.result(timeout=2)
        finally:
            model.stop_acquisition = True
    assert moves[-1] == {"f_abs": 104.0}
    model.end_acquisition.assert_called_once()


def test_camera_timeout_releases_autofocus_result_waiter(handoff_model, monkeypatch):
    model, _, _ = handoff_model
    feature = final_frame(model)
    Model, _ = data_loop_model(model, feature, timeout=True)
    monkeypatch.setattr("navigate.model.model.time.sleep", lambda _: None)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(feature.end_func_signal)
        Model.run_data_process(model, 1)
        assert pending.result(timeout=2)

    assert model.stop_acquisition
    assert model.active_microscope.autofocus_stage_reference is None
    model.end_acquisition.assert_called_once()
