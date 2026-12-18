# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Finite, acknowledged stage/image acquisition for optical calibration."""

from __future__ import annotations

import math
import threading
import time
from typing import Any

import numpy as np

from navigate.model.analysis.pixel_size import (
    fit_pixel_size,
    measure_translation,
    scan_positions,
)
from navigate.model.features.feature_container import load_features
from navigate.model.utils.exceptions import UserVisibleException
from navigate.tools.common_functions import copy_proxy_object
from navigate.tools.waveform_template_funcs import get_waveform_template_parameters


class PixelSizeCalibration:
    """Acquire one channel while moving one user-selected in-plane stage axis.

    Parameters
    ----------
    model : Model
        Model owning the signal/data threads and shared camera buffer.
    settings : dict
        Frozen popup settings, including microscope, zoom, channel and request ID.
    frame_ready : threading.Event, optional
        Gate camera polling until a move and settling have finished.
    """

    def __init__(
        self, model: Any, settings: dict, frame_ready: threading.Event | None = None
    ) -> None:
        self.model = model
        self.settings = dict(settings)
        state = model.configuration["experiment"]["MicroscopeState"]
        if (settings["microscope"], settings["zoom"]) != (
            model.active_microscope_name,
            state["zoom"],
        ):
            raise ValueError("The microscope or zoom changed; reopen calibration.")
        self.axis = settings["axis"]
        if (
            self.axis not in ("x", "y", "z")
            or self.axis not in model.active_microscope.stages
        ):
            raise ValueError("Choose an available in-plane X, Y or Z stage axis.")
        if not state["channels"].get(settings["channel"], {}).get("is_selected", False):
            raise ValueError("Select the calibration channel in Channels first.")
        self.positions = scan_positions(
            float(settings["start"]),
            float(settings["step"]),
            float(settings["distance"]),
        )
        self.settle = float(settings["settle"])
        self.backlash = float(settings["backlash"])
        self.average = int(settings["average"])
        if not math.isfinite(self.settle) or not 0 <= self.settle <= 10:
            raise ValueError("Settling time must be between 0 and 10 seconds.")
        if not math.isfinite(self.backlash) or self.backlash < 0:
            raise ValueError(
                "Backlash approach distance must be finite and nonnegative."
            )
        if self.average != float(settings["average"]) or not 1 <= self.average <= 10:
            raise ValueError("Average between one and ten frames per position.")
        self.direction = math.copysign(1, float(settings["distance"]))
        self.approach = self.positions[0] - self.direction * self.backlash
        self.trajectory = [(p, "Forward") for p in self.positions]
        if settings["reverse"]:
            self.trajectory += [(p, "Reverse") for p in reversed(self.positions)]
        self.stage = model.active_microscope.stages[self.axis]
        targets = self.positions + [self.approach]
        if settings["reverse"]:
            targets.append(self.positions[-1] + self.direction * self.backlash)
        self._check_limits(targets)
        params = model.configuration["experiment"]["CameraParameters"][
            settings["microscope"]
        ]
        self.binning = tuple(int(v) for v in params["binning"].split("x"))
        if len(self.binning) != 2 or min(self.binning) < 1:
            raise ValueError("Invalid camera binning.")
        pixel_size = float(
            model.configuration["configuration"]["microscopes"][settings["microscope"]][
                "zoom"
            ]["pixel_size"][settings["zoom"]]
        )
        field = min(int(params["x_pixels"]), int(params["y_pixels"])) * pixel_size
        if (
            not math.isfinite(field)
            or field <= 0
            or abs(float(settings["distance"])) > 0.35 * field
        ):
            raise ValueError(
                "Keep the total scan distance within 35% of the smaller field of view."
            )
        self.settings["camera"] = copy_proxy_object(params)
        self.settings["channel_settings"] = copy_proxy_object(
            state["channels"][settings["channel"]]
        )
        self.settings["previous_pixel_size_um"] = pixel_size
        #: threading.Event: Acknowledge every frame before advancing the signal thread.
        self.ready = threading.Event()
        #: threading.Event: Camera timeout starts only when an exposure is expected.
        self.frame_ready = frame_ready if frame_ready is not None else threading.Event()
        self.frame_index = 0
        self.expected_frame = None
        self.position = 0.0
        self.reference = None
        self.maximum = None
        self.accumulator = None
        self.samples: list[dict] = []
        self.result = None
        self.error = ""
        self.complete = False
        self.reported = False
        self.config_table = {
            "signal": {
                "init": self.initialize,
                "main": self.signal,
                "main-response": self.response,
                "end": self.signal_end,
                "cleanup": self.cleanup,
            },
            "data": {"main": self.data, "end": self.data_end},
            "node": {"node_type": "multi-step", "device_related": True},
        }

    def _check_limits(self, positions: list[float]) -> None:
        """Check all planned scan and backlash targets before moving hardware."""
        if self.stage.stage_limits:
            lower = float(getattr(self.stage, f"{self.axis}_min"))
            upper = float(getattr(self.stage, f"{self.axis}_max"))
            if not all(lower <= p <= upper for p in positions):
                raise ValueError(
                    f"Scan or backlash approach exceeds {self.axis.upper()} stage limits ({lower:g}, {upper:g} µm)."
                )

    def _emit(self, **payload: Any) -> None:
        """Publish small detached measurements through the model event pump."""
        self.model.event_queue.put(
            (
                "pixel_size_calibration",
                {
                    "request_id": self.settings["request_id"],
                    **payload,
                },
            )
        )

    def initialize(self) -> None:
        """Capture the original coordinate and prepare exactly one imaging channel."""
        initial_positions = self.model.get_stage_position(require_fresh=True)
        self.settings["initial_stage_positions"] = dict(initial_positions)
        self.original = float(initial_positions[f"{self.axis}_pos"])
        self._check_limits([self.original])
        image_format = self.model.active_microscope.camera.get_image_format()
        if image_format.bit_depth is not None:
            self.maximum = (1 << image_format.bit_depth) - 1
        self.model.active_microscope.prepare_channel(self.settings["channel"])
        if self.backlash:
            self._move(self.approach)

    def _move(self, position: float) -> None:
        """Move synchronously on the signal thread and fail on a rejected move."""
        if self.model.stop_acquisition:
            raise UserVisibleException("Calibration cancelled.")
        if not self.model.move_stage(
            {f"{self.axis}_abs": position}, wait_until_done=True
        ):
            self.error = f"The {self.axis.upper()} stage did not reach {position:g} µm."
            raise UserVisibleException(self.error)

    def signal(self) -> None:
        """Move, settle and bind the next frame to its measured stage coordinate."""
        try:
            index, repeat = divmod(self.frame_index, self.average)
            target, _ = self.trajectory[index]
            if repeat == 0:
                if index == len(self.positions) and self.backlash:
                    self._move(target + self.direction * self.backlash)
                self._move(target)
                deadline = time.monotonic() + self.settle
                while time.monotonic() < deadline:
                    if self.model.stop_acquisition:
                        raise UserVisibleException("Calibration cancelled.")
                    time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            if self.model.stop_acquisition:
                raise UserVisibleException("Calibration cancelled.")
            self.position = float(
                self.model.get_stage_position(require_fresh=True)[f"{self.axis}_pos"]
            )
            if not math.isfinite(self.position):
                raise ValueError("Stage readback was not finite.")
            if abs(self.position - target) > max(
                0.1, float(self.settings["step"]) * 0.1
            ):
                raise ValueError(
                    "Stage readback differs from the requested position; check settling and limits."
                )
            self.ready.clear()
            self.expected_frame = self.model.frame_id
        except Exception as error:
            self.error = str(error)
            raise UserVisibleException(self.error) from error

    def response(self) -> None:
        """Wait for image processing before reusing buffers or moving the stage."""
        while not self.ready.wait(0.05):
            if self.model.stop_acquisition:
                return
        if self.reported or self.error or self.model.stop_acquisition:
            return
        self.frame_index += 1
        if self.frame_index == len(self.trajectory) * self.average:
            if self.settings["return_to_start"]:
                self._move(self.original)
            self.complete = True

    def signal_end(self) -> bool:
        """Stop the finite acquisition after all frames have been acknowledged."""
        return self.complete or bool(self.error)

    def data(self, frame_ids: list[int]) -> None:
        """Average raw frames and register each position to the first image."""
        if frame_ids != [self.expected_frame]:
            self.error = "Unexpected camera frame order; calibration stopped."
            self.model.stop_acquisition = True
            self.frame_ready.clear()
            self.ready.set()
            return
        try:
            image = np.asarray(
                self.model.data_buffer[self.expected_frame], dtype=np.float32
            )
            index, repeat = divmod(self.frame_index, self.average)
            if repeat == 0:
                self.accumulator = image.copy()
                self.readbacks = [self.position]
                self.saturated = False
            else:
                self.accumulator += image
                self.readbacks.append(self.position)
            if self.maximum is not None and np.mean(image >= self.maximum) > 0.01:
                self.saturated = True
            if repeat + 1 < self.average:
                return
            image = self.accumulator / self.average
            if max(self.readbacks) - min(self.readbacks) > max(
                0.05, float(self.settings["step"]) * 0.05
            ):
                raise ValueError(
                    "Stage moved while averaging frames; increase settling time."
                )
            sample = {
                "position": float(np.mean(self.readbacks)),
                "pass": self.trajectory[index][1],
                "valid": True,
            }
            try:
                if self.saturated:
                    raise ValueError(
                        "More than 1% of pixels are saturated; reduce exposure or illumination."
                    )
                measurement = measure_translation(
                    self.reference if self.reference is not None else image, image
                )
                sample.update(measurement)
            except ValueError as error:
                sample.update(valid=False, reason=str(error))
                if self.reference is None:
                    raise ValueError(f"Reference image unusable: {error}") from error
            if self.reference is None:
                self.reference = image.copy()
            self.samples.append(sample)
            self._emit(
                status="progress",
                completed=len(self.samples),
                total=len(self.trajectory),
                sample=sample,
            )
            if len(self.samples) == len(self.trajectory):
                self.result = fit_pixel_size(self.samples, self.binning)
        except Exception as error:
            self.error = str(error)
            self.model.stop_acquisition = True
        finally:
            self.frame_ready.clear()
            self.ready.set()

    def data_end(self) -> bool:
        """Report that the finite data container consumed its last position."""
        return len(self.samples) == len(self.trajectory) or bool(self.error)

    def cleanup(self) -> None:
        """Publish once; interrupted acquisitions never expose an acceptable fit."""
        if self.reported:
            return
        self.reported = True
        if not self.complete:
            self.model.stop_acquisition = True
        self.frame_ready.clear()
        self.ready.set()
        self.error = self.error or getattr(
            self.model, "_pixel_size_calibration_error", ""
        )
        if self.complete and self.result is not None and not self.error:
            try:
                position = self.model.get_stage_position()
            except Exception as error:
                self.model.event_queue.put(
                    (
                        "warning",
                        "Calibration completed, but the stage position display "
                        f"could not be refreshed: {error}",
                    )
                )
            else:
                self.model.event_queue.put(("update_stage", position))
            self._emit(
                status="complete",
                result=self.result,
                settings=self.settings,
                binning=list(self.binning),
            )
        else:
            self._emit(
                status="failed",
                error=self.error or "Calibration stopped before completion.",
            )


