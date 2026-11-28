"""Exercise autofocus and stack handoffs through the production worker loops."""

from __future__ import annotations

from queue import Empty, Queue
import threading
from types import MethodType
from unittest.mock import Mock

import numpy as np
import pytest

from navigate.model.autofocus_reference import AutofocusStageReference
from navigate.model.features.autofocus import Autofocus
from navigate.model.features.common_features import ZStackAcquisition
from navigate.model.features.feature_container import load_features
from navigate.model.model import Model
from test.model.features.test_stack_channel_focus import make_acquisition


def worker_model(monkeypatch: pytest.MonkeyPatch) -> tuple:
    """Attach a queue camera to real signal/data loops and recording devices."""
    model, state, stage, events = make_acquisition(
        offsets=(0.0, 0.0), focus_start=-1.0, focus_end=3.0
    )
    stage.actual_positions["f"] = 100.0
    stage.stage_limits = False
    experiment = model.configuration["experiment"]
    experiment["StageParameters"].update(stage.actual_positions)
    experiment["AutoFocusParameters"] = {
        "scope": {
            "stage": {
                "f": {
                    "coarse_selected": True,
                    "coarse_range": 6.0,
                    "coarse_step_size": 1.0,
                    "fine_selected": False,
                    "fine_range": 2.0,
                    "fine_step_size": 1.0,
                }
            }
        }
    }
    for method in (
        "snap_image",
        "run_acquisition",
        "run_data_process",
        "end_acquisition",
        "_should_drain_signal_completed_frames",
    ):
        setattr(model, method, MethodType(getattr(Model, method), model))
    model.camera_wait_iterations = 30
    model.ask_to_pause_data_thread = False
    model.pause_data_ready_lock = threading.Lock()
    model.pause_data_event = threading.Event()
    model.show_img_pipe = Mock()
    model.stop_send_signal = False
    model.signal_acquisition_complete = False
    model.imaging_mode = "customized"
    model.number_of_frames = 64
    model.available_image_count = 0
    model.data_buffer = np.zeros((64, 4, 4), dtype=float)
    model.data_buffer_positions = np.zeros((64, 5), dtype=float)
    model.plugin_acquisition_modes = {}
    model.is_acquiring = True
    model.active_microscope.laser["488"].turn_on = Mock()
    frames = Queue()

    def trigger(wait_until_done: bool = True) -> None:
        index = model.frame_id
        channel = model.active_microscope.current_channel
        focus = stage.actual_positions["f"]
        model.data_buffer[index, 0, :2] = (focus, channel)
        node = model.signal_container.curr_node.node_name
        events.append(("camera", node, index, channel, focus))
        frames.put([index])

    def get_frame() -> list[int]:
        try:
            return frames.get(timeout=0.05)
        except Empty:
            return []

    def focus_metric(input_array: np.ndarray, **kwargs) -> np.ndarray:
        focus, channel = input_array[0, :2]
        peak = 100.0 if channel == 1 else 103.0
        return np.array([100.0 - (focus - peak) ** 2])

    model.active_microscope.daq.run_acquisition = trigger
    model.active_microscope.camera.get_new_frame = get_frame
    monkeypatch.setattr(
        "navigate.model.features.autofocus.fast_normalized_dct_shannon_entropy",
        focus_metric,
    )
    return model, state, stage, events


def run_workers(model, frame_count: int) -> None:
    """Bound worker lifetime so a broken handoff fails instead of hanging pytest."""
    failures = []

    def run(target, *args) -> None:
        try:
            target(*args)
        except BaseException as error:
            failures.append(error)
            model.stop_acquisition = True

    workers = [
        threading.Thread(
            target=run, args=(model.run_data_process, frame_count), daemon=True
        ),
        threading.Thread(target=run, args=(model.run_acquisition,), daemon=True),
    ]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=5)
        assert not any(
            worker.is_alive() for worker in workers
        ), "Acquisition workers deadlocked"
        assert not failures, failures
    finally:
        model.stop_acquisition = True
        for worker in workers:
            worker.join(timeout=1)


