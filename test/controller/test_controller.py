from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import TYPE_CHECKING, Iterator
from unittest.mock import MagicMock, ANY, patch
import queue
import shutil
import pytest
import numpy
import multiprocessing as mp
import logging
import platform
import tkinter as tk
from logging.handlers import QueueHandler

if TYPE_CHECKING:
    from navigate.controller.controller import Controller


class _NullQueue:
    """Minimal queue-like sink for logging; avoids mp feeder threads on Windows."""

    def put(self, _):
        pass

    def put_nowait(self, _):  # QueueHandler.enqueue() uses put_nowait()
        pass

    def close(self):
        pass

    def cancel_join_thread(self):
        pass


class DummySplashScreen:
    def destroy(self):
        pass


@pytest.fixture(autouse=True)
def suppress_controller_messageboxes():
    with (
        patch(
            "navigate.controller.controller.messagebox.showwarning", return_value=None
        ),
        patch("navigate.controller.controller.messagebox.showerror", return_value=None),
    ):
        yield


def _normalize_log_setup(start_listener):
    """Call log_setup and normalize its return to (log_queue, log_listener)."""
    from navigate.log_files.log_functions import log_setup

    try:
        res = log_setup("logging.yml", logging_path=None, start_listener=start_listener)
    except Exception:
        res = None

    # Accept (queue, listener), or queue-only, or None.
    if isinstance(res, tuple) and len(res) == 2:
        return res[0], res[1]
    if res is not None and hasattr(res, "put"):
        return res, None

    # Fallbacks:
    if platform.system() == "Windows":
        # Avoid mp.Queue on Windows to prevent hangs in CI.
        return _NullQueue(), None
    # Non-Windows: a real mp.Queue is fine without a listener.
    try:
        return mp.Queue(), None
    except Exception:
        return _NullQueue(), None


def _remove_queue_handlers(target_queue=None):
    # Detach and close any QueueHandler that targets target_queue.
    def strip_handlers(logger):
        for h in list(getattr(logger, "handlers", [])):
            if isinstance(h, QueueHandler) and (
                target_queue is None or getattr(h, "queue", None) is target_queue
            ):
                try:
                    logger.removeHandler(h)
                except Exception:
                    pass
                try:
                    h.close()
                except Exception:
                    pass

    try:
        strip_handlers(logging.getLogger())
        for name, obj in logging.root.manager.loggerDict.items():
            if isinstance(obj, logging.Logger):
                strip_handlers(logging.getLogger(name))
    except Exception:
        pass


@pytest.fixture(scope="module")
def controller_root():
    """Isolated Tk root for this module to avoid shared session root side effects."""
    previous_default_root = tk._default_root
    root = tk.Tk()
    try:
        # Several view classes still construct Tk variables without an explicit
        # master. Make this isolated interpreter their default for the lifetime
        # of the controller tests.
        tk._default_root = root
        yield root
    finally:
        try:
            root.update_idletasks()
            root.update()
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass
        tk._default_root = previous_default_root


@pytest.fixture(scope="module")
def controller(
    controller_root: tk.Tk, tmp_path_factory: pytest.TempPathFactory
) -> Iterator["Controller"]:
    from navigate.controller.controller import Controller

    base_directory = Path.joinpath(
        Path(__file__).resolve().parent.parent.parent, "src", "navigate"
    )
    # Controller shutdown saves GUI settings to the loaded file. Never hand it
    # a writable path inside the source tree.
    configuration_directory = tmp_path_factory.mktemp("controller-config")
    for source in (base_directory / "config").glob("*.y*ml"):
        shutil.copy2(source, configuration_directory / source.name)

    configuration_path = Path.joinpath(configuration_directory, "configuration.yaml")
    experiment_path = Path.joinpath(configuration_directory, "experiment.yml")
    waveform_constants_path = Path.joinpath(
        configuration_directory, "waveform_constants.yml"
    )
    rest_api_path = Path.joinpath(configuration_directory, "rest_api_config.yml")
    waveform_templates_path = Path.joinpath(
        configuration_directory, "waveform_templates.yml"
    )
    gui_configuration_path = Path.joinpath(
        configuration_directory, "gui_configuration.yml"
    )
    multi_positions_path = Path.joinpath(configuration_directory, "multi_positions.yml")
    args = SimpleNamespace(synthetic_hardware=True)

    start_listener = platform.system() != "Windows"
    log_queue, log_listener = _normalize_log_setup(start_listener)

    controller = Controller(
        root=controller_root,
        splash_screen=DummySplashScreen(),
        configuration_path=configuration_path,
        experiment_path=experiment_path,
        waveform_constants_path=waveform_constants_path,
        rest_api_path=rest_api_path,
        waveform_templates_path=waveform_templates_path,
        gui_configuration_path=gui_configuration_path,
        multi_positions_path=multi_positions_path,
        log_queue=log_queue,
        args=args,
    )

    # Keep a strong reference to the real subprocess-backed model so replacing
    # controller.model below does not trigger ObjectInSubprocess finalization
    # during fixture setup.
    real_model = controller.model

    # To make sure the testcases won't hang on because of the model.event_queue
    # The changes here won't affect other testcases,
    # because the testcases from other files use DummyController
    # and DummyModel instead of this controller fixture
    controller.model = MagicMock()
    from navigate.model.devices.camera.format import CameraImageFormat

    controller.model.get_camera_image_format.return_value = CameraImageFormat()
    controller._real_model_for_cleanup = real_model
    controller.threads_pool = MagicMock()
    controller.model.get_offset_variance_maps.return_value = (None, None)

    yield controller

    try:
        controller.execute("exit")
    except (AttributeError, SystemExit):
        pass

    # Tear down the controller properly
    q = getattr(controller, "event_queue", None)
    if q is not None:
        try:
            q.close()
        except Exception:
            pass
        try:
            q.cancel_join_thread()
        except Exception:
            pass

    # Close any Pipes
    if getattr(controller, "show_img_pipe", None):
        try:
            controller.show_img_pipe.close()
        except Exception:
            pass

    # Explicitly terminate the original subprocess-backed model after tests.
    real_model = getattr(controller, "_real_model_for_cleanup", None)
    if real_model is not None:
        try:
            real_model.terminate()
        except Exception:
            pass

    try:
        controller.manager.shutdown()
    except Exception:
        pass

    # Detach QueueHandlers first so no more puts go to log_queue
    _remove_queue_handlers(log_queue)

    # Stop the queue listener (only if started)
    try:
        if start_listener and log_listener:
            try:
                log_listener.enqueue_sentinel()
            except Exception:
                pass

            try:
                log_listener.stop()
            except Exception:
                pass
    except Exception:
        pass

    # Close the logging queue and skip join on Windows
    if platform.system() == "Windows":

        try:
            log_queue.close()
        except Exception:
            pass
        try:
            log_queue.cancel_join_thread()
        except Exception:
            pass

    logging.shutdown()

    # As a last resort on Windows, hard-terminate any alive mp children
    if platform.system() == "Windows":
        try:
            children = list(mp.active_children())
            for p in children:
                try:
                    p.terminate()
                except Exception:
                    pass
            for p in children:
                try:
                    p.join(timeout=5)
                except Exception:
                    pass
        except Exception:
            pass