def validate_pixel_size_calibration(model: Any, settings: dict) -> None:
    """Reject conflicting work and invalid motion before changing camera settings.

    Parameters
    ----------
    model : Model
        Microscope model, before or after camera buffer negotiation.
    settings : dict
        Immutable request copied from the popup.
    """
    if model.is_acquiring:
        raise RuntimeError("Stop the current acquisition before calibrating.")
    if getattr(model, "_resolution_change_task", None) is not None:
        raise RuntimeError("Wait for the microscope or zoom change before calibrating.")
    # The signal/data handshake acknowledges one exposure at a time, even
    # when averaging. Resolve dynamic repeat counts exactly as the DAQ does.
    state = model.configuration["experiment"]["MicroscopeState"]
    template = state.get("waveform_template", "Default")
    repeat, expand = get_waveform_template_parameters(
        template, model.configuration.get("waveform_templates", {}), state
    )
    if (repeat, expand) != (1, 1):
        raise ValueError(
            f"Calibration requires one camera trigger per exposure. The {template!r} "
            f"waveform uses repeat={repeat}, expand={expand}. Choose a single-frame "
            "template and a unidirectional readout before calibrating."
        )
    PixelSizeCalibration(model, settings)


def start_pixel_size_calibration(model: Any, settings: dict) -> None:
    """Validate again after camera negotiation and start model worker threads.

    Parameters
    ----------
    model : Model
        Idle model with negotiated camera buffers.
    settings : dict
        Frozen calibration request.
    """
    validate_pixel_size_calibration(model, settings)
    model.imaging_mode = "single"
    model._pixel_size_calibrating = True
    model._pixel_size_calibration_error = ""
    model.is_acquiring = True
    model.is_save = False
    model.image_writer = None
    workers_ready = threading.Event()
    startup_failed = threading.Event()
    started_threads: list[threading.Thread] = []

    def run_signal() -> None:
        """Report failures outside the feature container and release the data loop."""
        workers_ready.wait()
        if startup_failed.is_set():
            return
        try:
            model.run_acquisition()
        except Exception as error:
            model._pixel_size_calibration_error = str(error)
            model.signal_acquisition_complete = False
            model.logger.exception("Optical calibration signal acquisition failed")
            model.event_queue.put(("warning", f"Optical calibration failed: {error}"))
        finally:
            # Camera polling is gated during stage motion. A failed signal
            # worker must stop that wait instead of relying on camera timeout.
            model.stop_acquisition = True

    def run_data() -> None:
        """Unwind camera errors that occur before the standard data-loop cleanup."""
        workers_ready.wait()
        if startup_failed.is_set():
            return
        try:
            model.run_data_process()
        except Exception as error:
            model.stop_acquisition = True
            model.signal_acquisition_complete = False
            model.logger.exception("Optical calibration data acquisition failed")
            if model._pixel_size_calibrating:
                model._pixel_size_calibration_error = str(error)
                model.event_queue.put(
                    ("warning", f"Optical calibration failed: {error}")
                )
                if model.pause_data_ready_lock.locked():
                    model.pause_data_ready_lock.release()
                try:
                    model.end_acquisition()
                except Exception:
                    model.logger.exception(
                        "Unable to clean up calibration data failure"
                    )
                finally:
                    model.show_img_pipe.send("stop")
            # If end_acquisition raised, it already released calibration state
            # and run_data_process's finally already sent the stop notification.

    try:
        if not model.prepare_acquisition():
            raise RuntimeError("Could not prepare the camera for calibration.")
        model.active_microscope.set_stage_position_cache_policy("single")
        model._pixel_size_calibration_frame_ready = threading.Event()
        model.signal_container, model.data_container = load_features(
            model,
            [
                {
                    "name": PixelSizeCalibration,
                    "args": (settings, model._pixel_size_calibration_frame_ready),
                }
            ],
        )
        model.signal_thread = threading.Thread(
            target=run_signal, name="Pixel calibration signal"
        )
        model.data_thread = threading.Thread(
            target=run_data, name="Pixel calibration data"
        )
        model.signal_thread.start()
        started_threads.append(model.signal_thread)
        model.data_thread.start()
        started_threads.append(model.data_thread)
        workers_ready.set()
    except Exception:
        model.stop_acquisition = True
        startup_failed.set()
        workers_ready.set()
        # Workers cannot touch hardware until both starts succeed. Join any
        # started worker before teardown releases the calibration command guard.
        for thread in started_threads:
            thread.join()
        try:
            model.end_acquisition()
        except Exception:
            model.logger.exception("Unable to clean up calibration startup failure")
        raise