def test_calibration_to_stack_uses_completed_offsets_without_gui_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The feature containers transfer calibrated CH2 focus into both stack channels."""
    model, state, stage, events = worker_model(monkeypatch)
    features = [
        {
            "name": Autofocus,
            "args": ("stage", "f", "channel_1", "capture_reference", "channel_1"),
        },
        {
            "name": Autofocus,
            "args": ("stage", "f", "channel_2", "populate_defocus", "channel_1"),
        },
        {"name": ZStackAcquisition, "args": (True,)},
    ]
    model.signal_container, model.data_container = load_features(model, features)
    # Customized acquisition drains until the feature sequence finishes. A
    # standalone-AF frame limit here would race the stack's final restoration.
    run_workers(model, frame_count=0)
    assert state["channels"]["channel_1"]["defocus"] == 0.0
    assert state["channels"]["channel_2"]["defocus"] == 3.0
    stack_frames = [
        event
        for event in events
        if event[0] == "camera" and event[1] == "ZStackAcquisition"
    ]
    assert len([event for event in events if event[0] == "camera"]) == 24
    assert [(event[3], event[4]) for event in stack_frames] == [
        (1, 99.0),
        (2, 102.0),
        (1, 100.0),
        (2, 103.0),
        (1, 101.0),
        (2, 104.0),
        (1, 102.0),
        (2, 105.0),
    ]
    # No GUI event was dispatched while the model-side sequence ran.
    completed = []
    while not model.event_queue.empty():
        event, payload = model.event_queue.get_nowait()
        if event == "autofocus_complete":
            completed.append(payload)
        assert event != "warning", payload
    assert [result["calibration_applied"] for result in completed] == [True, True]
    assert stage.actual_positions["f"] == 103.0
    assert model.active_microscope.autofocus_stage_reference == AutofocusStageReference(
        "scope", "f", "channel_2", 103.0
    )


def test_count_limited_autofocus_waits_for_accepted_fitted_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Processing the final camera frame must precede fitted motion and cleanup."""
    model, _, stage, events = worker_model(monkeypatch)
    settings = model.configuration["experiment"]["AutoFocusParameters"]["scope"][
        "stage"
    ]["f"]
    settings["spline_fit"] = True

    def fitted_result(self: Autofocus) -> tuple:
        events.append(("analysis_complete", self.get_frames_num, self.total_frame_num))
        return [[100.0, 1.0]], 100.25, 1.0

    monkeypatch.setattr(Autofocus, "spline_autofocus", fitted_result)
    model.signal_container, model.data_container = load_features(
        model, [{"name": Autofocus, "args": ("stage", "f", "channel_1")}]
    )
    run_workers(model, frame_count=8)
    assert stage.actual_positions["f"] == 100.25
    assert model.active_microscope.autofocus_stage_reference == AutofocusStageReference(
        "scope", "f", "channel_1", 100.25
    )
    analysis_index = next(
        i for i, event in enumerate(events) if event[0] == "analysis_complete"
    )
    final_move_index = next(
        i
        for i, event in enumerate(events)
        if event[0] == "move" and event[1].get("f_abs") == 100.25
    )
    stop_index = next(i for i, event in enumerate(events) if event[0] == "stop")
    assert events[analysis_index][1:] == (8, 7)
    assert analysis_index < final_move_index < stop_index
    assert model._autofocus_finalization_event.is_set()


