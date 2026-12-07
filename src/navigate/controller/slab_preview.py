# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Bounded camera feedback, independent of hardware control and disk writing."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from queue import Empty
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageTk

from navigate.model.slab_preview import SlabPreviewPacket
from navigate.view.main_window_content.slab_preview import SlabPreviewView

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreviewDisplaySettings:
    """Tk-free snapshot of display preferences and available canvas space."""

    width: int
    height: int
    autoscale: bool
    minimum: float
    maximum: float
    colormap: str


def render_preview(
    packet: SlabPreviewPacket, settings: PreviewDisplaySettings
) -> tuple[np.ndarray, np.ndarray]:
    """Scale/LUT a thumbnail and calculate its histogram off the Tk thread.

    Parameters
    ----------
    packet : SlabPreviewPacket
        Independently owned raw thumbnail and its frame identity.
    settings : PreviewDisplaySettings
        Immutable display preferences captured on the Tk thread.

    Returns
    -------
    rgb : numpy.ndarray
        Eight-bit RGB pixels fitted to the available canvas, in raw orientation.
    counts : numpy.ndarray
        Counts for 64 bins spanning the thumbnail's raw intensity range.
    """
    pixels = packet.pixels
    if pixels.ndim != 2 or max(pixels.shape) > 1024 or pixels.dtype.kind not in "uif":
        raise ValueError("Invalid slab thumbnail")
    low, high = settings.minimum, settings.maximum
    if settings.autoscale:
        low, high = float(np.min(pixels)), float(np.max(pixels))
    if not np.isfinite((low, high)).all() or high < low:
        raise ValueError("Display maximum must be at least the minimum")
    scaled = np.clip(
        (pixels.astype(np.float32) - low) * (255 / max(high - low, 1)), 0, 255
    )
    gray = scaled.astype(np.uint8)
    factor = min(
        max(1, settings.width) / gray.shape[1], max(1, settings.height) / gray.shape[0]
    )
    size = (
        max(1, round(gray.shape[1] * factor)),
        max(1, round(gray.shape[0] * factor)),
    )
    gray = cv2.resize(gray, size, interpolation=cv2.INTER_NEAREST)
    if settings.colormap == "Gray":
        rgb = cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)
    else:
        cmap = {"Inferno": cv2.COLORMAP_INFERNO, "Viridis": cv2.COLORMAP_VIRIDIS}[
            settings.colormap
        ]
        rgb = cv2.cvtColor(cv2.applyColorMap(gray, cmap), cv2.COLOR_BGR2RGB)
    counts, _ = np.histogram(pixels, bins=64)
    return rgb, counts


