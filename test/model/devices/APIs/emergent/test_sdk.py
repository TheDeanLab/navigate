"""Native boundary validation using owned Python memory and fake C functions."""

from types import SimpleNamespace

import numpy as np
import pytest

from navigate.model.devices.APIs.emergent.sdk import NativeFrame, SDK, SDKError


@pytest.fixture
def sdk():
    cffi = pytest.importorskip("cffi")
    ffi = cffi.FFI()
    sdk = object.__new__(SDK)
    sdk.ffi = ffi
    sdk.serial = "02017643"
    sdk.handle = 1
    sdk.lib = SimpleNamespace(
        EVT_ERROR_AGAIN=11,
        EVT_ERROR_SRCH=3,
        EVT_ERROR_DEVICE_LOST_CONNECTION=272,
        EVT_ERROR_GENICAM_NOT_MATCH=281,
        GVSP_PIX_MONO8=1,
        GVSP_PIX_MONO10=3,
        CONVERT_PIX_MONO8=0x21084001,
        CONVERT_PIX_MONO16=0x21104002,
    )
    return sdk


def test_missing_binding_is_actionable(tmp_path):
    with pytest.raises(RuntimeError, match="build"):
        SDK(str(tmp_path / "missing.so"), "02017643")


@pytest.mark.parametrize(
    "code,cleanup,raises",
    [
        (0, False, False),
        (272, True, False),
        (272, False, True),
        (77, True, True),
        (11, False, True),
    ],
)
def test_status_classification_preserves_code(sdk, code, cleanup, raises):
    sdk.lib.operation = lambda: code
    if raises:
        with pytest.raises(SDKError) as caught:
            sdk.call("operation", released_on_disconnect=cleanup)
        assert caught.value.code == code
        assert caught.value.serial == "02017643"
    else:
        assert sdk.call("operation", released_on_disconnect=cleanup) == code


def test_required_string_size_is_respected(sdk):
    expected = "A" * 600
    sizes = []

    def read(handle, name, buffer, capacity, required):
        sizes.append(capacity)
        required[0] = len(expected) + 1
        if capacity <= len(expected):
            return 34
        sdk.ffi.memmove(buffer, expected.encode() + b"\0", len(expected) + 1)
        return 0

    sdk.lib.read = read
    assert sdk._string("read", "PixelFormat") == expected
    assert sizes == [256, 602]


@pytest.mark.parametrize("depth", [8, 10])
def test_padded_native_rows_are_borrowed_read_only(sdk, depth):
    dtype = np.dtype("uint8" if depth == 8 else "uint16")
    data = np.arange(12, dtype=dtype).reshape(3, 4)
    native = sdk.ffi.new("unsigned char[]", data.tobytes())
    pointer = SimpleNamespace(
        size_y=3,
        size_x=3,
        pixel_type=1 if depth == 8 else 3,
        stride=4 * dtype.itemsize,
        bufferSize=data.nbytes,
        imagePtr=native,
        padding_x=0,
        padding_y=0,
        trailer_size_y=0,
    )
    frame = NativeFrame(sdk, pointer)
    pixels = frame.pixels((3, 3), dtype)
    np.testing.assert_array_equal(pixels, data[:, :3])
    assert not pixels.flags.writeable
    pointer.padding_y = 3653
    np.testing.assert_array_equal(frame.pixels((3, 3), dtype), data[:, :3])
    pointer.pixel_type = (
        sdk.lib.CONVERT_PIX_MONO8 if depth == 8 else sdk.lib.CONVERT_PIX_MONO16
    )
    with pytest.raises(RuntimeError, match="format"):
        frame.pixels((3, 3), dtype)
    converted = NativeFrame(sdk, pointer, converted=True)
    np.testing.assert_array_equal(converted.pixels((3, 3), dtype), data[:, :3])
    pointer.pixel_type = 1 if depth == 8 else 3
    pointer.bufferSize = 1
    with pytest.raises(RuntimeError, match="payload"):
        frame.pixels((3, 3), dtype)
    pointer.bufferSize = data.nbytes
    pointer.stride = -1
    with pytest.raises(RuntimeError, match="stride"):
        frame.pixels((3, 3), dtype)