def test_failed_fitted_move_releases_workers_without_starting_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed fitted-position handoff releases both workers without publication."""
    model, _, stage, events = worker_model(monkeypatch)
    settings = model.configuration["experiment"]["AutoFocusParameters"]["scope"][
        "stage"
    ]["f"]
    settings["spline_fit"] = True

    def fitted_result(self: Autofocus) -> tuple:
        stage.reject_next_move = True
        return [[100.0, 1.0]], 100.25, 1.0

    monkeypatch.setattr(Autofocus, "spline_autofocus", fitted_result)
    model.signal_container, model.data_container = load_features(
        model,
        [
            {"name": Autofocus, "args": ("stage", "f", "channel_1")},
            {"name": ZStackAcquisition, "args": (True,)},
        ],
    )
    run_workers(model, frame_count=8)
    assert not any(
        event[0] == "camera" and event[1] == "ZStackAcquisition" for event in events
    )
    assert model.active_microscope.autofocus_stage_reference is None
    assert model._autofocus_finalization_event.is_set()
    received = []
    while not model.event_queue.empty():
        received.append(model.event_queue.get_nowait())
    assert not any(event == "autofocus_complete" for event, _ in received)
    assert any(
        event == "warning" and "could not move" in text for event, text in received
    )


def inline_model(monkeypatch: pytest.MonkeyPatch, scan_range: float) -> tuple:
    """Use the production inline camera-data path with realistic frame batching."""
    model, state, stage, events = worker_model(monkeypatch)
    state["channels"]["channel_2"]["defocus"] = 3.0
    model.configuration["experiment"]["AutoFocusParameters"]["scope"]["stage"]["f"][
        "coarse_range"
    ] = scan_range
    model.is_data_thread_on = False
    model.grab_image = MethodType(Model.grab_image, model)
    model.active_microscope.daq.wait_acquisition_done = Mock()
    get_one = model.active_microscope.camera.get_new_frame

    def get_batch() -> list[int]:
        frames = []
        while True:
            available = get_one()
            if not available:
                return frames
            frames.extend(available)

    model.active_microscope.camera.get_new_frame = get_batch
    return model, state, stage, events


def run_inline(model) -> None:
    """Bound the lone worker so an autofocus self-wait produces a test failure."""
    failures = []

    def run() -> None:
        try:
            model.run_acquisition()
        except BaseException as error:
            failures.append(error)

    worker = threading.Thread(target=run, daemon=True)
    try:
        worker.start()
        worker.join(timeout=5)
        assert (
            not worker.is_alive()
        ), "Inline autofocus waited for its own pending frame"
        assert not failures, failures
    finally:
        model.stop_acquisition = True
        worker.join(timeout=1)


@pytest.mark.parametrize(
    "scan_range,scan_frames,fine",
    [(5.0, 6, False), (6.0, 7, False), (5.0, 9, True), (6.0, 10, True)],
    ids=["even-coarse", "odd-coarse", "even-coarse-fine", "odd-coarse-fine"],
)
def test_inline_autofocus_processes_final_frames_before_following_stack(
    monkeypatch: pytest.MonkeyPatch, scan_range: float, scan_frames: int, fine: bool
) -> None:
    """Both scan parities complete analysis without a separate camera-data worker."""
    model, _, stage, events = inline_model(monkeypatch, scan_range)
    settings = model.configuration["experiment"]["AutoFocusParameters"]["scope"][
        "stage"
    ]["f"]
    settings["spline_fit"] = True
    settings["fine_selected"] = fine
    monkeypatch.setattr(Autofocus, "spline_autofocus", lambda self: ([], 100.25, 1.0))
    model.signal_container, model.data_container = load_features(
        model,
        [
            {"name": Autofocus, "args": ("stage", "f", "channel_1")},
            {"name": ZStackAcquisition, "args": (True,)},
        ],
    )
    run_inline(model)
    camera = [event for event in events if event[0] == "camera"]
    assert len(camera) == scan_frames + 1 + 8
    stack = [event for event in camera if event[1] == "ZStackAcquisition"]
    assert [(event[3], event[4]) for event in stack] == [
        (1, 99.25),
        (2, 102.25),
        (1, 100.25),
        (2, 103.25),
        (1, 101.25),
        (2, 104.25),
        (1, 102.25),
        (2, 105.25),
    ]
    assert stage.actual_positions["f"] == 100.25
    assert model.active_microscope.autofocus_stage_reference == AutofocusStageReference(
        "scope", "f", "channel_1", 100.25
    )


@pytest.mark.parametrize("cancel", [False, True], ids=["camera-timeout", "user-stop"])
def test_inline_autofocus_timeout_or_stop_releases_pending_analysis(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    """A missing final frame or stop must release the lone worker without a handoff."""
    model, _, _, events = inline_model(monkeypatch, 5.0)
    model.camera_wait_iterations = 1
    get_frames = model.active_microscope.camera.get_new_frame

    def final_frame() -> list[int]:
        # Six scan images succeeded. The seventh image is the final focus image
        # on which completion analysis depends.
        if len([event for event in events if event[0] == "camera"]) >= 7:
            if cancel:
                model.stop_acquisition = True
            return []
        return get_frames()

    model.active_microscope.camera.get_new_frame = final_frame
    model.signal_container, model.data_container = load_features(
        model,
        [
            {"name": Autofocus, "args": ("stage", "f", "channel_1")},
            {"name": ZStackAcquisition, "args": (True,)},
        ],
    )
    run_inline(model)
    assert model.stop_acquisition
    assert not any(
        event[0] == "camera" and event[1] == "ZStackAcquisition" for event in events
    )
    assert model.active_microscope.autofocus_stage_reference is None
    received = []
    while not model.event_queue.empty():
        received.append(model.event_queue.get_nowait())
    assert not any(event == "autofocus_complete" for event, _ in received)
    if not cancel:
        assert any(
            event == "warning" and "time out" in text for event, text in received
        )
    else:
        assert not any(event == "warning" for event, _ in received)