def test_update_buffer(controller):
    camera_parameters = controller.configuration["experiment"]["CameraParameters"]
    controller.update_buffer()
    assert controller.img_width == camera_parameters["img_x_pixels"]
    assert controller.img_height == camera_parameters["img_y_pixels"]

    # Make sure that the get_data_buffer method is not called.
    assert controller.model.get_data_buffer.called is False

    # Change the buffer size
    microscope_name = controller.configuration["experiment"]["MicroscopeState"][
        "microscope_name"
    ]
    controller.configuration["experiment"]["CameraParameters"][microscope_name][
        "img_x_pixels"
    ] = 100
    controller.configuration["experiment"]["CameraParameters"][microscope_name][
        "img_y_pixels"
    ] = 100
    controller.update_buffer()

    # Make sure that the get_data_buffer method is called.
    assert controller.model.get_data_buffer.called is True

    # Confirm that the buffer size has been updated.
    assert controller.img_width == 100
    assert controller.img_height == 100

    assert True


def test_change_microscope(controller):
    # Get the microscopes from the configuration file
    microscopes = controller.configuration["configuration"]["microscopes"]

    # Iterate through the microscopes and change the microscope
    for microscope_name in microscopes.keys():

        # Patch the configuration_controller
        controller.configuration_controller.change_microscope = MagicMock()

        # Default zoom is '0.63x'
        zoom = microscopes[microscope_name]["zoom"]["position"].keys()[0]
        controller.configuration["experiment"]["MicroscopeState"]["zoom"] = zoom

        # Change the microscope without passing the zoom
        controller.change_microscope(microscope_name)
        assert (
            controller.configuration["experiment"]["MicroscopeState"]["microscope_name"]
            == microscope_name
        )

        # Confirm that the zoom has not changed.
        assert controller.configuration["experiment"]["MicroscopeState"]["zoom"] == zoom

        # Call it and pass the zoom
        zoom = microscopes[microscope_name]["zoom"]["position"].keys()[-1]
        controller.change_microscope(microscope_name, zoom)
        assert controller.configuration["experiment"]["MicroscopeState"]["zoom"] == zoom

        # Make sure that the configuration_controller has been called.
        assert controller.configuration_controller.change_microscope.called is True

        # Have configuration controller return False
        controller.configuration_controller.change_microscope.return_value = False

        # Patch the stage controller, channels_tab_controller...
        controller.stage_controller.initialize = MagicMock()
        controller.channels_tab_controller.initialize = MagicMock()
        camera_setting_controller = controller.camera_setting_controller
        camera_setting_controller.update_camera_device_related_setting = MagicMock()
        camera_setting_controller.calculate_physical_dimensions = MagicMock()
        controller.camera_view_controller.update_snr = MagicMock()

        # Call change microscope, assert patched methods are not called
        controller.change_microscope(microscope_name)
        assert controller.stage_controller.initialize.called is False
        assert controller.channels_tab_controller.initialize.called is False
        assert (
            camera_setting_controller.update_camera_device_related_setting.called
            is False
        )
        assert camera_setting_controller.calculate_physical_dimensions.called is False
        assert controller.camera_view_controller.update_snr.called is False

        # Have configuration controller return True
        controller.configuration_controller.change_microscope.return_value = True

        # Call change microscope, assert patched methods are called
        controller.change_microscope(microscope_name)
        assert controller.stage_controller.initialize.called is True
        assert controller.channels_tab_controller.initialize.called is True
        assert (
            camera_setting_controller.update_camera_device_related_setting.called
            is True
        )
        assert camera_setting_controller.calculate_physical_dimensions.called is True
        assert controller.camera_view_controller.update_snr.called is True

        # Test waveform popup controller.
        controller.waveform_popup_controller = MagicMock()
        controller.change_microscope(microscope_name)
        assert (
            controller.waveform_popup_controller.populate_experiment_values.called
            is True
        )

        assert True


def test_change_microscope_invalid_zoom_falls_back(controller):
    microscope_name = controller.configuration_controller.microscope_list[0]
    supported_zoom = list(
        controller.configuration_controller.get_zoom_value_list(microscope_name)
    )
    fallback_zoom = supported_zoom[0]

    with (
        patch.object(
            controller.configuration_controller, "change_microscope", return_value=True
        ),
        patch.object(controller.stage_controller, "initialize"),
        patch.object(controller.channels_tab_controller, "initialize"),
        patch.object(controller.channels_tab_controller, "populate_experiment_values"),
        patch.object(
            controller.camera_setting_controller, "update_camera_device_related_setting"
        ),
        patch.object(
            controller.camera_setting_controller, "populate_experiment_values"
        ),
        patch.object(
            controller.camera_setting_controller,
            "calculate_physical_dimensions",
            return_value=True,
        ) as mock_physical_dimensions,
        patch.object(controller.camera_view_controller, "update_snr"),
        patch("navigate.controller.controller.messagebox.showwarning") as mock_warning,
    ):
        result = controller.change_microscope(microscope_name, "invalid_zoom")

    assert result is True
    assert (
        controller.configuration["experiment"]["MicroscopeState"]["microscope_name"]
        == microscope_name
    )
    assert (
        controller.configuration["experiment"]["MicroscopeState"]["zoom"]
        == fallback_zoom
    )
    mock_physical_dimensions.assert_called_once()
    mock_warning.assert_called_once()
    assert "Using" in mock_warning.call_args.kwargs["message"]


def test_change_microscope_updates_zoom_on_same_microscope(controller):
    microscope_name = controller.configuration_controller.microscope_list[0]
    supported_zoom = list(
        controller.configuration_controller.get_zoom_value_list(microscope_name)
    )
    if len(supported_zoom) < 2:
        pytest.skip("Active test microscope does not have multiple zoom values.")

    original_zoom = supported_zoom[0]
    new_zoom = supported_zoom[-1]
    controller.configuration["experiment"]["MicroscopeState"][
        "microscope_name"
    ] = microscope_name
    controller.configuration["experiment"]["MicroscopeState"]["zoom"] = original_zoom

    with (
        patch.object(
            controller.configuration_controller, "change_microscope", return_value=False
        ),
        patch.object(
            controller.configuration_controller, "microscope_name", microscope_name
        ),
        patch.object(
            controller.camera_setting_controller,
            "calculate_physical_dimensions",
            return_value=True,
        ) as mock_physical_dimensions,
    ):
        result = controller.change_microscope(microscope_name, new_zoom)

    assert result is True
    assert controller.configuration["experiment"]["MicroscopeState"]["zoom"] == new_zoom
    mock_physical_dimensions.assert_called_once()


