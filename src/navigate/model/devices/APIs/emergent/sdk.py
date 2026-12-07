# Copyright (c) 2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Typed access to the optional, header-compiled Emergent C facade."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import numpy as np


class SDKError(RuntimeError):
    """Preserve the operation, device and numerical SDK result."""

    def __init__(
        self, operation: str, code: int, serial: str = "", node: str = ""
    ) -> None:
        self.operation, self.code, self.serial, self.node = (
            operation,
            int(code),
            serial,
            node,
        )
        detail = f" ({node})" if node else ""
        super().__init__(
            f"Emergent {serial}: {operation}{detail} returned SDK status {code}"
        )


class NativeFrame:
    """A borrowed SDK buffer; the allocation owner is retained separately."""

    def __init__(self, sdk: SDK, pointer: Any, *, converted: bool = False) -> None:
        self.sdk, self.pointer = sdk, pointer
        self.converted = converted

    @property
    def frame_id(self) -> int:
        return int(self.pointer.frame_id)

    @property
    def offsets(self) -> tuple[int, int]:
        return int(self.pointer.offset_x), int(self.pointer.offset_y)

    def pixels(self, shape: tuple[int, int], dtype: np.dtype) -> np.ndarray:
        """Validate native layout before exposing a temporary read-only view."""
        frame, ffi = self.pointer, self.sdk.ffi
        height, width = shape
        expected = (
            self.sdk.lib.GVSP_PIX_MONO8
            if dtype.itemsize == 1
            else self.sdk.lib.GVSP_PIX_MONO10
        )
        if self.converted:
            expected = (
                self.sdk.lib.CONVERT_PIX_MONO8
                if dtype.itemsize == 1
                else self.sdk.lib.CONVERT_PIX_MONO16
            )
        row_bytes = width * dtype.itemsize
        # Only infer tight packing when the full payload proves it. A missing
        # stride with padded rows must never silently become a different image.
        stride = int(frame.stride)
        if stride == 0:
            if frame.padding_x or frame.bufferSize != height * row_bytes:
                raise RuntimeError("Ambiguous Emergent row stride")
            stride = row_bytes
        # Only expose image rows. Vertical padding describes a trailing region;
        # it does not shift imagePtr or enlarge the borrowed NumPy view. HZ ROI
        # frames can report nonzero padding_y with a tightly packed image buffer.
        required = (height - 1) * stride + row_bytes
        if (
            (frame.size_y, frame.size_x) != shape
            or frame.pixel_type != expected
            or stride < row_bytes
            or stride % dtype.itemsize
            or frame.bufferSize < required
            or frame.imagePtr == ffi.NULL
            or frame.trailer_size_y
        ):
            raise RuntimeError(
                "Invalid Emergent frame shape, format, stride or payload"
            )
        array = np.ndarray(
            shape,
            dtype=dtype,
            buffer=ffi.buffer(frame.imagePtr, required),
            strides=(stride, dtype.itemsize),
        )
        array.flags.writeable = False
        return array


