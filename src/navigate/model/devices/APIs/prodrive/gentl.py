# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Bounded, exclusively owned Harvesters transport for complete Yooka images.

Harvesters 1.4.3 exposes GenTL buffers through ``Buffer.module`` and requeues
incomplete buffers internally. Its INCOMPLETE_BUFFER callback therefore becomes
a sticky loss here. Synchronous ``try_fetch`` avoids background fetch's unbounded
wait. Convenience timestamp fallbacks are deliberately avoided: only a producer
supplied nanosecond timestamp is recorded. ``stop`` is not proof of a drained
camera; the acquisition coordinator must establish that before stopping.

One logical stream and one complete unpacked image component are required. This
does not implement two-card image assembly or establish 21F full-rate operation.
The Yooka 5.0 manual lists Mono8, Mono10 and Mono12 as unpacked pixel formats.
Packed formats require a separately qualified conversion and are rejected here.

References
----------
https://github.com/genicam/harvesters/blob/1.4.3/src/harvesters/core.py
https://harvesters.readthedocs.io/en/latest/reference/harvester_core.html
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from math import isfinite
from numbers import Integral, Real
from threading import RLock
from types import MappingProxyType
from typing import Any, Callable

import numpy as np
import numpy.typing as npt


class GenTLError(RuntimeError):
    """A transport operation could not be confirmed."""


class GenTLNodeError(GenTLError):
    """A feature was unavailable, inaccessible or failed its readback."""


class GenTLIntegrityError(GenTLError):
    """A delivered image or independently observed transport event was invalid."""


class GenTLOpenError(GenTLError):
    """Opening failed and the factory must retain the attached cleanup owner."""

    def __init__(self, message: str, cleanup_handle: _OpenCleanup) -> None:
        super().__init__(message)
        self.cleanup_handle = cleanup_handle


class _OpenCleanup:
    """Recover child-before-parent cleanup after partial SDK initialization."""

    def __init__(self, harvester: Any, acquirer: Any) -> None:
        self._harvester, self._acquirer = harvester, acquirer
        self._destroyed, self._closed = acquirer is None, False
        self._lock = RLock()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            if not self._destroyed:
                self._acquirer.destroy()
                self._destroyed = True
            self._harvester.reset()
            self._closed = True


_FORMATS = {
    "Mono8": np.dtype("uint8"),
    "Mono10": np.dtype("uint16"),
    "Mono12": np.dtype("uint16"),
}


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


class GenTLFrame:
    """A producer-owned image lease, valid only until successful release.

    Copy pixels into caller-owned storage before releasing the lease. A failed
    queue retains ownership so cleanup can be retried without freeing DMA memory.
    """

    def __init__(
        self,
        connection: GenTLConnection,
        buffer: Any,
        data: npt.NDArray[Any],
        frame_id: int,
        timestamp_ns: int | None,
        pixel_format: str,
    ) -> None:
        self._connection, self._buffer, self._data = connection, buffer, data
        self.frame_id, self.timestamp_ns = frame_id, timestamp_ns
        self.pixel_format = pixel_format
        self.shape, self.dtype = data.shape, data.dtype
        self._released = False

    @property
    def released(self) -> bool:
        """Whether the producer has successfully reclaimed this buffer."""
        return self._released

    def copy(self, target: npt.NDArray[Any]) -> None:
        """Copy exact pixels while retaining the producer's buffer ownership."""
        with self._connection.lock:
            if self._released:
                raise GenTLError("Cannot copy a released GenTL frame")
            if (
                not isinstance(target, np.ndarray)
                or target.shape != self.shape
                or target.dtype != self.dtype
                or not target.flags.writeable
            ):
                raise ValueError(
                    "Target must have the frame's exact writable shape/dtype"
                )
            np.copyto(target, self._data, casting="no")

    def release(self) -> None:
        """Return the buffer once; retain a failed queue for explicit retry."""
        with self._connection.lock:
            if self._released:
                return
            try:
                self._buffer.queue()
            except Exception as exc:
                self._connection._queue_failures.add(id(self))
                raise GenTLError(
                    "Failed to return GenTL buffer; ownership retained"
                ) from exc
            self._connection._queue_failures.discard(id(self))
            self._connection._frames.pop(id(self), None)
            self._released = True


