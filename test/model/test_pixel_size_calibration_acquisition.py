"""Exercise the complete finite acquisition with synthetic stage/camera devices."""

import time

import numpy as np
import pytest
from scipy.ndimage import gaussian_filter, shift

from test.model.test_model import model  # noqa: F401 - isolated synthetic model fixture


def test_full_synthetic_acquisition_measures_known_pixel_size(model, monkeypatch):
    state = model.configuration["experiment"]["MicroscopeState"]
    name, zoom = model.active_microscope_name, state["zoom"]
    camera_params = model.configuration["experiment"]["CameraParameters"][name]
    for key in ("x_pixels", "y_pixels", "img_x_pixels", "img_y_pixels"):
        camera_params[key] = 256
    camera_params["binning"] = "1x1"
    camera_params["is_centered"] = True
    pixel_sizes = model.configuration["configuration"]["microscopes"][name]["zoom"][
        "pixel_size"
    ]
    previous_pixel_size = pixel_sizes[zoom]
    pixel_sizes[zoom] = 0.5
    channel = next(
        key for key, value in state["channels"].items() if value["is_selected"]
    )
    original = model.get_stage_position(require_fresh=True)["x_pos"]
    settings = dict(
        microscope=name,
        zoom=zoom,
        channel=channel,
        request_id="synthetic-optical",
        axis="x",
        start=original,
        step=2,
        distance=20,
        average=2,
        settle=0,
        backlash=0,
        reverse=True,
        return_to_start=True,
    )
    image = (
        gaussian_filter(np.random.default_rng(7).normal(size=(256, 256)), 1.6) * 600
        + 2000
    )
    camera = model.active_microscope.camera

    def generate():
        assert model._pixel_size_calibration_frame_ready.is_set()
        position = model.get_stage_position(require_fresh=True)["x_pos"]
        pixels = (position - original) / 0.4
        frame = shift(image, (0.6 * pixels, 0.8 * pixels), cval=2000)
        camera.data_buffer[camera.current_frame_idx][:] = frame.astype(
            camera.get_image_format().dtype
        )
        camera.current_frame_idx = (camera.current_frame_idx + 1) % camera.num_of_frame

    monkeypatch.setattr(camera, "_generate_new_frame", generate)
    pipe = model.create_pipe("show_img_pipe")
    try:
        prepared = model.prepare_camera_buffers(name)
        assert model.start_prepared_capture(
            prepared["capture_token"], "pixel_size_calibration", settings
        )
        deadline = time.monotonic() + 20
        frames = []
        while time.monotonic() < deadline:
            if pipe.poll(0.1):
                message = pipe.recv()
                if message == "stop":
                    break
                frames.append(message)
        else:
            pytest.fail("Calibration did not finish in 20 seconds")
        model.signal_thread.join(2)
        model.data_thread.join(2)
        assert not model.signal_thread.is_alive() and not model.data_thread.is_alive()
        assert len(frames) == 44
        assert not model.is_acquiring and not camera.is_acquiring
        assert not model._pixel_size_calibrating
        assert model._pixel_size_calibration_frame_ready is None
        events = [
            call.args[0][1]
            for call in model.event_queue.put.call_args_list
            if call.args[0][0] == "pixel_size_calibration"
        ]
        result = next(e["result"] for e in events if e["status"] == "complete")
        assert result["acceptable"], result["problems"]
        assert result["pixel_size_um"] == pytest.approx(0.4, rel=0.003)
        assert model.get_stage_position(require_fresh=True)["x_pos"] == original
        assert pixel_sizes[zoom] == 0.5  # Measurement never implies acceptance.
    finally:
        model.run_command("pixel_size_calibration_cancel")
        model.release_pipe("show_img_pipe")
        pixel_sizes[zoom] = previous_pixel_size