def test_version_mismatch_fails_before_device_calls(tmp_path, monkeypatch, sdk):
    from navigate.model.devices.APIs.emergent import sdk as module

    path = tmp_path / "_navigate_emergent.so"
    path.touch()
    sdk.lib.EVT_SDKVersion = lambda: sdk.ffi.new("char[]", b"4.06.02")
    sdk.lib.navigate_esdk_version = lambda: sdk.ffi.new("char[]", b"4.06.01")
    monkeypatch.setattr(
        module.importlib.util,
        "spec_from_file_location",
        lambda *args: SimpleNamespace(
            loader=SimpleNamespace(exec_module=lambda module: None)
        ),
    )
    monkeypatch.setattr(
        module.importlib.util,
        "module_from_spec",
        lambda spec: SimpleNamespace(ffi=sdk.ffi, lib=sdk.lib),
    )
    with pytest.raises(RuntimeError, match="mismatch"):
        SDK(str(path), "02017643")


def test_missing_stride_does_not_guess_padded_rows(sdk):
    pointer = SimpleNamespace(
        size_y=2,
        size_x=3,
        pixel_type=1,
        stride=0,
        bufferSize=8,
        imagePtr=sdk.ffi.new("unsigned char[]", 8),
        padding_x=1,
        padding_y=0,
        trailer_size_y=0,
    )
    with pytest.raises(RuntimeError, match="stride"):
        NativeFrame(sdk, pointer).pixels((2, 3), np.dtype("uint8"))


def test_receive_timeout_is_distinct_from_disconnect(sdk):
    sdk.ffi.cdef("typedef struct { int placeholder; } EmergentFrame;")
    sdk.lib.EVT_CameraGetFrame = lambda *args: 11
    assert sdk.fetch(20) is None
    sdk.lib.EVT_CameraGetFrame = lambda *args: 272
    with pytest.raises(SDKError) as caught:
        sdk.fetch(20)
    assert caught.value.code == 272


def test_documented_disconnect_release_is_not_retried(sdk):
    calls = []
    sdk.lib.EVT_ReleaseFrameBuffer = lambda *args: calls.append(args) or 272
    frame = SimpleNamespace(pointer=object())
    sdk.free(frame)
    assert len(calls) == 1


def test_native_uint32_limits_write_and_readback(sdk):
    sdk.ffi.cdef("struct EvtParamAttribute { int dataType; int accessMode; };")
    state = {"value": 1000}

    def attr(handle, name, target):
        target.dataType = 0
        target.accessMode = 4
        return 0

    sdk.lib.EVT_CameraGetParamAttr = attr

    def output(value):
        def read(handle, name, target):
            target[0] = value() if callable(value) else value
            return 0

        return read

    sdk.lib.EVT_CameraGetUInt32Param = output(lambda: state["value"])
    sdk.lib.EVT_CameraGetUInt32ParamMin = output(100)
    sdk.lib.EVT_CameraGetUInt32ParamMax = output(2000)
    sdk.lib.EVT_CameraGetUInt32ParamInc = output(10)

    def write(handle, name, value):
        state["value"] = value
        return 0

    sdk.lib.EVT_CameraSetUInt32Param = write
    sdk.set("Exposure", 1020)
    assert sdk.get("Exposure") == 1020
    for invalid in (True, 99, 101, 2001):
        with pytest.raises(ValueError, match="range/increment"):
            sdk.set("Exposure", invalid)
    sdk.lib.EVT_CameraSetUInt32Param = lambda *args: 0
    with pytest.raises(RuntimeError, match="readback"):
        sdk.set("Exposure", 1030)


def test_unavailable_features_are_not_mistaken_for_disconnects(sdk):
    sdk.ffi.cdef("struct EvtParamAttribute { int dataType; int accessMode; };")
    sdk.lib.EVT_CameraGetParamAttr = lambda *args: 3
    assert sdk.describe("OptionalNode") == {"available": False}
    for code in (272, 281, 22):
        sdk.lib.EVT_CameraGetParamAttr = lambda *args: code
        with pytest.raises(SDKError):
            sdk.describe("OptionalNode")


@pytest.mark.parametrize("enabled", [False, True])
def test_line_reorder_requirement_comes_from_native_handle(sdk, enabled):
    pointer = sdk.ffi.cast("void *", 1) if enabled else sdk.ffi.NULL
    sdk.lib.EVT_GetLinesReorderHandle = lambda handle: pointer
    assert sdk.requires_line_reorder() is enabled