class SlabImageFeedback:
    """One disposable queue, one render job and one retained thumbnail.

    All methods except the nested worker execute on the existing Tk event pump.
    Hidden/paused displays drain without rendering. Each acquisition gets a new
    model generation; late worker completions are also rejected by a UI epoch.
    """

    def __init__(self, parent: Any) -> None:
        self.parent = parent
        self.output = parent.slab_preview_queue
        self.view = SlabPreviewView(parent.view.camera_waveform.camera_tab)
        self.view.close_button.configure(command=self.close)
        self.request_id: str | None = None
        self.generation: str | None = None
        self.last_packet: SlabPreviewPacket | None = None
        self._settings: PreviewDisplaySettings | None = None
        self._epoch = 0
        self._inflight = False
        self._visible = False
        self._busy = False
        self._accept_until = 0.0
        self._next = 0.0
        self._error: str | None = None
        self._status = "Waiting for a camera frame"
        self._photo = None
        self._image_item = self.view.canvas.create_image(0, 0, anchor="center")

    def start(self, request_id: str) -> None:
        """Reserve the display before the acquisition RPC can deliver events."""
        self._epoch += 1
        self.request_id, self.generation = request_id, None
        self.last_packet = self._settings = None
        self._busy, self._visible = True, True
        self._error = None
        self._status = "Waiting for a camera frame"
        self.view.status.set(self._status)
        self.view.identity.set("")
        self.view.canvas.itemconfigure(self._image_item, image="")
        self._photo = None
        self.view.histogram.delete("all")
        self.view.paused.set(False)
        self.view.close_button.configure(state="disabled")
        self.view.place(x=0, y=0, relwidth=1, relheight=1)
        self.view.lift()
        self.parent.view.camera_waveform.select(
            self.parent.view.camera_waveform.camera_tab
        )

    def handle_status(self, payload: dict[str, Any]) -> None:
        """Keep received previews distinct from authoritative save/count status."""
        if payload.get("request_id") != self.request_id:
            return
        if payload.get("preview_generation"):
            self.generation = payload["preview_generation"]
        if payload.get("preview_error"):
            self._error = payload["preview_error"]
        status = str(payload.get("status", ""))
        if status in ("complete", "failed", "cancelled", "recovered"):
            self._busy = payload.get("cleanup_safe") is not True
            self._accept_until = time.monotonic() + 1.0
            self.view.close_button.configure(
                state="disabled" if self._busy else "normal"
            )
        self._status = f"Continuous Slab: {status} — last received image"
        self._update_status()

    def _update_status(self) -> None:
        suffix = " • display paused" if self.view.paused.get() else ""
        if self._error:
            suffix += f" • preview unavailable: {self._error} (acquisition continues)"
        self.view.status.set(self._status + suffix)

    def close(self) -> None:
        """Release the Camera tab without changing acquisition or hardware state."""
        if self._busy:
            return
        self._epoch += 1
        self._visible = False
        self.last_packet = None
        self._photo = None
        self.view.place_forget()

    def shutdown(self) -> None:
        """Invalidate late render completions; never wait for image delivery."""
        self._epoch += 1
        self._visible = False

    def pump(self) -> None:
        """Schedule bounded optional work after control events on the Tk pump."""
        if not self._visible:
            return
        now = time.monotonic()
        if self._inflight or now < self._next:
            return
        self._next = now + 0.2
        epoch, request, generation = self._epoch, self.request_id, self.generation
        visible = self._visible and bool(self.view.winfo_viewable())
        paused = self.view.paused.get()
        settings = None
        if self._visible:
            self._update_status()
        if visible and not self._error:
            try:
                settings = PreviewDisplaySettings(
                    min(2048, self.view.canvas.winfo_width()),
                    min(2048, self.view.canvas.winfo_height()),
                    self.view.autoscale.get(),
                    float(self.view.minimum.get()),
                    float(self.view.maximum.get()),
                    self.view.colormap.get(),
                )
                if (
                    not np.isfinite((settings.minimum, settings.maximum)).all()
                    or settings.maximum < settings.minimum
                ):
                    raise ValueError("Invalid contrast limits")
            except ValueError:
                self.view.status.set(
                    "Enter valid contrast limits; acquisition continues"
                )
        previous, previous_settings = self.last_packet, self._settings
        accept = self._busy or now < self._accept_until
        if not accept and (
            settings is None or previous is None or settings == previous_settings
        ):
            return
        self._inflight = True

        def worker() -> None:
            packet, result, error = previous, None, None
            try:
                try:
                    incoming = self.output.get_nowait()
                except Empty:
                    incoming = None
                if (
                    accept
                    and visible
                    and not paused
                    and isinstance(incoming, SlabPreviewPacket)
                    and incoming.request_id == request
                    and incoming.generation == generation
                ):
                    packet = incoming
                if (
                    settings is not None
                    and packet is not None
                    and (packet is not previous or settings != previous_settings)
                ):
                    result = render_preview(packet, settings)
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                logger.exception("Optional slab display failed")
            self.parent._run_on_main_thread(
                self._finish, epoch, paused, packet, settings, result, error
            )

        try:
            self.parent.threads_pool.createThread("slab_preview", worker)
        except Exception as error:
            self._inflight = False
            self._error = str(error)

    def _finish(
        self,
        epoch: int,
        paused: bool,
        packet: SlabPreviewPacket | None,
        settings: PreviewDisplaySettings | None,
        result: tuple[np.ndarray, np.ndarray] | None,
        error: str | None,
    ) -> None:
        self._inflight = False
        if epoch != self._epoch or not self._visible:
            return
        if error:
            self._error = error
            self._update_status()
        if result is None or paused != self.view.paused.get():
            return
        try:
            rgb, counts = result
            self._photo = ImageTk.PhotoImage(
                Image.fromarray(rgb), master=self.view.canvas
            )
            self.view.canvas.itemconfigure(self._image_item, image=self._photo)
            self.view.canvas.coords(
                self._image_item,
                self.view.canvas.winfo_width() / 2,
                self.view.canvas.winfo_height() / 2,
            )
            self.last_packet, self._settings = packet, settings
            self._present_identity(packet)
            width = self.view.histogram.winfo_width()
            points = [0, 55]
            for i, count in enumerate(counts):
                points.extend(
                    (i * width / len(counts), 55 - 50 * count / max(1, counts.max()))
                )
            points.extend((width, 55))
            self.view.histogram.delete("all")
            self.view.histogram.create_polygon(points, fill="#5686b8", outline="")
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
            logger.exception("Optional slab presentation failed")
            self._update_status()

    def _present_identity(self, packet: SlabPreviewPacket) -> None:
        record = packet.record
        stream = record.receipt.stream
        self.view.identity.set(
            f"Camera {stream.camera_id} • view {record.view_id} • channel {record.channel_id}\n"
            f"Height {record.height_index + 1} • row {record.row_index + 1} • frame {record.frame_ordinal + 1} • {packet.direction}\n"
            f"Sweep {stream.sweep_id} • attempt {stream.attempt_id} • "
            f"{packet.original_shape[1]} × {packet.original_shape[0]} {packet.original_dtype} • preview stride {packet.stride}"
        )