def test_change_microscope_invalid_microscope_returns_false(controller):
    previous_microscope_name = controller.configuration["experiment"][
        "MicroscopeState"
    ]["microscope_name"]
    previous_zoom = controller.configuration["experiment"]["MicroscopeState"]["zoom"]

    with (
        patch.object(
            controller.configuration_controller, "change_microscope", return_value=False
        ),
        patch.object(
            controller.configuration_controller, "microscope_name", "different_scope"
        ),
        patch.object(
            controller.camera_setting_controller, "calculate_physical_dimensions"
        ) as mock_physical_dimensions,
        patch("navigate.controller.controller.messagebox.showwarning") as mock_warning,
    ):
        result = controller.change_microscope("missing_scope", previous_zoom)

    assert result is False
    assert (
        controller.configuration["experiment"]["MicroscopeState"]["microscope_name"]
        == previous_microscope_name
    )
    assert (
        controller.configuration["experiment"]["MicroscopeState"]["zoom"]
        == previous_zoom
    )
    mock_physical_dimensions.assert_not_called()
    mock_warning.assert_called_once()
    assert "not configured" in mock_warning.call_args.kwargs["message"]


def test_initialize_cam_view(controller):
    minmax_values = [0, 2**16 - 1]
    image_metrics = [1, 0, 0]
    controller.initialize_cam_view()

    assert (
        controller.camera_view_controller.image_palette["Min"].get() == minmax_values[0]
    )
    assert (
        controller.camera_view_controller.image_palette["Max"].get() == minmax_values[1]
    )
    assert (
        controller.camera_view_controller.image_metrics["Frames"].get()
        == image_metrics[0]
    )

    assert True


def test_populate_experiment_setting(controller):
    controller.populate_experiment_setting(in_initialize=False)
    assert True


def test_prepare_acquire_data(controller):

    # Test without warning message
    controller.set_mode_of_sub = MagicMock()
    assert controller.prepare_acquire_data() is True
    assert controller.set_mode_of_sub.called is True

    # Test with warning message. Challenging since controller is local.
    # with patch('controller.tkinter.messagebox.showerror') as mock_showerror:
    #     controller.update_experiment_setting.return_value = "Warning!"
    #     assert controller.prepare_acquire_data() is False
    #     mock_showerror.assert_called_once()

    assert True


def test_set_mode_of_sub(controller):
    modes = ["customized", "stop", "live"]

    for mode in modes:
        controller.set_mode_of_sub(mode=mode)

    assert True


def test_execute_stop_stage(controller):
    controller.threads_pool.createThread = MagicMock()
    controller.execute(command="stop_stage")
    assert controller.threads_pool.createThread.called is True

    assert True


def test_execute_move_stage_and_update_info(controller):
    positions = {"x": 51, "y": 52.0, "z": -530.3, "theta": 1, "f": 0}

    controller.execute("move_stage_and_update_info", positions)
    for axis, value in positions.items():
        assert (
            float(controller.stage_controller.widget_vals[axis].get())
            == positions[axis]
        )

    assert True


def test_execute_move_stage_and_acquire_image(controller):
    positions = {"x": 51, "y": 52.0, "z": -530.3, "theta": 1, "f": 0}
    controller.model.move_stage = MagicMock()
    controller.threads_pool.createThread = MagicMock()
    controller.execute("move_stage_and_acquire_image", positions)

    assert controller.model.move_stage.called is True

    for axis, value in positions.items():
        assert (
            float(controller.stage_controller.widget_vals[axis].get())
            == positions[axis]
        )

    assert controller.threads_pool.createThread.called is True
    assert True


def test_execute_get_stage_position(controller):
    # Set the positions in the GUI
    set_positions = {"x": 51, "y": 52.0, "z": -530.3, "theta": 1, "f": 0}
    controller.execute("move_stage_and_update_info", set_positions)

    # Get the positions from the GUI
    get_positions = controller.execute("get_stage_position")
    assert type(get_positions) is dict

    axes = ["x", "y", "z", "theta", "f"]
    for axis in axes:
        assert axis in get_positions.keys()

    # assert that get_positions is equal to set_positions
    assert get_positions == set_positions

    assert True


def test_execute_mark_position(controller):

    set_positions = {"x": 51, "y": 52.0, "z": -530.3, "theta": 1, "f": 0}
    controller.execute("mark_position", set_positions)

    # Get the positions from the multiposition table. Returns a list of lists.
    get_positions = controller.multiposition_tab_controller.get_positions()

    # Assert that the last position in get_positions is equal to set_positions
    assert get_positions[-1] == [
        set_positions["x"],
        set_positions["y"],
        set_positions["z"],
        set_positions["theta"],
        set_positions["f"],
    ]

    assert True


def test_execute_resolution(controller):
    pass


def test_execute_resolution_does_not_join_worker():
    from types import SimpleNamespace

    from navigate.controller.controller import Controller

    worker = MagicMock()
    controller = Controller.__new__(Controller)
    controller.configuration_controller = SimpleNamespace(
        microscope_list=["scope"],
        microscope_name="scope",
        get_zoom_value_list=lambda _name: ["1x"],
    )
    controller.menu_controller = SimpleNamespace(
        resolution_value=SimpleNamespace(get=lambda: "scope 1x", set=MagicMock())
    )
    controller.change_microscope = MagicMock()
    controller.threads_pool = SimpleNamespace(
        createThread=MagicMock(return_value=worker)
    )

    controller.execute("resolution", "scope 1x")

    worker.join.assert_not_called()


def test_execute_set_save(controller):

    for save_data in [True, False]:
        controller.execute("set_save", save_data)
        assert controller.acquire_bar_controller.is_save == save_data
        assert (
            controller.configuration["experiment"]["MicroscopeState"]["is_save"]
            == save_data
        )

    assert True


def test_execute_update_setting(controller):
    controller.threads_pool.createThread = MagicMock()
    args = ["resolution", {"resolution_mode", "1x"}]
    controller.execute("update_setting", args)
    assert controller.threads_pool.createThread.called is True

    assert True


def test_execute_stage_limits(controller):
    controller.threads_pool.createThread = MagicMock()
    controller.channels_tab_controller.update_stack_position_limits = MagicMock()
    controller.af_popup_controller = MagicMock()
    try:
        for stage_limits in [True, False]:
            controller.threads_pool.createThread.reset_mock()
            controller.channels_tab_controller.update_stack_position_limits.reset_mock()
            controller.af_popup_controller.refresh_bounds_validation.reset_mock()
            controller.execute("stage_limits", stage_limits)
            assert controller.stage_controller.stage_limits == stage_limits
            assert (
                controller.configuration["experiment"]["StageParameters"]["limits"]
                == stage_limits
            )
            controller.channels_tab_controller.update_stack_position_limits.assert_called_once()
            controller.af_popup_controller.refresh_bounds_validation.assert_called_once()
            assert controller.threads_pool.createThread.called is True
    finally:
        del controller.af_popup_controller

    assert True