class SDK:
    """One native camera handle. All calls are serialized by the transport."""

    def __init__(self, binding_path: str, serial: str) -> None:
        path = Path(binding_path).expanduser().resolve()
        if not path.is_file():
            raise RuntimeError(
                "Emergent binding is missing; build it with python -m navigate.model.devices.APIs.emergent.build"
            )
        try:
            spec = importlib.util.spec_from_file_location("_navigate_emergent", path)
            if spec is None or spec.loader is None:
                raise ImportError("Expected a compiled _navigate_emergent extension")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except (ImportError, OSError) as error:
            raise RuntimeError(
                f"Unable to load Emergent binding {path}: {error}"
            ) from error
        self.ffi, self.lib = module.ffi, module.lib
        self.serial, self.handle = serial, 0
        self.version = self.ffi.string(self.lib.EVT_SDKVersion()).decode()
        compiled = self.ffi.string(self.lib.navigate_esdk_version()).decode()
        if self.version != compiled or compiled != "4.06.01":
            raise RuntimeError(
                f"Emergent SDK mismatch: compiled {compiled}, loaded {self.version}; reviewed version is 4.06.01"
            )
        # Force CFFI's compiled layout validation before opening a device.
        self.ffi.sizeof("EmergentFrame")
        for field in ("frame_id", "imagePtr", "bufferSize", "timestamp", "nsecs"):
            self.ffi.offsetof("EmergentFrame", field)

    def call(
        self, operation: str, *args: Any, released_on_disconnect: bool = False
    ) -> int:
        """Raise typed failures, honoring documented cleanup effects only."""
        code = int(getattr(self.lib, operation)(*args))
        if code and not (
            released_on_disconnect and code == self.lib.EVT_ERROR_DEVICE_LOST_CONNECTION
        ):
            node = (
                args[1].decode("ascii")
                if len(args) > 1 and isinstance(args[1], bytes)
                else ""
            )
            raise SDKError(operation, code, self.serial, node)
        return code

    def open(self) -> None:
        devices = self.ffi.new("LabviewDeviceSet *")
        try:
            self.call("EVT_ListDevices", devices, False)
            matches = []
            for index in range(devices.countDevice):
                info = self.ffi.new("LabviewDeviceInfo *")
                self.call("EVT_GetDeviceInfo", devices, info, index)
                if self.ffi.string(info.serialNumber).decode() == self.serial:
                    matches.append(index)
            if len(matches) != 1:
                raise RuntimeError(
                    f"Expected one Emergent camera with serial {self.serial}, found {len(matches)}"
                )
            handle = self.ffi.new("Camera_Handle *")
            try:
                self.call("EVT_CameraOpen", handle, devices, matches[0])
            finally:
                # Preserve a partially opened handle for explicit failure cleanup.
                self.handle = handle[0]
        finally:
            self.lib.EVT_DeviceInfoSetCleanup(devices)

    def describe(self, name: str) -> dict[str, Any]:
        attr = self.ffi.new("struct EvtParamAttribute *")
        try:
            self.call("EVT_CameraGetParamAttr", self.handle, name.encode(), attr)
        except SDKError as error:
            if error.code == self.lib.EVT_ERROR_SRCH:
                return {"available": False}
            raise
        info = {
            "available": attr.accessMode in (2, 3, 4),
            "writable": attr.accessMode in (2, 4),
            "type": int(attr.dataType),
        }
        if info["available"] and attr.dataType == 0:
            for key, suffix in (
                ("minimum", "Min"),
                ("maximum", "Max"),
                ("increment", "Inc"),
            ):
                value = self.ffi.new("unsigned int *")
                self.call(
                    "EVT_CameraGetUInt32Param" + suffix,
                    self.handle,
                    name.encode(),
                    value,
                )
                info[key] = int(value[0])
        if info["available"] and attr.dataType == 6:
            info["choices"] = tuple(
                item.strip()
                for item in self._string("EVT_CameraGetEnumParamRange", name).split(",")
                if item.strip()
            )
        return info

    def _string(self, operation: str, name: str) -> str:
        # Use the SDK's required-size result; bound malformed responses.
        capacity = 256
        while capacity <= 65536:
            data = self.ffi.new("char[]", capacity)
            size = self.ffi.new("unsigned long *")
            code = int(
                getattr(self.lib, operation)(
                    self.handle, name.encode(), data, capacity, size
                )
            )
            if size[0] > capacity:
                capacity = int(size[0]) + 1
                continue
            if code:
                raise SDKError(operation, code, self.serial, name)
            return self.ffi.string(data, capacity).decode("ascii")
        raise RuntimeError(f"Oversized Emergent string: {name}")

    def get(self, name: str) -> Any:
        info = self.describe(name)
        kind = info.get("type")
        if not info["available"]:
            raise ValueError(f"Unavailable Emergent feature: {name}")
        if kind in (5, 6):
            return self._string(
                (
                    "EVT_CameraGetStringParam"
                    if kind == 5
                    else "EVT_CameraGetStringEnumParam"
                ),
                name,
            )
        if kind in (0, 2):
            value = self.ffi.new("unsigned int *" if kind == 0 else "unsigned char *")
            self.call(
                "EVT_CameraGetUInt32Param" if kind == 0 else "EVT_CameraGetBoolParam",
                self.handle,
                name.encode(),
                value,
            )
            return int(value[0]) if kind == 0 else bool(value[0])
        raise ValueError(f"Unsupported Emergent feature type for {name}: {kind}")

    def set(self, name: str, value: Any) -> None:
        info = self.describe(name)
        if not info.get("writable"):
            if self.get(name) == value:
                return
            raise ValueError(f"Emergent feature is not writable: {name}")
        kind = info["type"]
        if kind == 6:
            if value not in info["choices"]:
                raise ValueError(f"Unsupported {name}: {value}")
            self.call(
                "EVT_CameraSetEnumParam", self.handle, name.encode(), value.encode()
            )
        elif kind == 0:
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not info["minimum"] <= value <= info["maximum"]
                or (value - info["minimum"]) % max(1, info["increment"])
            ):
                raise ValueError(f"Invalid range/increment for {name}: {value}")
            self.call("EVT_CameraSetUInt32Param", self.handle, name.encode(), value)
        elif kind == 2 and isinstance(value, bool):
            self.call("EVT_CameraSetBoolParam", self.handle, name.encode(), value)
        else:
            raise ValueError(f"Unsupported write to {name}")
        if self.get(name) != value:
            raise RuntimeError(f"Emergent {name} readback differs from {value}")

    def command(self, name: str) -> None:
        self.call("EVT_CameraExecuteCommand", self.handle, name.encode())

    def open_stream(self) -> None:
        self.call("EVT_CameraOpenStream", self.handle)

    def allocate(
        self, shape: tuple[int, int], depth: int, receive: bool
    ) -> NativeFrame:
        frame = self.ffi.new("EmergentFrame *")
        frame.size_y, frame.size_x = shape
        frame.pixel_type = (
            self.lib.GVSP_PIX_MONO8 if depth == 8 else self.lib.GVSP_PIX_MONO10
        )
        self.call(
            "EVT_AllocateFrameBuffer",
            self.handle,
            frame,
            (
                self.lib.EVT_FRAME_BUFFER_ZERO_COPY
                if receive
                else self.lib.EVT_FRAME_BUFFER_DEFAULT
            ),
        )
        return NativeFrame(self, frame, converted=not receive)

    def free(self, frame: NativeFrame) -> None:
        self.call(
            "EVT_ReleaseFrameBuffer",
            self.handle,
            frame.pointer,
            released_on_disconnect=True,
        )

    def queue(self, frame: NativeFrame) -> None:
        # BADFD is fatal for quantitative capture, even though vendor calls it a warning.
        self.call("EVT_CameraQueueFrame", self.handle, frame.pointer)

    def fetch(self, timeout_ms: int) -> NativeFrame | None:
        frame = self.ffi.new("EmergentFrame *")
        try:
            self.call("EVT_CameraGetFrame", self.handle, frame, timeout_ms)
        except SDKError as error:
            if error.code == self.lib.EVT_ERROR_AGAIN:
                return None
            raise
        return NativeFrame(self, frame)

    def requires_line_reorder(self) -> bool:
        """Whether this open camera requests the vendor's row-reordering path."""
        return self.lib.EVT_GetLinesReorderHandle(self.handle) != self.ffi.NULL

    def convert(self, source: NativeFrame, target: NativeFrame) -> None:
        self.call(
            "EVT_FrameConvert",
            source.pointer,
            target.pointer,
            self.lib.EVT_CONVERT_NONE,
            self.lib.EVT_COLOR_CONVERT_NONE,
            self.lib.EVT_GetLinesReorderHandle(self.handle),
        )

    def close_stream(self) -> None:
        self.call("EVT_CameraCloseStream", self.handle, released_on_disconnect=True)

    def close(self) -> None:
        if self.handle:
            self.call("EVT_CameraClose", self.handle)
            self.handle = 0
