# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Lossy, independently owned camera thumbnails; never part of the save ledger."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from math import ceil
from queue import Full
from typing import Any

import numpy as np

from navigate.model.frame_pipeline import FrameRecord, OwnedFrame
from navigate.model.sweep_contract import SweepSpec

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SlabPreviewPacket:
    """A received camera plane with explicit identity and provisional geometry.

    ``record`` retains the receipt clock/source and camera capture epoch. Positions
    are planned, not measured. Pixels are a detached, decimated raw plane, never
    a writer buffer. Receiving this packet does not establish saved-frame validity.
    """

    request_id: str
    generation: str
    record: FrameRecord
    direction: str
    original_shape: tuple[int, int]
    original_dtype: str
    stride: int
    pixels: np.ndarray


class SlabPreviewPublisher:
    """Offer at most five thumbnails per second without waiting for a consumer.

    The queue must have a single slot. A full queue drops the new preview: unlike
    reading from a multiprocessing queue, put_nowait cannot wait on a partially
    written pipe message. The consumer drains while paused/hidden. Only this
    disposable queue may use cancel_join_thread; durable writers are unaffected.
    """

    def __init__(self, output: Any, request_id: str, generation: str) -> None:
        self.output = output
        self.request_id = request_id
        self.generation = generation
        self.error: str | None = None
        self._next = 0.0

    def offer(self, frame: OwnedFrame, spec: SweepSpec) -> None:
        """Copy before writer ownership transfers; isolate every preview failure.

        Parameters
        ----------
        frame : OwnedFrame
            Stable camera copy still owned by the receiving coordinator.
        spec : SweepSpec
            Execution attempt supplying the physical scan direction.
        """
        if self.error or self.output is None:
            return
        try:
            now = time.monotonic()
            if now < self._next:
                return
            self._next = now + 0.2
            pixels = frame.pixels
            stride = max(1, ceil(max(pixels.shape) / 1024))
            thumbnail = pixels[::stride, ::stride].copy(order="C")
            thumbnail.setflags(write=False)
            packet = SlabPreviewPacket(
                self.request_id,
                self.generation,
                frame.record,
                "forward" if spec.sweep.signed_step_um > 0 else "reverse",
                tuple(pixels.shape),
                str(pixels.dtype),
                stride,
                thumbnail,
            )
            self.output.put_nowait(packet)
        except Full:
            pass
        except Exception as error:
            self.error = str(error) or type(error).__name__
            logger.exception("Slab preview disabled; acquisition continues")