def test_execute_update_stage_limits_refreshes_stack_position_limits(controller):
    controller.threads_pool.createThread = MagicMock()
    controller.stage_controller.initialize = MagicMock()
    controller.channels_tab_controller.update_stack_position_limits = MagicMock()
    controller.af_popup_controller = MagicMock()
    controller.continuous_slab_controller = MagicMock()

    try:
        controller.execute(
            "update_stage_limits", controller.configuration_controller.microscope_name
        )

        controller.stage_controller.initialize.assert_called_once()
        controller.channels_tab_controller.update_stack_position_limits.assert_called_once()
        controller.af_popup_controller.refresh_bounds_validation.assert_called_once()
        controller.continuous_slab_controller.refresh_stage_limits.assert_called_once_with()
        assert controller.threads_pool.createThread.called is True
    finally:
        del controller.af_popup_controller
        del controller.continuous_slab_controller


def test_update_stage_controller_silent_refreshes_autofocus_bounds(controller):
    original_set_position_silent = controller.stage_controller.set_position_silent
    controller.stage_controller.set_position_silent = MagicMock()
    controller.af_popup_controller = MagicMock()

    try:
        controller.update_stage_controller_silent({"f_pos": 123.4})

        controller.stage_controller.set_position_silent.assert_called_once_with(
            {"f": 123.4}
        )
        controller.af_popup_controller.refresh_bounds_validation.assert_called_once()
    finally:
        controller.stage_controller.set_position_silent = original_set_position_silent
        del controller.af_popup_controller


def test_execute_autofocus(controller):
    # Create mock objects
    controller.threads_pool.createThread = MagicMock()

    # Test non-acquiring case
    controller.acquire_bar_controller.is_acquiring = False
    controller.execute("autofocus")
    assert controller.acquire_bar_controller.is_acquiring is True
    assert (
        str(controller.acquire_bar_controller.view.acquire_btn["state"]) == "disabled"
    )
    controller.threads_pool.createThread.assert_called_with(
        resourceName="camera",
        target=controller.capture_image,
        args=("autofocus", "live"),
    )

    # Test the acquiring case
    controller.acquire_bar_controller.mode = "live"
    controller.acquire_bar_controller.is_acquiring = True
    controller.threads_pool.createThread.reset_mock()
    controller.execute("autofocus")
    controller.threads_pool.createThread.assert_called_once()
    controller.threads_pool.createThread.assert_any_call(
        resourceName="model", target=ANY
    )
    args, kwargs = controller.threads_pool.createThread.call_args
    assert kwargs["resourceName"] == "model"

    # Confirm that the lambda is callable.
    assert callable(kwargs["target"])

    assert True


def test_capture_lifecycle_updates_autofocus_stop_button(controller):
    """Capture startup and completion synchronize the open autofocus popup."""
    controller.acquire_bar_controller.stop_acquire()
    controller._set_autofocus_acquisition_state("idle")
    controller._set_autofocus_state(False)
    controller.threads_pool.createThread = MagicMock()
    controller.menu_controller.popup_autofocus_setting()
    start_button = controller.af_popup_controller.view.autofocus_btn
    stop_button = controller.af_popup_controller.view.stop_acquisition_btn
    microscope_name = controller.configuration["experiment"]["MicroscopeState"][
        "microscope_name"
    ]

    try:
        assert str(start_button["state"]) == "normal"
        assert str(stop_button["state"]) == "disabled"

        controller.execute("autofocus")
        assert str(start_button["state"]) == "disabled"
        assert str(stop_button["state"]) == "disabled"

        controller._on_capture_started(microscope_name)
        assert str(start_button["state"]) == "disabled"
        assert str(stop_button["state"]) == "normal"

        controller._finish_capture_ui("live", 0)
        assert str(start_button["state"]) == "normal"
        assert str(stop_button["state"]) == "disabled"

        controller._set_autofocus_acquisition_state("starting")
        assert str(start_button["state"]) == "disabled"
        assert str(stop_button["state"]) == "disabled"

        controller._handle_capture_start_error(RuntimeError("startup failed"))
        assert str(start_button["state"]) == "normal"
        assert str(stop_button["state"]) == "disabled"
    finally:
        if hasattr(controller, "af_popup_controller"):
            controller.af_popup_controller.close_popup()


def test_live_autofocus_completion_reenables_start_button(controller):
    """Completing injected autofocus preserves the live acquisition controls."""
    original_event_queue = controller.event_queue
    original_event_pump_running = controller._event_pump_running
    controller.threads_pool.createThread = MagicMock()
    controller.acquire_bar_controller.is_acquiring = True
    controller.acquire_bar_controller.mode = "live"
    controller._set_autofocus_acquisition_state("running")
    controller._set_autofocus_state(False)
    controller.menu_controller.popup_autofocus_setting()
    start_button = controller.af_popup_controller.view.autofocus_btn
    stop_button = controller.af_popup_controller.view.stop_acquisition_btn

    try:
        assert str(start_button["state"]) == "normal"
        assert str(stop_button["state"]) == "normal"

        controller.execute("autofocus")
        assert str(start_button["state"]) == "disabled"
        assert str(stop_button["state"]) == "normal"

        controller.event_queue = Queue()
        controller._event_pump_running = True
        controller.event_queue.put(("autofocus_sequence_complete", None))
        controller.update_event()

        assert str(start_button["state"]) == "normal"
        assert str(stop_button["state"]) == "normal"
    finally:
        controller.event_queue = original_event_queue
        controller._event_pump_running = original_event_pump_running
        if hasattr(controller, "af_popup_controller"):
            controller.af_popup_controller.close_popup()


def test_progress_transport_cannot_starve_reliable_autofocus_events(controller):
    original_event_queue = controller.event_queue
    original_progress_queue = controller.autofocus_progress_queue
    original_event_pump_running = controller._event_pump_running
    progress_handler = MagicMock()
    final_handler = MagicMock()
    controller.event_listeners["autofocus_progress"] = progress_handler
    controller.event_listeners["autofocus"] = final_handler

    try:
        controller.autofocus_progress_queue = Queue(maxsize=1)
        controller.autofocus_progress_queue.put([[1.0, 2.0]])
        controller.event_queue = Queue()
        controller.event_queue.put(("autofocus", [[[1.0, 2.0]], False, True]))
        controller.event_queue.put(("warning", "Autofocus bounds warning"))
        controller._event_pump_running = True

        with patch(
            "navigate.controller.controller.messagebox.showwarning"
        ) as showwarning:
            controller.update_event()

        progress_handler.assert_called_once_with([[1.0, 2.0]])
        final_handler.assert_called_once_with([[[1.0, 2.0]], False, True])
        showwarning.assert_called_once_with(
            title="Navigate", message="Autofocus bounds warning"
        )
    finally:
        controller.event_queue = original_event_queue
        controller.autofocus_progress_queue = original_progress_queue
        controller._event_pump_running = original_event_pump_running
        controller.event_listeners.pop("autofocus_progress", None)
        controller.event_listeners.pop("autofocus", None)


