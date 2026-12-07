"""The GUI may query camera capabilities immediately after receiving stop."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.model.model import Model


@pytest.mark.parametrize("data_thread", [True, False])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_capture_stop_notification_follows_camera_cleanup(data_thread, cleanup_fails):
    events = []
    pause_lock = threading.Lock()
    pause_lock.acquire()

    def cleanup():
        if data_thread:
            assert not pause_lock.locked()
        events.append("close_camera")
        if cleanup_fails:
            raise RuntimeError("cleanup failed")

    model = SimpleNamespace(
        camera_wait_iterations=1,
        stop_acquisition=True,
        _should_drain_signal_completed_frames=lambda: False,
        pause_data_ready_lock=pause_lock,
        logger=Mock(),
        end_acquisition=cleanup,
        show_img_pipe=SimpleNamespace(send=lambda value: events.append(value)),
        signal_container=SimpleNamespace(end_flag=True),
        is_data_thread_on=data_thread,
        available_image_count=0,
        imaging_mode="single",
    )
    run = Model.run_data_process if data_thread else Model.run_acquisition
    if cleanup_fails:
        with pytest.raises(RuntimeError, match="cleanup failed"):
            run(model)
    else:
        run(model)
    assert events == ["close_camera", "stop"]


@pytest.mark.parametrize("where", ["read", "processing"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_receive_failure_cleans_up_and_preserves_original(where, cleanup_fails):
    events = []
    original = RuntimeError("original " + where)
    camera = SimpleNamespace(
        get_new_frame=Mock(
            side_effect=original if where == "read" else None, return_value=[0]
        ),
        request_acquisition_stop=lambda: events.append("cancel"),
    )
    lock = threading.Lock()
    lock.acquire()

    def cleanup():
        assert not lock.locked()
        events.append("cleanup")
        if cleanup_fails:
            raise ValueError("secondary cleanup failure")

    model = SimpleNamespace(
        camera_wait_iterations=2,
        stop_acquisition=False,
        _should_drain_signal_completed_frames=lambda: False,
        pause_data_ready_lock=lock,
        pause_data_event=threading.Event(),
        ask_to_pause_data_thread=False,
        logger=Mock(),
        active_microscope=SimpleNamespace(camera=camera),
        end_acquisition=cleanup,
        show_img_pipe=SimpleNamespace(send=events.append),
        event_queue=Mock(),
    )
    process = Mock(side_effect=original) if where == "processing" else None
    with pytest.raises(RuntimeError) as caught:
        Model.run_data_process(model, data_func=process)
    assert caught.value is original
    assert events.count("cleanup") == events.count("stop") == 1
    assert events.index("cancel") < events.index("cleanup") < events.index("stop")
    assert model.stop_send_signal and model.pause_data_event.is_set()


def test_synchronous_failure_has_same_cleanup_guarantee():
    events = []
    failure = RuntimeError("trigger failure")
    model = SimpleNamespace(
        is_data_thread_on=False,
        signal_container=SimpleNamespace(end_flag=False, is_closed=False),
        stop_send_signal=False,
        stop_acquisition=False,
        snap_image=Mock(side_effect=failure),
        logger=Mock(),
        active_microscope=SimpleNamespace(
            camera=SimpleNamespace(
                request_acquisition_stop=lambda: events.append("cancel")
            )
        ),
        end_acquisition=lambda: events.append("cleanup"),
        show_img_pipe=SimpleNamespace(send=events.append),
    )
    with pytest.raises(RuntimeError) as caught:
        Model.run_acquisition(model)
    assert caught.value is failure
    assert events[-2:] == ["cleanup", "stop"]


def test_secondary_read_failure_cancels_active_cameras():
    events = []
    failure = RuntimeError("secondary read")
    primary = SimpleNamespace(
        camera=SimpleNamespace(
            request_acquisition_stop=lambda: events.append("primary cancel")
        )
    )
    secondary = SimpleNamespace(
        camera=SimpleNamespace(
            get_new_frame=Mock(side_effect=failure),
            request_acquisition_stop=lambda: events.append("secondary cancel"),
            close_image_series=lambda: events.append("secondary close"),
        )
    )
    model = SimpleNamespace(
        stop_acquisition=False,
        active_microscope=primary,
        virtual_microscopes={"other": secondary},
        logger=Mock(),
    )
    with pytest.raises(RuntimeError, match="secondary read"):
        Model.simplified_data_process(
            model, secondary, SimpleNamespace(send=events.append)
        )
    assert model.stop_acquisition
    assert events == ["primary cancel", "secondary cancel", "secondary close", "stop"]


def test_stop_cancels_camera_wait_before_joining_signal_worker():
    events = []
    model = SimpleNamespace(
        data_buffer=[object()],
        stop_acquisition=False,
        active_microscope=SimpleNamespace(
            camera=SimpleNamespace(
                request_acquisition_stop=lambda: events.append("cancel")
            )
        ),
        signal_container=SimpleNamespace(end_flag=False),
        signal_thread=SimpleNamespace(join=lambda: events.append("signal join")),
        data_thread=SimpleNamespace(join=lambda: events.append("data join")),
        is_data_thread_on=True,
        resume_data_thread=lambda: events.append("resume"),
        end_acquisition=lambda: events.append("cleanup"),
        stop_stage=lambda: events.append("stop stage"),
    )
    Model.run_command(model, "stop")
    assert events == [
        "cancel",
        "signal join",
        "resume",
        "data join",
        "cleanup",
        "stop stage",
    ]


@pytest.mark.parametrize("fails", [False, True])
def test_microscope_termination_explicitly_releases_shared_camera(fails):
    from navigate.model.microscope import Microscope
    from navigate.model.devices.device_types import SharedCameraDevice

    class Camera(SharedCameraDevice):
        def __init__(self):
            self.close_camera = Mock(
                side_effect=RuntimeError("close failed") if fails else None
            )

    camera = Camera()
    microscope = SimpleNamespace(
        camera=camera,
        daq=None,
        remote_focus=None,
        shutter=None,
        zoom=None,
        filter_wheel={},
        galvo={},
        laser={},
        stages_list=[],
    )
    if fails:
        with pytest.raises(RuntimeError, match="close failed"):
            Microscope.terminate(microscope)
    else:
        Microscope.terminate(microscope)
    camera.close_camera.assert_called_once()
