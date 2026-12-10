"""Deterministic SDK substitute; never imports or loads vendor libraries."""

from collections import deque
import numpy as np


class Frame:
    def __init__(self, array, identifier=0):
        self.array, self.frame_id = array, identifier
        self.freed = False
        self.offsets = (0, 0)

    def pixels(self, shape, dtype):
        if self.freed or self.array.shape != shape or self.array.dtype != dtype:
            raise RuntimeError("invalid fake payload")
        return self.array


class FakeSDK:
    version = "4.06.01"

    def __init__(self):
        self.values = dict(
            DeviceModelName="HZ-21000-G",
            Width=32,
            Height=16,
            WidthMax=32,
            HeightMax=16,
            OffsetX=0,
            OffsetY=0,
            BinningHorizontal=1,
            BinningVertical=1,
            ShortExposureMode=False,
            Exposure=1000,
            FrameRate=100,
            PixelFormat="Mono8",
            TriggerSelector="FrameStart",
            TriggerMode="Off",
            TriggerSource="Line0",
            AcquisitionMode="Continuous",
            AcquisitionFrameCount=1,
            PtpMode="TwoStep",
            GPI_4_Mode="Exposure",
            GPI_Start_Exp_Mode="GPI_4",
            GPI_Start_Exp_Event="Rising_Edge",
            GPI_End_Exp_Mode="GPI_4",
            GPI_4_Debounce_Count=50,
            Trigger_Delay=0,
            GPO_0_Mode="Exposure",
            GPO_0_Polarity=False,
        )
        self.choices = dict(
            PixelFormat=("Mono8", "Mono10", "Mono10Packed"),
            TriggerSelector=("FrameStart", "AcquisitionStart"),
            TriggerMode=("On", "Off"),
            TriggerSource=("Software", "Hardware", "Line0"),
            GPI_4_Mode=("Exposure", "Test_Gen_Uart_Rxd"),
            GPI_Start_Exp_Mode=("GPI_2", "GPI_4", "GPI_5"),
            GPI_Start_Exp_Event=("Rising_Edge", "Falling_Edge"),
            GPI_End_Exp_Mode=("GPI_2", "GPI_4", "GPI_5", "Internal"),
            GPO_0_Mode=("Exposure", "Readout"),
            AcquisitionMode=("MultiFrame", "Continuous"),
            PtpMode=("Off", "TwoStep"),
        )
        self.frames = deque()
        self.allocations = []
        self.events = []
        self.sequence = 1
        self.fail = {}
        self.deliver = True
        self.reorder = True
        self.started = False
        self.closed = False
        self.overwrite_on_queue = False

    def check(self, name):
        self.events.append(name)
        error = self.fail.pop(name, None)
        if error:
            raise error

    def describe(self, name):
        if name not in self.values:
            return {"available": False}
        info = dict(available=True, writable=True)
        if name in self.choices:
            return dict(info, type=6, choices=self.choices[name])
        if isinstance(self.values[name], bool):
            return dict(info, type=2)
        if isinstance(self.values[name], str):
            return dict(info, type=5)
        minimum, maximum, increment = 1, 1_000_000, 1
        if name in ("Width", "Height"):
            minimum, increment = 4, 4
            maximum = (
                self.values[name + "Max"]
                - self.values["OffsetX" if name == "Width" else "OffsetY"]
            )
        elif name in ("OffsetX", "OffsetY"):
            minimum, increment = 0, 2
            size = "Width" if name == "OffsetX" else "Height"
            maximum = self.values[size + "Max"] - self.values[size]
        elif name in ("GPI_4_Debounce_Count", "Trigger_Delay"):
            minimum = 0
        elif name == "Exposure":
            minimum, increment = 100, 10
        elif name == "FrameRate":
            maximum = 100
        return dict(info, type=0, minimum=minimum, maximum=maximum, increment=increment)

    def get(self, name):
        return self.values[name]

    def set(self, name, value):
        self.check("set:" + name)
        info = self.describe(name)
        if "choices" in info:
            assert value in info["choices"]
        elif info["type"] == 0:
            if (
                not info["minimum"] <= value <= info["maximum"]
                or (value - info["minimum"]) % info["increment"]
            ):
                raise ValueError("range/increment")
        self.values[name] = value

    def command(self, name):
        self.check(name)
        if name == "AcquisitionStart":
            self.started = True
        elif name == "AcquisitionStop":
            self.started = False
        elif name == "TriggerSoftware":
            assert self.started
            if self.deliver:
                shape = self.values["Height"], self.values["Width"]
                dtype = "uint8" if self.values["PixelFormat"] == "Mono8" else "uint16"
                array = (
                    (
                        np.arange(np.prod(shape)).reshape(shape)
                        * (1 if dtype == "uint8" else 2)
                        + self.sequence
                    )
                    % (256 if dtype == "uint8" else 1024)
                ).astype(dtype)
                # A spatially distinctive source makes row-order checks meaningful.
                self.frames.append(
                    Frame(array[::-1].copy() if self.reorder else array, self.sequence)
                )
                self.frames[-1].offsets = self.values["OffsetX"], self.values["OffsetY"]
                self.sequence += 1

    def open_stream(self):
        self.check("open_stream")

    def allocate(self, shape, depth, receive):
        self.check("allocate")
        frame = Frame(np.zeros(shape, dtype="uint8" if depth == 8 else "uint16"))
        self.allocations.append(frame)
        return frame

    def free(self, frame):
        self.check("free")
        assert not frame.freed
        frame.freed = True

    def fetch(self, timeout_ms):
        assert 0 <= timeout_ms <= 100
        self.check("fetch")
        return self.frames.popleft() if self.frames else None

    def queue(self, frame):
        self.check("queue")
        if self.overwrite_on_queue:
            frame.array.fill(0)

    def requires_line_reorder(self):
        return True

    def convert(self, source, target):
        self.check("convert")
        target.array[:] = source.array[::-1] if self.reorder else source.array
        if target.array.dtype == np.dtype("uint16"):
            target.array <<= 6

    def close_stream(self):
        self.check("close_stream")

    def close(self):
        self.check("close")
        self.closed = True