def test_execute_eliminate_tiles(controller):
    controller.threads_pool.createThread = MagicMock()

    # Populate Feature List
    controller.menu_controller.feature_list_names = ["Remove Empty Tiles"]

    # Set the mode to live
    controller.acquire_bar_controller.set_mode("live")

    # Execute the command
    controller.execute("eliminate_tiles")
    assert controller.acquire_bar_controller.get_mode() == "customized"

    # Assert that the thread pool is called
    assert controller.threads_pool.createThread.called is True

    assert True


def test_execute_load_features(controller):
    controller.threads_pool.createThread = MagicMock()

    controller.execute("load_features")
    controller.threads_pool.createThread.assert_any_call("model", ANY)
    args, kwargs = controller.threads_pool.createThread.call_args
    assert args[0] == "model"
    assert callable(args[1])

    assert True


def test_execute_acquire_and_save_return(controller):

    # Prepare mock objects.
    controller.prepare_acquire_data = MagicMock()
    controller.acquire_bar_controller.stop_acquire = MagicMock()
    controller.camera_setting_controller.calculate_physical_dimensions = MagicMock()

    # Prepare mock returns
    controller.prepare_acquire_data.return_value = False

    # Test and make sure return is called
    controller.execute("acquire_and_save")
    assert controller.acquire_bar_controller.stop_acquire.called is True
    assert (
        controller.camera_setting_controller.calculate_physical_dimensions.called
        is False
    )

    assert True


def test_execute_acquire_and_acquire_and_save(controller):
    # The modes "customized" & "live" results in the thread not being called.
    # TODO: Figure out why the thread is not being called.

    # controller.plugin_acquisition_modes = {}
    # controller.threads_pool.createThread = MagicMock()
    #
    # for statement in ["acquire", "acquire_and_save"]:
    #     for mode in ["z-stack", "single"]:
    #         controller.acquire_bar_controller.mode = mode
    #         controller.execute(statement)
    #         controller.threads_pool.createThread.assert_called_with(
    #             "camera",
    #             controller.capture_image,
    #             args=(
    #                 "acquire",
    #                 controller.acquire_bar_controller.mode,
    #             ),
    #         )
    pass


def test_execute_acquire_handles_missing_feature_popup_controller_after_wait(
    controller,
):
    controller.acquire_bar_controller.mode = "customized"
    controller.menu_controller.feature_id_val.set(1)
    controller.prepare_acquire_data = MagicMock(return_value=True)
    controller.acquire_bar_controller.stop_acquire = MagicMock()
    controller.launch_additional_microscopes = MagicMock()
    controller.threads_pool.createThread = MagicMock()
    controller.set_mode_of_sub = MagicMock()

    feature_popup = SimpleNamespace(popup=object())
    popup_controller = SimpleNamespace(
        populate_feature_list=MagicMock(),
        start_acquisiton_flag=True,
    )

    def close_popup_and_remove_controller(_popup):
        if hasattr(controller, "features_popup_controller"):
            delattr(controller, "features_popup_controller")

    controller.view.wait_window = MagicMock(
        side_effect=close_popup_and_remove_controller
    )

    with (
        patch(
            "navigate.controller.controller.FeatureListPopup",
            return_value=feature_popup,
        ),
        patch(
            "navigate.controller.controller.FeaturePopupController",
            return_value=popup_controller,
        ),
    ):
        controller.execute("acquire")

    controller.set_mode_of_sub.assert_called_once_with("stop")
    controller.threads_pool.createThread.assert_not_called()


def test_execute_stop_acquire(controller):
    # TODO: Currently hangs indefinitely.
    # Prepare mock objects.
    # controller.show_img_pipe.poll = MagicMock()
    # controller.show_img_pipe.recv = MagicMock()
    # controller.sloppy_stop = MagicMock()
    # controller.threads_pool.createThread = MagicMock()
    #
    # # Prepare mock returns
    # controller.show_img_pipe.poll.return_value = True
    #
    # # Test and make sure return is called
    # controller.stop_acquisition_flag = False
    # controller.execute("acquire", "continuous")
    # controller.execute("stop_acquire")
    pass


def test_execute_exit(controller):
    # Essentially already tested by teardown of controller fixture.
    pass


def test_execute_exit_saves_gui_configuration_to_loaded_path(tmp_path):
    """GUI settings are persisted to the file from which they were loaded."""
    from navigate.controller.controller import Controller

    controller = Controller.__new__(Controller)
    controller.gui_configuration_path = tmp_path / "profiles" / "custom_gui.yml"
    controller.configuration = {
        name: {"name": name}
        for name in [
            "configuration",
            "experiment",
            "multi_positions",
            "gui",
            "waveform_constants",
            "rest_api_config",
            "waveform_templates",
        ]
    }
    controller.configuration["configuration"]["microscopes"] = {
        "Mesoscale": {},
        "Synthetic Scope": {},
        "Scope Without Backup": {},
        "Scope With No Trigger": {},
    }
    controller.configuration["experiment"]["CameraParameters"] = {
        "Mesoscale": {
            "trigger_source": "Software",
            "trigger_source_backup": "External",
        },
        "Synthetic Scope": {
            "trigger_source": "Software",
            "trigger_source_backup": "Internal",
        },
        "Scope Without Backup": {"trigger_source": "Software"},
        "Scope With No Trigger": {
            "trigger_source": "Software",
            "trigger_source_backup": None,
        },
    }
    controller.sloppy_stop = MagicMock()
    controller.update_experiment_setting = MagicMock()
    controller.model = MagicMock()
    controller.event_queue = MagicMock()
    controller._stop_event_pump = MagicMock()
    controller.threads_pool = MagicMock()

    with (
        patch(
            "navigate.controller.controller.get_navigate_path", return_value="/system"
        ),
        patch("navigate.controller.controller.save_yaml_file") as save_yaml,
        pytest.raises(SystemExit),
    ):
        controller.execute("exit")

    save_yaml.assert_any_call(
        file_directory=str(controller.gui_configuration_path.parent),
        content_dict=controller.configuration["gui"],
        filename=controller.gui_configuration_path.name,
    )
    camera_parameters = controller.configuration["experiment"]["CameraParameters"]
    assert camera_parameters["Mesoscale"]["trigger_source"] == "External"
    assert camera_parameters["Synthetic Scope"]["trigger_source"] == "Internal"
    assert camera_parameters["Scope Without Backup"]["trigger_source"] == "Software"
    assert "trigger_source" not in camera_parameters["Scope With No Trigger"]
    assert all(
        "trigger_source_backup" not in parameters
        for parameters in camera_parameters.values()
    )


def test_execute_adaptive_optics(controller):
    controller.threads_pool.createThread = MagicMock()
    for command in [
        "flatten_mirror",
        "zero_mirror",
        "set_mirror",
        "set_mirror_from_wcs",
    ]:
        controller.execute(command)
        controller.threads_pool.createThread.assert_called_with("model", ANY)
        args, kwargs = controller.threads_pool.createThread.call_args
        assert args[0] == "model"
        assert callable(args[1])

    controller.execute("tony_wilson")
    controller.threads_pool.createThread.assert_called_with(
        "camera", controller.capture_image, args=("tony_wilson", "live")
    )