class GenTLConnection:
    """One shared GenTL connection with a transaction lock and exclusive owner.

    Use :meth:`open` to load the optional runtime only on explicit device opening.
    A microscope wrapper must share this object through Navigate's device factory.
    """

    def __init__(
        self,
        harvester: Any,
        acquirer: Any,
        callback_base: type,
        access_checks: (
            tuple[Callable[[Any], bool], Callable[[Any], bool]] | None
        ) = None,
    ) -> None:
        self.lock = RLock()
        self._harvester, self._acquirer = harvester, acquirer
        self._access_checks = access_checks
        self._owner: object | None = None
        self._active = self._closed = self._rollback_failed = self._stop_failed = False
        self._queue_failures: set[int] = set()
        self._rejected_frames: dict[int, GenTLFrame] = {}
        self._frames: dict[int, GenTLFrame] = {}
        self._errors: list[str] = []
        self._shape: tuple[int, int] | None = None
        self._offsets: tuple[int, int] | None = None
        self._pixel_format: str | None = None
        self._buffer_limit = 0
        self._underrun_baseline: int | None = None
        self.identity: Mapping[str, str] = MappingProxyType({})
        self._transport_info: dict[str, Any] = {}
        self._close_started = self._destroyed = False
        connection = self

        class IncompleteCallback(callback_base):  # type: ignore[misc]
            def emit(self, context: object = None) -> None:
                # Callback may run under the fetch transaction on this thread.
                with connection.lock:
                    connection._record_error("Producer reported an incomplete image")

        self._callback = IncompleteCallback()
        acquirer.add_callback(acquirer.Events.INCOMPLETE_BUFFER, self._callback)

    @classmethod
    def open(
        cls,
        cti_path: str,
        serial_number: str,
        *,
        expected_model: str | None = None,
        expected_vendor: str | None = None,
        harvester_factory: Callable[[], Any] | None = None,
        callback_base: type | None = None,
        access_checks: (
            tuple[Callable[[Any], bool], Callable[[Any], bool]] | None
        ) = None,
    ) -> GenTLConnection:
        """Open one explicitly selected camera through its installed producer.

        The factory/callback/access hooks support deterministic transport tests;
        ordinary callers use the installed Harvesters and GenApi implementation.
        Producer paths stay in their original SDK installation directory.
        """
        if (
            not isinstance(cti_path, str)
            or not cti_path.strip()
            or not isinstance(serial_number, str)
            or not serial_number.strip()
        ):
            raise ValueError("An explicit producer path and camera serial are required")
        if harvester_factory is None:
            try:
                genapi = import_module("genicam.genapi")
                harvesters = import_module("harvesters.core")
            except ImportError as exc:
                raise GenTLError(
                    "Install Navigate's optional Prodrive/Harvesters dependencies "
                    "and the Apollo GenTL producer"
                ) from exc
            harvester_factory, callback_base = harvesters.Harvester, harvesters.Callback
            access_checks = (genapi.is_readable, genapi.is_writable)
        if callback_base is None:
            raise ValueError("An injected producer requires its callback base")
        assert harvester_factory is not None
        harvester, acquirer = harvester_factory(), None
        try:
            harvester.add_file(cti_path)
            harvester.update()
            candidates = [
                item
                for item in harvester.device_info_list
                if item.serial_number == serial_number
            ]
            if len(candidates) != 1:
                raise GenTLError("Camera serial must identify exactly one GenTL device")
            acquirer = harvester.create({"serial_number": serial_number})
            if len(acquirer.data_streams) != 1:
                raise GenTLError(
                    "Exactly one logical complete-image GenTL stream is required"
                )
            connection = cls(harvester, acquirer, callback_base, access_checks)
            identity = {
                key: connection.read_node(name)
                for key, name in (
                    ("vendor", "DeviceVendorName"),
                    ("model", "DeviceModelName"),
                    ("serial_number", "DeviceSerialNumber"),
                )
            }
            if any(
                not isinstance(value, str) or not value.strip()
                for value in identity.values()
            ):
                raise GenTLError(
                    "Camera identity requires actual nonempty "
                    "vendor/model/serial readbacks"
                )
            if (
                identity["serial_number"] != serial_number
                or expected_model is not None
                and identity["model"] != expected_model
                or expected_vendor is not None
                and identity["vendor"] != expected_vendor
            ):
                raise GenTLError("Camera identity differs from the requested device")
            connection.identity = MappingProxyType(identity)
            try:
                api_version = "harvesters " + version("harvesters")
            except PackageNotFoundError:
                api_version = None
            try:
                genicam_version = version("genicam")
            except PackageNotFoundError:
                genicam_version = None
            try:
                producer_version = acquirer.system.node_map.TLVersion.value
            except Exception:  # noqa: BLE001 - optional producer metadata
                producer_version = None
            connection._transport_info = {
                "cti_path": cti_path,
                "api_version": api_version,
                "genicam_version": genicam_version,
                "producer_version": (
                    producer_version if isinstance(producer_version, str) else None
                ),
                "stream_count": len(acquirer.data_streams),
                "minimum_buffers": _integer(
                    acquirer.min_num_buffers, "producer minimum buffers", 1
                ),
                "stable_copy": True,
            }
            return connection
        except BaseException as exc:
            cleanup = _OpenCleanup(harvester, acquirer)
            try:
                cleanup.close()
            except Exception as cleanup_error:  # noqa: BLE001 - retain recovery owner
                raise GenTLOpenError(
                    f"Open failed: {exc}; cleanup failed: {cleanup_error}", cleanup
                ) from exc
            raise

    @property
    def active(self) -> bool:
        """Whether acquisition may still own active producer resources."""
        return self._active

    @property
    def running(self) -> bool:
        """Whether the producer may still be running, including a failed start."""
        return self._active

    @property
    def claimed(self) -> bool:
        """Whether an acquisition owner retains this connection."""
        return self._owner is not None

    @property
    def cleanup_failed(self) -> bool:
        """Whether unresolved cleanup forbids releasing the shared owner."""
        return bool(self._rollback_failed or self._stop_failed or self._queue_failures)

    @property
    def held_frames(self) -> int:
        """Number of producer leases still owned by the consumer."""
        return len(self._frames)

    @property
    def errors(self) -> tuple[str, ...]:
        """Sticky integrity observations for the current acquisition epoch."""
        return tuple(self._errors)

    @property
    def stable_copy(self) -> bool:
        """Copies retain the producer lease until the caller explicitly releases it."""
        return True

    @property
    def transport_info(self) -> Mapping[str, Any]:
        """Return runtime identity and freshly inspected effective payload metadata."""
        with self.lock:
            result = dict(self._transport_info)
            try:
                size, source = self._effective_payload()
                result.update(payload_size=size, payload_source=source)
            except Exception as exc:  # noqa: BLE001 - retain unavailable evidence
                result.update(
                    payload_size=None, payload_source=None, payload_error=str(exc)
                )
            return MappingProxyType(result)

    def _effective_payload(self) -> tuple[int, str]:
        if self._closed or len(self._acquirer.data_streams) != 1:
            raise GenTLError(
                "One open logical stream is required for payload inspection"
            )
        stream = self._acquirer.data_streams[0].module
        if stream.defines_payload_size():
            return (
                _integer(stream.payload_size, "payload_size", 1),
                "GenTL stream payload_size",
            )
        return (
            _integer(self.read_node("PayloadSize"), "PayloadSize", 1),
            "remote PayloadSize",
        )

    def stream_statistics(self) -> tuple[dict[str, int], dict[str, str]]:
        """Read actual optional GenTL counters, retaining unsupported-counter errors."""
        with self.lock:
            values, errors = {}, {}
            if self._closed or len(self._acquirer.data_streams) != 1:
                raise GenTLError("One open stream is required for statistics")
            stream = self._acquirer.data_streams[0].module
            for name in ("num_delivered", "num_underrun", "num_awaiting_delivery"):
                try:
                    values[name] = _integer(getattr(stream, name), name)
                except Exception as exc:  # noqa: BLE001 - optional producer counters
                    errors[name] = str(exc)
            return values, errors

    def _check_underrun(self) -> None:
        if self._underrun_baseline is None:
            return
        try:
            value = _integer(
                self._acquirer.data_streams[0].module.num_underrun, "num_underrun"
            )
        except Exception:  # noqa: BLE001 - loss of previously confirmed evidence
            self._record_error(
                "Previously available stream underrun counter became unreadable"
            )
            return
        if value != self._underrun_baseline:
            self._record_error(
                "Producer stream underrun counter changed during acquisition"
            )

    def _record_error(self, message: str) -> None:
        if len(self._errors) < 16:
            self._errors.append(message[:512])

    def _require_owner(self, owner: object) -> None:
        if self._closed or owner is None or self._owner is not owner:
            raise GenTLError("Operation requires the current open connection owner")

    def mark_cleanup_failed(self, owner: object, reason: str) -> None:
        """Retain every alias's reservation after wrapper-level restore uncertainty."""
        with self.lock:
            self._require_owner(owner)
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("Cleanup failure requires an explicit reason")
            self._rollback_failed = True
            self._record_error(reason)

    def claim(self, owner: object) -> None:
        """Reserve the connection without touching camera settings."""
        with self.lock:
            if (
                owner is None
                or self._closed
                or self._close_started
                or self.cleanup_failed
                or self._owner is not None
                and self._owner is not owner
            ):
                raise GenTLError("GenTL connection is unavailable or already reserved")
            self._owner = owner

    def release(self, owner: object) -> None:
        """Release only a stopped, fully returned and confirmed-clean connection."""
        with self.lock:
            self._require_owner(owner)
            if self._active or self._frames or self.cleanup_failed:
                raise GenTLError(
                    "GenTL ownership retained until all cleanup is confirmed"
                )
            self._owner = None

    def _node(self, name: str) -> Any:
        if self._closed or not isinstance(name, str) or not name:
            raise GenTLNodeError("A valid feature on an open connection is required")
        try:
            return getattr(self._acquirer.remote_device.node_map, name)
        except Exception as exc:
            raise GenTLNodeError(f"Feature {name} is unavailable: {exc}") from exc

    def read_node(self, name: str) -> Any:
        """Read an actual remote-device value; never fabricate a fallback."""
        with self.lock:
            try:
                return self._node(name).value
            except Exception as exc:
                raise GenTLNodeError(f"Cannot read {name}: {exc}") from exc

    def read_nodes(self, names: Iterable[str]) -> tuple[dict[str, Any], dict[str, str]]:
        """Return confirmed values and explicit per-feature read failures."""
        values, errors = {}, {}
        with self.lock:
            for name in names:
                try:
                    values[name] = self.read_node(name)
                except GenTLNodeError as exc:
                    errors[name] = str(exc)
        return values, errors

    def describe_node(self, name: str) -> dict[str, Any]:
        """Inspect reported limits, choices and access without guessing missing data."""
        with self.lock:
            node = self._node(name)
            result: dict[str, Any] = {
                "value": self.read_node(name),
                "readable": None,
                "writable": None,
                "errors": {},
            }
            for key, attribute in (
                ("minimum", "min"),
                ("maximum", "max"),
                ("increment", "inc"),
                ("choices", "symbolics"),
            ):
                try:
                    value = getattr(node, attribute)
                    result[key] = tuple(value) if key == "choices" else value
                except Exception as exc:  # noqa: BLE001 - preserve unsupported metadata
                    result[key] = () if key == "choices" else None
                    result["errors"][key] = str(exc)
            if self._access_checks is not None:
                for key, operation in zip(
                    ("readable", "writable"), self._access_checks
                ):
                    try:
                        result[key] = bool(operation(node))
                    except Exception as exc:  # noqa: BLE001 - preserve access failures
                        result["errors"][key] = str(exc)
            result["symbols"] = result["choices"]
            return result

    def write_nodes(self, owner: object, values: Mapping[str, Any]) -> dict[str, Any]:
        """Write in supplied dependency order, verify, and roll back on failure."""
        with self.lock:
            self._require_owner(owner)
            if self._active or self.cleanup_failed:
                raise GenTLError(
                    "Cannot change features during acquisition or unresolved cleanup"
                )
            snapshots, confirmed = [], {}
            try:
                for name, value in values.items():
                    node = self._node(name)
                    snapshots.append((name, node.value))
                    node.value = value
                    confirmed[name] = node.value
                    if confirmed[name] != value:
                        raise GenTLNodeError(
                            f"Feature {name} readback differs from request"
                        )
                for name, value in values.items():
                    confirmed[name] = self.read_node(name)
                    if confirmed[name] != value:
                        raise GenTLNodeError(
                            f"Feature {name} changed after dependent configuration"
                        )
                return confirmed
            except Exception as exc:
                failures = []
                for name, original in reversed(snapshots):
                    try:
                        node = self._node(name)
                        node.value = original
                        if node.value != original:
                            raise GenTLNodeError(
                                f"Feature {name} restoration readback differs"
                            )
                    except Exception as cleanup:  # noqa: BLE001 - restore every feature
                        failures.append(str(cleanup))
                if failures:
                    self._rollback_failed = True
                    raise GenTLNodeError(
                        f"Configuration failed: {exc}; rollback failed: "
                        f"{'; '.join(failures)}"
                    ) from exc
                raise GenTLNodeError(
                    f"Configuration failed and was restored: {exc}"
                ) from exc

    def restore_failed_settings(self, owner: object, values: Mapping[str, Any]) -> None:
        """Restore a retained settings snapshot while idle, then clear its latch.

        The caller must retain the exact pre-operation values and shared owner.
        A stream, outstanding lease or failed stop still forbids this operation.

        Parameters
        ----------
        owner : object
            Token retaining exclusive ownership after the failed transaction.
        values : Mapping[str, Any]
            Exact pre-operation feature values to restore and verify.
        """
        with self.lock:
            self._require_owner(owner)
            if (
                self._active
                or self._frames
                or self._stop_failed
                or self._queue_failures
            ):
                raise GenTLError("Confirm stream cleanup before restoring settings")
            if not values:
                raise ValueError("A retained settings snapshot is required")
            for name, value in values.items():
                self._node(name).value = value
            for name, value in values.items():
                if self.read_node(name) != value:
                    raise GenTLNodeError(f"Feature {name} restoration readback differs")
            self._rollback_failed = False

    def execute_node(self, owner: object, name: str) -> None:
        """Execute a documented camera command under the shared transaction lock."""
        with self.lock:
            self._require_owner(owner)
            try:
                self._node(name).execute()
            except Exception as exc:
                raise GenTLNodeError(f"Command {name} failed: {exc}") from exc

    def start(self, owner: object, num_buffers: int) -> None:
        """Allocate a bounded stream and start its already-configured camera."""
        with self.lock:
            self._require_owner(owner)
            count = _integer(num_buffers, "num_buffers", 1)
            if self._active or self._frames or self.cleanup_failed:
                raise GenTLError("Previous acquisition resources are still owned")
            if len(self._acquirer.data_streams) != 1:
                raise GenTLError("Exactly one logical GenTL data stream is required")
            if self.read_node("AcquisitionMode") != "Continuous":
                raise GenTLError(
                    "Continuous mode is required for bounded GenTL allocation"
                )
            width, height = (
                _integer(self.read_node(key), key, 1) for key in ("Width", "Height")
            )
            offsets = tuple(
                _integer(self.read_node(key), key) for key in ("OffsetX", "OffsetY")
            )
            pixel_format = self.read_node("PixelFormat")
            if pixel_format not in _FORMATS:
                raise GenTLError("Only unpacked Mono8, Mono10 and Mono12 are supported")
            minimum = _integer(
                self._acquirer.min_num_buffers, "producer minimum buffers", 1
            )
            if count < minimum:
                raise GenTLError("Requested buffer count is below the producer minimum")
            self._acquirer.num_buffers = count
            if self._acquirer.num_buffers != count:
                raise GenTLError("Producer buffer-count readback differs")
            if self._acquirer.data_streams[0].module.is_grabbing() is not False:
                raise GenTLError(
                    "Producer stream must be confirmed stopped before start"
                )
            payload_bytes, _ = self._effective_payload()
            if (
                _integer(payload_bytes, "payload_size", 1)
                != width * height * _FORMATS[pixel_format].itemsize
            ):
                raise GenTLError(
                    "Producer payload does not describe one complete unpacked image"
                )
            self._shape, self._pixel_format, self._buffer_limit = (
                (height, width),
                pixel_format,
                count,
            )
            self._offsets = (offsets[0], offsets[1])
            self._errors.clear()
            self._underrun_baseline = self.stream_statistics()[0].get("num_underrun")
            self._active = True  # Failed starts still require an explicit stop.
            try:
                self._acquirer.start(run_as_thread=False)
            except Exception as exc:
                self._record_error("GenTL start failed before readiness was confirmed")
                raise GenTLError(
                    "GenTL start failed; acquisition ownership retained"
                ) from exc

    def fetch(self, owner: object, timeout_s: float) -> GenTLFrame | None:
        """Fetch at most one complete image with a positive, finite wait bound."""
        with self.lock:
            self._require_owner(owner)
            if (
                isinstance(timeout_s, bool)
                or not isinstance(timeout_s, Real)
                or not isfinite(timeout_s)
                or timeout_s <= 0
            ):
                raise ValueError("Fetch timeout must be finite and positive")
            if not self._active or self.cleanup_failed:
                raise GenTLError("A confirmed active producer is required")
            self._check_underrun()
            if self._errors:
                raise GenTLIntegrityError(self._errors[0])
            if len(self._frames) >= self._buffer_limit:
                raise GenTLError("Return an owned GenTL frame before fetching another")
            buffer = self._acquirer.try_fetch(timeout=float(timeout_s))
            self._check_underrun()
            if self._errors:
                if buffer is not None:
                    self._reject_buffer(buffer)
                raise GenTLIntegrityError(self._errors[0])
            if buffer is None:
                return None
            try:
                if isinstance(buffer, (list, tuple)):
                    raise GenTLIntegrityError("Multiple GenTL streams are unsupported")
                if buffer.module.is_complete() is not True:
                    raise GenTLIntegrityError("GenTL buffer is incomplete")
                components = buffer.payload.components
                if len(components) != 1:
                    raise GenTLIntegrityError(
                        "Exactly one complete image component is required"
                    )
                component = components[0]
                shape = (
                    _integer(component.height, "height", 1),
                    _integer(component.width, "width", 1),
                )
                if (
                    shape != self._shape
                    or component.delivered_image_height != shape[0]
                    or component.x_padding != 0
                    or component.y_padding != 0
                    or (component.x_offset, component.y_offset) != self._offsets
                ):
                    raise GenTLIntegrityError(
                        "Partial, padded or offset image payload is unsupported"
                    )
                if component.data_format != self._pixel_format:
                    raise GenTLIntegrityError(
                        "Delivered pixel format differs from configured format"
                    )
                data = component.data
                if (
                    not isinstance(data, np.ndarray)
                    or data.dtype != _FORMATS[component.data_format]
                    or data.size != shape[0] * shape[1]
                    or not data.flags.c_contiguous
                ):
                    raise GenTLIntegrityError(
                        "Image payload size, dtype or layout is invalid"
                    )
                frame_id = _integer(buffer.module.frame_id, "frame_id")
                try:
                    timestamp = buffer.module.timestamp_ns
                except Exception:  # noqa: BLE001 - optional producer timestamp
                    timestamp = None
                if timestamp is not None:
                    timestamp = _integer(timestamp, "timestamp_ns")
                frame = GenTLFrame(
                    self,
                    buffer,
                    data.reshape(shape),
                    frame_id,
                    timestamp,
                    component.data_format,
                )
                self._frames[id(frame)] = frame
                return frame
            except Exception as exc:
                self._record_error(str(exc))
                self._reject_buffer(buffer)
                raise GenTLIntegrityError(f"Rejected GenTL image: {exc}") from exc

    def _reject_buffer(self, buffer: Any) -> None:
        # Keep rejected-buffer leases too if returning them fails.
        frames = []
        for item in buffer if isinstance(buffer, (list, tuple)) else (buffer,):
            if item is None:
                continue
            frame = GenTLFrame(
                self, item, np.empty((0, 0), dtype=np.uint8), 0, None, "invalid"
            )
            self._frames[id(frame)] = frame
            self._rejected_frames[id(frame)] = frame
            frames.append(frame)
        failures = []
        for frame in frames:
            try:
                frame.release()
            except GenTLError as exc:
                failures.append(str(exc))
            finally:
                if frame.released:
                    self._rejected_frames.pop(id(frame), None)
        if failures:
            raise GenTLError(
                "Rejected buffers retain ownership: " + "; ".join(failures)
            )

    def stop(self, owner: object) -> None:
        """Stop after all delivered leases return; this does not prove tail drain."""
        with self.lock:
            self._require_owner(owner)
            self._reject_pending()
            if self._frames:
                raise GenTLError("Return all GenTL frames before stopping acquisition")
            if not self._active:
                return
            try:
                stream = self._acquirer.data_streams[0].module
                if stream.is_grabbing() is not False:
                    # GenTL 1.6 ACQ_STOP_FLAGS_KILL=1. Confirm stop before the
                    # consumer may revoke DMA memory; Harvesters logs and
                    # suppresses errors from its own internal stop call.
                    stream.stop_acquisition(1)
                if stream.is_grabbing() is not False:
                    raise GenTLError("Producer stream remained active after stop")
                self._acquirer.stop()
                if stream.is_grabbing() is not False:
                    raise GenTLError(
                        "Producer stream stopped state could not be confirmed"
                    )
            except Exception as exc:
                self._stop_failed = True
                raise GenTLError("GenTL stop failed; owner retained") from exc
            self._active = self._stop_failed = False

    def _reject_pending(self) -> None:
        failures = []
        for frame in tuple(self._rejected_frames.values()):
            try:
                frame.release()
                self._rejected_frames.pop(id(frame), None)
            except GenTLError as exc:
                failures.append(str(exc))
        if failures:
            raise GenTLError(
                "Rejected buffers retain ownership: " + "; ".join(failures)
            )

    def close(self) -> None:
        """Close only an unclaimed connection after successful external cleanup."""
        with self.lock:
            if self._closed:
                return
            if self.claimed or self._active or self._frames or self.cleanup_failed:
                raise GenTLError(
                    "Cannot close a reserved or incompletely cleaned connection"
                )
            self._close_started = True
            if not self._destroyed:
                self._acquirer.destroy()
                self._destroyed = True
            self._harvester.reset()
            self._closed = True
