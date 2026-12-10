# Copyright (c) 2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Serialized camera ownership, receive-pool lifetime and checked frame copies."""

from __future__ import annotations

from threading import RLock
import time
from typing import Any

import numpy as np

from .sdk import SDK, SDKError


class EmergentConnection:
    """One shared physical connection with one exclusive acquisition owner."""

    def __init__(self, sdk: Any) -> None:
        self.sdk = sdk
        self.lock = RLock()
        self.owner = None
        self.fault: str | None = None
        self.closed = False
        self.stream = False
        self.started = False
        self.receiving = False
        self.discarded_on_stop = 0
        self.buffers: list[Any] = []
        self.convert_buffer = None
        self.identity: dict[str, Any] = {}

    @classmethod
    def open(cls, binding_path: str, serial: str) -> EmergentConnection:
        connection = cls(SDK(binding_path, serial))
        try:
            connection.sdk.open()
            connection.identity = {
                "serial_number": serial,
                "model": connection.sdk.get("DeviceModelName"),
                "sdk_version": connection.sdk.version,
            }
            if connection.identity["model"] not in (
                "HZ-21000-G",
                "HZ-21000GM",
                "HZ-21000-G-M",
                "HZ-21000-G-M-E2",
            ):
                raise ValueError(
                    f"Expected HZ-21000-G monochrome camera: {connection.identity}"
                )
            return connection
        except Exception as error:
            try:
                connection.close()
            except Exception:
                error.cleanup_handle = connection
            raise

    def claim(self, owner: object) -> None:
        if self.closed or self.fault:
            raise RuntimeError(
                f"Emergent connection unavailable: {self.fault or 'closed'}"
            )
        if self.owner is not None and self.owner is not owner:
            raise RuntimeError("Emergent camera is in use by another microscope")
        self.owner = owner

    def require_owner(self, owner: object) -> None:
        if self.owner is not owner:
            raise RuntimeError("Emergent operation requires the active owner")

    def release(self, owner: object) -> None:
        self.require_owner(owner)
        if self.stream or self.buffers or self.convert_buffer is not None:
            raise RuntimeError("Emergent stream cleanup is unresolved")
        self.owner = None

    def start(
        self, owner: object, shape: tuple[int, int], depth: int, count: int
    ) -> None:
        with self.lock:
            self.claim(owner)
            if self.stream:
                raise RuntimeError("Emergent stream is already open")
            if (
                not 2 <= count <= 64
                or (count + 1) * np.prod(shape) * (1 if depth == 8 else 2)
                > 2_000_000_000
            ):
                raise ValueError("Emergent receive pool exceeds its configured limits")
            self.discarded_on_stop = 0
            try:
                self.offsets = self.sdk.get("OffsetX"), self.sdk.get("OffsetY")
                self.stream = True  # retain ownership even on uncertain open failure
                self.sdk.open_stream()
                for _ in range(count):
                    frame = self.sdk.allocate(shape, depth, True)
                    self.buffers.append(frame)
                    self.sdk.queue(frame)
                self.convert_buffer = self.sdk.allocate(shape, depth, False)
                self.started = True
                self.sdk.command("AcquisitionStart")
                self.receiving = True
            except Exception:
                try:
                    self.stop(owner)
                except Exception as cleanup:
                    self.fault = f"Partial acquisition cleanup failed: {cleanup}"
                raise

    def trigger(self, owner: object) -> None:
        with self.lock:
            self.require_owner(owner)
            if not self.started or self.fault:
                raise RuntimeError(
                    "Emergent camera is not ready for a software command"
                )
            self.sdk.command("TriggerSoftware")

    def read_into(
        self, owner: object, target: np.ndarray, timeout_ms: int = 20
    ) -> int | None:
        """Copy and requeue before publishing; no SDK view escapes this method."""
        with self.lock:
            self.require_owner(owner)
            if self.fault:
                raise RuntimeError(self.fault)
            frame = self.sdk.fetch(timeout_ms)
            if frame is None:
                return None
            try:
                if frame.offsets != self.offsets:
                    raise RuntimeError(
                        "Emergent frame ROI offset differs from configured geometry"
                    )
                raw = frame.pixels(target.shape, target.dtype)
                if target.dtype == np.dtype("uint16") and raw.max() > 1023:
                    raise RuntimeError(
                        "Mono10 raw data is not right-aligned 10-bit output"
                    )
                if not self.sdk.requires_line_reorder():
                    # Only unpacked GVSP Mono8/Mono10 reach this path. With no
                    # reorder handle, vendor conversion merely rescales Mono10.
                    # Preserve native quantitative values and avoid that round trip.
                    np.copyto(target, raw, casting="no")
                else:
                    self.sdk.convert(frame, self.convert_buffer)
                    pixels = self.convert_buffer.pixels(target.shape, target.dtype)
                    if target.dtype == np.dtype("uint16"):
                        if np.any(pixels & 63):
                            raise RuntimeError(
                                "Mono10 converted data is not left-aligned"
                            )
                        np.right_shift(pixels, 6, out=target)
                    else:
                        np.copyto(target, pixels, casting="no")
            except Exception:
                try:
                    self.sdk.queue(frame)
                except Exception as error:
                    self.fault = f"Failed frame return: {error}"
                raise
            # Metadata is borrowed too: preserve it before returning the DMA buffer.
            identifier = frame.frame_id
            # Never retry an ambiguous requeue, including overwrite warnings.
            try:
                self.sdk.queue(frame)
            except Exception as error:
                self.fault = f"Frame integrity/return failure: {error}"
                raise
            return identifier

    def stop(self, owner: object) -> None:
        """Stop, bound the drain, free original allocations, then close stream."""
        with self.lock:
            self.require_owner(owner)
            if self.started:
                try:
                    self.sdk.command("AcquisitionStop")
                except SDKError as error:
                    if error.code != 272:
                        raise
                self.started = False
            # A failed OpenStream can leave the vendor receiver null. Keep the
            # close obligation, but never drain a stream that did not finish
            # starting: eSDK 4.06.01 GetFrame can segfault in that state.
            if self.receiving:
                deadline = time.monotonic() + 2.0
                while True:
                    try:
                        frame = self.sdk.fetch(20)
                    except SDKError as error:
                        if error.code != 272:
                            raise
                        break
                    if frame is None:
                        break
                    self.discarded_on_stop += 1
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Emergent stream did not drain after stop")
                self.receiving = False
            # Remove each allocation only after a confirmed release. The SDK layer
            # treats device-loss returns as released, per the vendor contract.
            while self.buffers:
                self.sdk.free(self.buffers[-1])
                self.buffers.pop()
            if self.convert_buffer is not None:
                self.sdk.free(self.convert_buffer)
                self.convert_buffer = None
            if self.stream:
                self.sdk.close_stream()
                self.stream = False

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            if self.owner is not None:
                self.stop(self.owner)
            self.sdk.close()
            self.closed = True
            self.owner = None