def test_execute_random(controller):
    controller.threads_pool.createThread = MagicMock()
    for command in ["random1", "random2"]:
        controller.execute(command)
        controller.threads_pool.createThread.assert_called_with("model", ANY)
        args, kwargs = controller.threads_pool.createThread.call_args
        assert args[0] == "model"
        assert callable(args[1])

    assert True


def test_capture_image(controller, monkeypatch):

    count = 0

    def get_image_id():
        nonlocal count
        count += 1
        if count >= 10:
            return "stop"
        return numpy.random.randint(0, 10)

    microscope_name = controller.configuration["experiment"]["MicroscopeState"][
        "microscope_name"
    ]
    width = controller.configuration["experiment"]["CameraParameters"][microscope_name][
        "img_x_pixels"
    ]
    height = controller.configuration["experiment"]["CameraParameters"][
        microscope_name
    ]["img_y_pixels"]
    images = numpy.random.rand(10, width, height)
    monkeypatch.setattr(controller, "data_buffer", images)
    work_thread = MagicMock()
    work_thread.join = MagicMock()
    monkeypatch.setattr(
        controller.threads_pool,
        "createThread",
        MagicMock(side_effect=lambda resource, worker: (worker(), work_thread)[1]),
    )
    monkeypatch.setattr(controller, "stop_acquisition_flag", False)
    monkeypatch.setattr(
        controller, "_start_model_capture", MagicMock(return_value=True)
    )
    controller.show_img_pipe.recv = get_image_id
    controller.show_img_pipe.poll = MagicMock()
    controller.show_img_pipe.poll.return_value = False

    # Deal with stop_acquire
    controller.sloppy_stop = MagicMock()
    controller.menu_controller.feature_id_val.set = MagicMock()

    # Deal with camera view controller trying to launch a thread
    controller.camera_view_controller.is_displaying_image = MagicMock()
    controller.camera_view_controller.is_displaying_image.return_value = True

    for command in ["acquire"]:  # "autofocus"
        for mode in ["continuous", "live", "z-stack", "single"]:
            controller.stop_acquisition_flag = False
            controller.capture_image(command, mode)

            # Evaluate calls
            controller.threads_pool.createThread.assert_called_with("model", ANY)
            args, kwargs = controller.threads_pool.createThread.call_args
            assert args[0] == "model"
            assert callable(args[1])

            controller.stop_acquisition_flag = True
            controller.threads_pool.createThread.reset_mock()

    test_frame_rate = 30.5313
    test_frame_rate = round(test_frame_rate, 2)
    controller.update_frame_rate(test_frame_rate)

    assert controller.acquire_bar_controller.framerate != 0
    assert controller.camera_setting_controller.framerate_widgets[
        "max_framerate"
    ].get() != str(0)

    assert True


def test_launch_additional_microscope():
    # This looks awful to test...
    pass


def test_move_stage(controller):
    pos_dict = {"x": 1, "y": 2.0, "z": 3.14, "theta": 400, "f": 5.01}
    controller.model.move_stage = MagicMock()
    controller.move_stage(pos_dict)
    controller.model.move_stage.assert_called_with(pos_dict)


def test_stop_stage(controller):
    controller.model.stop_stage = MagicMock()
    controller.stop_stage()
    controller.model.stop_stage.assert_called_with()


def test_stop_stage_retries_proxy_contention():
    from types import SimpleNamespace

    from navigate.controller.controller import Controller

    attempts = []

    def stop_stage():
        attempts.append("stop")
        if len(attempts) == 1:
            raise RuntimeError(
                "Two different threads tried to use the same "
                "ObjectInSubprocess at the same time!"
            )

    controller = Controller.__new__(Controller)
    controller.model = SimpleNamespace(stop_stage=stop_stage)

    controller.stop_stage()

    assert attempts == ["stop", "stop"]


def test_stop_stage_does_not_retry_hardware_runtime_error():
    from types import SimpleNamespace

    import pytest

    from navigate.controller.controller import Controller

    attempts = []

    def stop_stage():
        attempts.append("stop")
        if len(attempts) == 1:
            raise RuntimeError("hardware stop failed")
        raise AssertionError("hardware failure was incorrectly retried")

    controller = Controller.__new__(Controller)
    controller.model = SimpleNamespace(stop_stage=stop_stage)

    with pytest.raises(RuntimeError, match="hardware stop failed"):
        controller.stop_stage()

    assert attempts == ["stop"]


def make_resolution_recovery_controller():
    from types import SimpleNamespace

    from navigate.controller.controller import Controller

    controller = Controller.__new__(Controller)
    controller.view = SimpleNamespace(root=object())
    controller.model = MagicMock()
    controller.threads_pool = SimpleNamespace(createThread=MagicMock())
    controller.stage_controller = SimpleNamespace(
        stage_axes=["x", "z", "f"],
        view=SimpleNamespace(toggle_button_states=MagicMock()),
        force_enable_all_axes=MagicMock(),
    )
    controller._resolution_recovery_task_id = None
    controller._last_completed_resolution_task_id = None
    controller._resolution_change_popup = None
    return controller


def test_resolution_cancelled_popup_is_deduplicated_by_task_id():
    from unittest.mock import patch

    controller = make_resolution_recovery_controller()
    payload = {"task_id": 7, "return_allowed": True}

    with patch(
        "navigate.controller.controller.ResolutionChangeCancelledPopup"
    ) as popup_class:
        controller._show_resolution_change_cancelled(payload)
        controller._show_resolution_change_cancelled(payload)

    popup_class.assert_called_once()
    assert popup_class.call_args.kwargs["return_enabled"] is True


def test_resolution_keep_accepts_stopped_position_without_moving_stage():
    from unittest.mock import patch

    controller = make_resolution_recovery_controller()

    with patch(
        "navigate.controller.controller.ResolutionChangeCancelledPopup"
    ) as popup_class:
        controller._show_resolution_change_cancelled(
            {"task_id": 7, "return_allowed": False}
        )
        keep_command = popup_class.call_args.kwargs["keep_command"]
        keep_command()

    create_call = controller.threads_pool.createThread.call_args
    assert create_call.kwargs["resourceName"] == "model"
    create_call.kwargs["target"]()
    controller.model.run_command.assert_called_once_with(
        "resolution_recovery", 7, "keep"
    )
    controller.stage_controller.view.toggle_button_states.assert_not_called()
    assert controller._resolution_recovery_task_id is None


def test_resolution_return_closes_modal_before_disabling_stage_controls():
    from unittest.mock import patch

    controller = make_resolution_recovery_controller()
    payload = {"task_id": 7, "return_allowed": True}

    with patch(
        "navigate.controller.controller.ResolutionChangeCancelledPopup"
    ) as popup_class:
        controller._show_resolution_change_cancelled(payload)
        return_command = popup_class.call_args.kwargs["return_command"]
        return_command()

    controller.stage_controller.view.toggle_button_states.assert_called_once_with(
        True, ["x", "z", "f"]
    )
    create_call = controller.threads_pool.createThread.call_args
    assert create_call.kwargs["resourceName"] == "model"
    create_call.kwargs["target"]()
    controller.model.run_command.assert_called_once_with(
        "resolution_recovery", 7, "return"
    )


def test_resolution_return_complete_reenables_stage_controls():
    controller = make_resolution_recovery_controller()
    controller._resolution_recovery_task_id = 7

    controller._finish_resolution_return(
        {"task_id": 7, "succeeded": False, "cancelled": True}
    )

    controller.stage_controller.force_enable_all_axes.assert_called_once_with()
    assert controller._last_completed_resolution_task_id == 7
    assert controller._resolution_recovery_task_id is None


def test_completed_resolution_return_suppresses_late_cancelled_event():
    from unittest.mock import patch

    controller = make_resolution_recovery_controller()
    controller._resolution_recovery_task_id = 7
    controller._finish_resolution_return(
        {"task_id": 7, "succeeded": True, "cancelled": False}
    )

    with patch(
        "navigate.controller.controller.ResolutionChangeCancelledPopup"
    ) as popup_class:
        controller._show_resolution_change_cancelled(
            {"task_id": 7, "return_allowed": True}
        )

    popup_class.assert_not_called()


def test_resolution_recovery_events_are_dispatched_by_event_pump():
    from queue import Queue

    controller = make_resolution_recovery_controller()
    controller._event_pump_running = True
    controller.event_queue = Queue()
    controller.autofocus_progress_queue = Queue(maxsize=1)
    controller.event_listeners = {}
    controller._show_resolution_change_cancelled = MagicMock()
    controller._finish_resolution_return = MagicMock()
    cancellation = {"task_id": 7, "return_allowed": True}
    completion = {"task_id": 7, "succeeded": True, "cancelled": False}
    controller.event_queue.put(("resolution_change_cancelled", cancellation))
    controller.event_queue.put(("resolution_return_complete", completion))

    controller.update_event()

    controller._show_resolution_change_cancelled.assert_called_once_with(cancellation)
    controller._finish_resolution_return.assert_called_once_with(completion)


def test_update_stage_controller_silent(controller):
    pos_dict = {"x": 1, "y": 2.0, "z": 3.14, "theta": 400, "f": 5.01}
    controller.update_stage_controller_silent(pos_dict)
    for axis, value in pos_dict.items():
        assert (
            float(controller.stage_controller.widget_vals[axis].get()) == pos_dict[axis]
        )


def test_run_on_main_thread_returns_direct_result(controller):
    result = controller._run_on_main_thread(lambda x, y: x + y, 2, 3, wait=True)
    assert result == 5


def test_run_on_main_thread_worker_without_dispatcher(controller, monkeypatch):
    import navigate.controller.controller as controller_module

    worker_thread = SimpleNamespace(name="worker-thread")
    main_thread = SimpleNamespace(name="main-thread")

    monkeypatch.setattr(
        controller_module.threading, "current_thread", lambda: worker_thread
    )
    monkeypatch.setattr(controller_module.threading, "main_thread", lambda: main_thread)
    monkeypatch.setattr(controller, "_event_pump_running", False)

    assert controller._run_on_main_thread(lambda: "ignored", wait=False) is None

    with pytest.raises(RuntimeError, match="dispatcher is not running"):
        controller._run_on_main_thread(lambda: "ignored", wait=True)


def test_run_on_main_thread_worker_enqueue_without_wait(controller, monkeypatch):
    import navigate.controller.controller as controller_module

    worker_thread = SimpleNamespace(name="worker-thread")
    main_thread = SimpleNamespace(name="main-thread")
    dispatch_queue = MagicMock()

    monkeypatch.setattr(
        controller_module.threading, "current_thread", lambda: worker_thread
    )
    monkeypatch.setattr(controller_module.threading, "main_thread", lambda: main_thread)
    monkeypatch.setattr(controller, "_event_pump_running", True)
    monkeypatch.setattr(controller, "_main_thread_dispatch_queue", dispatch_queue)

    assert controller._run_on_main_thread(lambda: "ok", wait=False) is None
    assert dispatch_queue.put.call_count == 1


def test_run_on_main_thread_wait_result_and_error_paths(controller, monkeypatch):
    import navigate.controller.controller as controller_module

    worker_thread = SimpleNamespace(name="worker-thread")
    main_thread = SimpleNamespace(name="main-thread")

    monkeypatch.setattr(
        controller_module.threading, "current_thread", lambda: worker_thread
    )
    monkeypatch.setattr(controller_module.threading, "main_thread", lambda: main_thread)
    monkeypatch.setattr(controller, "_event_pump_running", True)

    done_event = MagicMock()
    done_event.wait.return_value = True
    dispatch_queue = MagicMock()

    def set_result(item):
        _, _, _, _, result = item
        result["value"] = "done"

    dispatch_queue.put.side_effect = set_result
    monkeypatch.setattr(controller_module.threading, "Event", lambda: done_event)
    monkeypatch.setattr(controller, "_main_thread_dispatch_queue", dispatch_queue)

    assert controller._run_on_main_thread(lambda: "ignored", wait=True) == "done"

    def set_error(item):
        _, _, _, _, result = item
        result["error"] = ValueError("callback failure")

    dispatch_queue.put.side_effect = set_error
    with pytest.raises(ValueError, match="callback failure"):
        controller._run_on_main_thread(lambda: "ignored", wait=True)


def test_run_on_main_thread_wait_raises_if_dispatcher_stops(controller, monkeypatch):
    import navigate.controller.controller as controller_module

    worker_thread = SimpleNamespace(name="worker-thread")
    main_thread = SimpleNamespace(name="main-thread")

    monkeypatch.setattr(
        controller_module.threading, "current_thread", lambda: worker_thread
    )
    monkeypatch.setattr(controller_module.threading, "main_thread", lambda: main_thread)
    monkeypatch.setattr(controller, "_event_pump_running", True)
    monkeypatch.setattr(controller, "_main_thread_dispatch_queue", MagicMock())

    class StopThenWait:
        def __init__(self, ctrl):
            self.ctrl = ctrl
            self.calls = 0

        def wait(self, timeout=0.1):
            self.calls += 1
            if self.calls == 1:
                self.ctrl._event_pump_running = False
                return False
            return True

    done_event = StopThenWait(controller)
    monkeypatch.setattr(controller_module.threading, "Event", lambda: done_event)

    with pytest.raises(RuntimeError, match="stopped before callback ran"):
        controller._run_on_main_thread(lambda: "ignored", wait=True)


def test_drain_main_thread_dispatch_queue_sets_result_and_error(
    controller, monkeypatch
):
    dispatch_queue = queue.Queue()
    monkeypatch.setattr(controller, "_main_thread_dispatch_queue", dispatch_queue)

    ok_result = {"value": None, "error": None}
    err_result = {"value": None, "error": None}
    ok_done_event = MagicMock()
    err_done_event = MagicMock()

    dispatch_queue.put((lambda x: x + 1, (1,), {}, ok_done_event, ok_result))

    def _raise_error():
        raise ValueError("drain failure")

    dispatch_queue.put((_raise_error, (), {}, err_done_event, err_result))

    controller._drain_main_thread_dispatch_queue()

    assert ok_result["value"] == 2
    assert isinstance(err_result["error"], ValueError)
    ok_done_event.set.assert_called_once()
    err_done_event.set.assert_called_once()


def test_schedule_event_pump_respects_running_state(controller, monkeypatch):
    drain_mock = MagicMock()
    update_mock = MagicMock()

    monkeypatch.setattr(controller, "_drain_main_thread_dispatch_queue", drain_mock)
    monkeypatch.setattr(controller, "update_event", update_mock)
    monkeypatch.setattr(controller, "_event_pump_running", False)

    controller._schedule_event_pump()
    drain_mock.assert_not_called()
    update_mock.assert_not_called()

    monkeypatch.setattr(controller, "_event_pump_running", True)
    controller.view.root.after = MagicMock(return_value="after-id")

    controller._schedule_event_pump()
    drain_mock.assert_called_once()
    update_mock.assert_called_once()
    controller.view.root.after.assert_called_once_with(
        20, controller._schedule_event_pump
    )
    assert controller._event_pump_after_id == "after-id"


def test_stop_event_pump_handles_after_cancel_error(controller, monkeypatch):
    dispatch_queue = queue.Queue()
    monkeypatch.setattr(controller, "_main_thread_dispatch_queue", dispatch_queue)
    monkeypatch.setattr(controller, "_event_pump_running", True)
    monkeypatch.setattr(controller, "_event_pump_after_id", "after-id")

    controller.view.root.after_cancel = MagicMock(
        side_effect=RuntimeError("cancel error")
    )

    controller._stop_event_pump()

    assert controller._event_pump_running is False
    assert controller._event_pump_after_id is None


def test_update_event_handles_warning_multiposition_frame_rate_and_listener(
    controller, monkeypatch
):
    import navigate.controller.controller as controller_module

    events = queue.Queue()
    events.put(("warning", "careful"))
    events.put(("multiposition", [["X", "Y"], [1.0, 2.0]]))
    events.put(("frame_rate", 12.345))
    events.put(("custom_event", {"k": "v"}))

    warning_mock = MagicMock()
    update_table_mock = MagicMock()
    listener_mock = MagicMock()

    monkeypatch.setattr(controller, "event_queue", events)
    monkeypatch.setattr(controller, "_event_pump_running", True)
    monkeypatch.setattr(controller_module.messagebox, "showwarning", warning_mock)
    monkeypatch.setattr(controller_module, "update_table", update_table_mock)
    monkeypatch.setattr(controller, "update_frame_rate", MagicMock())
    monkeypatch.setattr(controller, "event_listeners", {"custom_event": listener_mock})

    controller.channels_tab_controller.is_multiposition_val.set = MagicMock()

    controller.update_event()

    warning_mock.assert_called_once_with(title="Navigate", message="careful")
    update_table_mock.assert_called_once()
    controller.channels_tab_controller.is_multiposition_val.set.assert_called_once_with(
        True
    )
    controller.update_frame_rate.assert_called_once_with(12.345)
    listener_mock.assert_called_once_with({"k": "v"})


def test_update_event_update_stage_retry_and_stop(controller, monkeypatch):
    import navigate.controller.controller as controller_module

    events = queue.Queue()
    events.put(("update_stage", {"x_pos": 1.0}))
    events.put(("stop", ""))
    events.put(("frame_rate", 99.0))

    sleep_mock = MagicMock()
    stop_mock = MagicMock()

    monkeypatch.setattr(controller, "event_queue", events)
    monkeypatch.setattr(controller, "_event_pump_running", True)
    monkeypatch.setattr(controller_module.time, "sleep", sleep_mock)
    monkeypatch.setattr(controller, "_stop_event_pump", stop_mock)
    monkeypatch.setattr(controller, "update_frame_rate", MagicMock())

    controller.update_stage_controller_silent = MagicMock(
        side_effect=[RuntimeError("retry"), None]
    )

    controller.update_event()

    assert controller.update_stage_controller_silent.call_count == 2
    sleep_mock.assert_called_once_with(0.001)
    stop_mock.assert_called_once()
    controller.update_frame_rate.assert_not_called()


def test_update_event_listener_exception_prints_unhandled(controller, monkeypatch):
    events = queue.Queue()
    events.put(("failing_listener", 17))

    def _raise(_value):
        raise RuntimeError("listener failed")

    print_mock = MagicMock()

    monkeypatch.setattr(controller, "event_queue", events)
    monkeypatch.setattr(controller, "_event_pump_running", True)
    monkeypatch.setattr(controller, "event_listeners", {"failing_listener": _raise})
    monkeypatch.setattr("builtins.print", print_mock)

    controller.update_event()

    print_mock.assert_called_once_with("*** unhandled event: failing_listener, 17")


@pytest.mark.parametrize(
    "acquisition_mode, sensor_mode, readout_direction, template_name, "
    "expected_template_name",
    [
        ("live", "Normal", "", "Bidirectional", "Default"),
        ("z-stack", "Normal", "", "Bidirectional", "Default"),
        ("customized", "Normal", "", "Bidirectional", "Bidirectional"),
        ("live", "Light-Sheet", "Top-To-Bottom", "Bidirectional", "Default"),
        ("live", "Light-Sheet", "Bidirectional", "Bidirectional", "Bidirectional"),
        (
            "customized",
            "Light-Sheet",
            "Bidirectional",
            "Bidirectional",
            "Bidirectional",
        ),
        ("z-stack", "Light-Sheet", "Bidirectional", "Default", "Bidirectional"),
        ("z-stack", "Light-Sheet", "Top-To-Bottom", "Default", "Default"),
    ],
)
def test_waveform_template(
    controller,
    acquisition_mode,
    sensor_mode,
    readout_direction,
    template_name,
    expected_template_name,
):
    controller.configuration["experiment"]["MicroscopeState"][
        "waveform_template"
    ] = template_name
    controller.configuration["experiment"]["MicroscopeState"][
        "image_mode"
    ] = acquisition_mode
    microscope_name = controller.configuration["experiment"]["MicroscopeState"][
        "microscope_name"
    ]
    controller.configuration["experiment"]["CameraParameters"][microscope_name][
        "number_of_pixels"
    ] = 10
    controller.populate_experiment_setting(in_initialize=True)

    controller.camera_setting_controller.mode_widgets["Readout"].set(readout_direction)
    controller.camera_setting_controller.mode_widgets["Sensor"].set(sensor_mode)
    controller.update_experiment_setting()

    assert (
        controller.configuration["experiment"]["MicroscopeState"]["waveform_template"]
        == expected_template_name
    )

    assert True
