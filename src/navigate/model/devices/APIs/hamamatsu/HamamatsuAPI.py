# -*- coding: utf-8 -*-
"""
This file refers to `ZhuangLab <https://github.com/ZhuangLab/storm-control>`,
'dcamapi4.py' and 'dcam.py' This is a simplified version.

Constants can be found at 'dcamsdk4/inc/dcamapi4.h' and 'dcamsdk4/inc/dcamprop.h'
Function definitions can be found at 'dcamsdk4/doc/api_reference/dcamapi4_en.html'
"""

from __future__ import annotations

# Standard Library Imports
import ctypes
import logging
import math
import platform
from ctypes import (
    POINTER,
    Structure,
    addressof,
    byref,
    c_char_p,
    c_double,
    c_int32,
    c_short,
    c_uint32,
    c_void_p,
    create_string_buffer,
    sizeof,
)
from ctypes.util import find_library
from enum import IntEnum
from typing import Optional, Union, cast

# Third Party Imports
import numpy as np

# Local Imports
from navigate.model.devices.APIs.hamamatsu.frame_layout import DCAMFrameLayout
from navigate.model.devices.camera.format import CameraImageFormat
from navigate.model.devices.camera.frame_receipts import (
    CameraReceiptState,
    FrameReceiptCapabilities,
)
from navigate.model.devices.camera.quest_slab import (
    DCAMRestartRefused,
    QUEST_PROPERTIES,
    QuestReadbacks,
)
from navigate.model.frame_pipeline import FrameBatch, FrameReceipt, FrameStream

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)

# ==== load shared library ====


def _load_dcam_library() -> ctypes.CDLL:
    """Load the installed DCAM runtime using the platform's calling convention.

    Returns
    -------
    ctypes.CDLL
        Native DCAM library (a WinDLL on Windows).

    Raises
    ------
    OSError
        If the platform is unsupported or the DCAM runtime cannot be loaded.
    """
    system = platform.system()
    try:
        if system == "Windows":
            return ctypes.windll.LoadLibrary("dcamapi.dll")
        if system == "Linux":
            return ctypes.CDLL(find_library("dcamapi") or "libdcamapi.so.4")
    except OSError as exc:
        raise OSError(
            f"Unable to load DCAM-API on {system}. Install the Hamamatsu "
            "DCAM runtime for this platform and ensure its library is on the "
            f"system library search path. Original error: {exc}"
        ) from exc
    raise OSError(f"DCAM-API supports Windows and Linux, not {system}.")


__dll = _load_dcam_library()

# ==== declare constants ====
DCAMBUF_ATTACHKIND_FRAME = 0
DCAMCAP_START_SEQUENCE = -1
DCAMWAIT_CAPEVENT_FRAMEREADY = 2
DCAMWAIT_CAPEVENT_STOPPED = 16
DCAMPROP_MODE__OFF = 1  # OFF
DCAMPROP_MODE__ON = 2  # ON
DCAMPROP_OPTION_SUPPORT = 0
DCAMPROP_OPTION_NEXT = 0x01000000
DCAMPROP_ATTR_WRITABLE = 0x00020000


class DCAMPROP:
    """
    Valuable reference for understanding the values returned by the camera
    """

    class SENSORMODE(IntEnum):
        AREA = 1
        LINE = 3
        TDI = 4
        TDI_EXTENDED = 10
        PROGRESSIVE = 12
        SPLITVIEW = 14
        DUALLIGHTSHEET = 16
        PHOTONNUMBERRESOLVING = 18

    class SHUTTER_MODE(IntEnum):
        GLOBAL = 1
        ROLLING = 2

    class READOUTSPEED(IntEnum):
        SLOWEST = 1
        FASTEST = 0x7FFFFFFF

    class READOUT_DIRECTION(IntEnum):
        FORWARD = 1
        BACKWARD = 2
        BYTRIGGER = 3
        DIVERGE = 5
        FORWARDBIDIRECTION = 6
        REVERSEBIDIRECTION = 7

    class READOUT_UNIT(IntEnum):
        FRAME = 2
        BUNDLEDLINE = 3
        BUNDLEDFRAME = 4

    class CMOSMODE(IntEnum):
        NORMAL = 1
        NONDESTRUCTIVE = 2

    class OUTPUT_INTENSITY(IntEnum):
        NORMAL = 1
        TESTPATTERN = 2

    class OUTPUTDATA_OPERATION(IntEnum):
        RAW = 1
        ALIGNED = 2

    class TESTPATTERN_KIND(IntEnum):
        FLAT = 2
        IFLAT = 3
        HORZGRADATION = 4
        IHORZGRADATION = 5
        VERTGRADATION = 6
        IVERTGRADATION = 7
        LINE = 8
        ILINE = 9
        DIAGONAL = 10
        IDIAGONAL = 11
        FRAMECOUNT = 12

    class DIGITALBINNING_METHOD(IntEnum):
        MINIMUM = 1
        MAXIMUM = 2
        ODD = 3
        EVEN = 4
        SUM = 5
        AVERAGE = 6

    class TRIGGERSOURCE(IntEnum):
        INTERNAL = 1
        EXTERNAL = 2
        SOFTWARE = 3
        MASTERPULSE = 4

    class TRIGGERACTIVE(IntEnum):
        EDGE = 1
        LEVEL = 2
        SYNCREADOUT = 3
        POINT = 4

    class BUS_SPEED(IntEnum):
        SLOWEST = 1
        FASTEST = 0x7FFFFFFF

    class TRIGGER_MODE(IntEnum):
        NORMAL = 1
        PIV = 3
        START = 6

    class TRIGGERPOLARITY(IntEnum):
        NEGATIVE = 1
        POSITIVE = 2

    class TRIGGER_CONNECTOR(IntEnum):
        INTERFACE = 1
        BNC = 2
        MULTI = 3

    class INTERNALTRIGGER_HANDLING(IntEnum):
        SHORTEREXPOSURETIME = 1
        FASTERFRAMERATE = 2
        ABANDONWRONGFRAME = 3
        BURSTMODE = 4
        INDIVIDUALEXPOSURE = 7

    class SYNCREADOUT_SYSTEMBLANK(IntEnum):
        STANDARD = 1
        MINIMUM = 2

    class TRIGGERENABLE_ACTIVE(IntEnum):
        DENY = 1
        ALWAYS = 2
        LEVEL = 3
        START = 4

    class TRIGGERENABLE_POLARITY(IntEnum):
        NEGATIVE = 1
        POSITIVE = 2
        INTERLOCK = 3

    class OUTPUTTRIGGER_CHANNELSYNC(IntEnum):
        _1CHANNEL = 1
        _2CHANNELS = 2
        _3CHANNELS = 3

    class OUTPUTTRIGGER_PROGRAMABLESTART(IntEnum):
        FIRSTEXPOSURE = 1
        FIRSTREADOUT = 2

    class OUTPUTTRIGGER_SOURCE(IntEnum):
        EXPOSURE = 1
        READOUTEND = 2
        VSYNC = 3
        HSYNC = 4
        TRIGGER = 6

    class OUTPUTTRIGGER_POLARITY(IntEnum):
        NEGATIVE = 1
        POSITIVE = 2

    class OUTPUTTRIGGER_ACTIVE(IntEnum):
        EDGE = 1
        LEVEL = 2

    class OUTPUTTRIGGER_KIND(IntEnum):
        LOW = 1
        GLOBALEXPOSURE = 2
        PROGRAMABLE = 3
        TRIGGERREADY = 4
        HIGH = 5
        ANYROWEXPOSURE = 6

    class OUTPUTTRIGGER_BASESENSOR(IntEnum):
        VIEW1 = 1
        VIEW2 = 2
        ANYVIEW = 15
        ALLVIEWS = 16

    class EXPOSURETIME_CONTROL(IntEnum):
        OFF = 1
        NORMAL = 2

    class TRIGGER_FIRSTEXPOSURE(IntEnum):
        NEW = 1
        CURRENT = 2

    class TRIGGER_GLOBALEXPOSURE(IntEnum):
        NONE = 1
        ALWAYS = 2
        DELAYED = 3
        EMULATE = 4
        GLOBALRESET = 5

    class FIRSTTRIGGER_BEHAVIOR(IntEnum):
        STARTEXPOSURE = 1
        STARTREADOUT = 2

    class MASTERPULSE_MODE(IntEnum):
        CONTINUOUS = 1
        START = 2
        BURST = 3

    class MASTERPULSE_TRIGGERSOURCE(IntEnum):
        EXTERNAL = 1
        SOFTWARE = 2

    class MECHANICALSHUTTER(IntEnum):
        AUTO = 1
        CLOSE = 2
        OPEN = 3

    class LIGHTMODE(IntEnum):
        LOWLIGHT = 1
        HIGHLIGHT = 2

    class SENSITIVITYMODE(IntEnum):
        OFF = 1
        ON = 2
        INTERLOCK = 3

    class EMGAINWARNING_STATUS(IntEnum):
        NORMAL = 1
        WARNING = 2
        PROTECTED = 3

    class PHOTONIMAGINGMODE(IntEnum):
        _0 = 0
        _1 = 1
        _2 = 2
        _3 = 3

    class SENSORCOOLER(IntEnum):
        OFF = 1
        ON = 2
        MAX = 4

    class SENSORTEMPERATURE_STATUS(IntEnum):
        NORMAL = 0
        WARNING = 1
        PROTECTION = 2

    class SENSORCOOLERSTATUS(IntEnum):
        ERROR4 = -4
        ERROR3 = -3
        ERROR2 = -2
        ERROR1 = -1
        NONE = 0
        OFF = 1
        READY = 2
        BUSY = 3
        ALWAYS = 4
        WARNING = 5

    class REALTIMEGAINCORRECT_LEVEL(IntEnum):
        _1 = 1
        _2 = 2
        _3 = 3
        _4 = 4
        _5 = 5

    class WHITEBALANCEMODE(IntEnum):
        FLAT = 1
        AUTO = 2
        TEMPERATURE = 3
        USERPRESET = 4

    class DARKCALIB_TARGET(IntEnum):
        ALL = 1
        ANALOG = 2

    class SHADINGCALIB_METHOD(IntEnum):
        AVERAGE = 1
        MAXIMUM = 2
        USETARGET = 3

    class CAPTUREMODE(IntEnum):
        NORMAL = 1
        DARKCALIB = 2
        SHADINGCALIB = 3
        TAPGAINCALIB = 4
        BACKFOCUSCALIB = 5

    class INTERFRAMEALU_ENABLE(IntEnum):
        OFF = 1
        TRIGGERSOURCE_ALL = 2
        TRIGGERSOURCE_INTERNAL = 3

    class SHADINGCALIB_DATASTATUS(IntEnum):
        NONE = 1
        FORWARD = 2
        BACKWARD = 3
        BOTH = 4

    class TAPGAINCALIB_METHOD(IntEnum):
        AVE = 1
        MAX = 2
        MIN = 3

    class RECURSIVEFILTERFRAMES(IntEnum):
        _2 = 2
        _4 = 4
        _8 = 8
        _16 = 16
        _32 = 32
        _64 = 64

    class INTENSITYLUT_MODE(IntEnum):
        THROUGH = 1
        PAGE = 2
        CLIP = 3

    class BINNING(IntEnum):
        _1 = 1
        _2 = 2
        _4 = 4
        _8 = 8
        _16 = 16
        _1_2 = 102
        _2_4 = 204

    class COLORTYPE(IntEnum):
        BW = 0x00000001
        RGB = 0x00000002
        BGR = 0x00000003

    class BITSPERCHANNEL(IntEnum):
        _8 = 8
        _10 = 10
        _12 = 12
        _14 = 14
        _16 = 16

    class DEFECTCORRECT_MODE(IntEnum):
        OFF = 1
        ON = 2

    class DEFECTCORRECT_METHOD(IntEnum):
        CEILING = 3
        PREVIOUS = 4

    class HOTPIXELCORRECT_LEVEL(IntEnum):
        STANDARD = 1
        MINIMUM = 2
        AGGRESSIVE = 3

    class DEVICEBUFFER_MODE(IntEnum):
        THRU = 1
        SNAPSHOT = 2

    class SYSTEM_ALIVE(IntEnum):
        OFFLINE = 1
        ONLINE = 2
        ERROR = 3

    class TIMESTAMP_MODE(IntEnum):
        NONE = 1
        LINEBEFORELEFT = 2
        LINEOVERWRITELEFT = 3
        AREABEFORELEFT = 4
        AREAOVERWRITELEFT = 5

    class TIMING_EXPOSURE(IntEnum):
        AFTERREADOUT = 1
        OVERLAPREADOUT = 2
        ROLLING = 3
        ALWAYS = 4
        TDI = 5

    class TIMESTAMP_PRODUCER(IntEnum):
        NONE = 1
        DCAMMODULE = 2
        KERNELDRIVER = 3
        CAPTUREDEVICE = 4
        IMAGINGDEVICE = 5

    class FRAMESTAMP_PRODUCER(IntEnum):
        NONE = 1
        DCAMMODULE = 2
        KERNELDRIVER = 3
        CAPTUREDEVICE = 4
        IMAGINGDEVICE = 5

    class CAMERASTATUS_INTENSITY(IntEnum):
        GOOD = 1
        TOODARK = 2
        TOOBRIGHT = 3
        UNCARE = 4
        EMGAIN_PROTECTION = 5
        INCONSISTENT_OPTICS = 6
        NODATA = 7

    class CAMERASTATUS_INPUTTRIGGER(IntEnum):
        GOOD = 1
        NONE = 2
        TOOFREQUENT = 3

    class CAMERASTATUS_CALIBRATION(IntEnum):
        DONE = 1
        NOTYET = 2
        NOTRIGGER = 3
        TOOFREQUENTTRIGGER = 4
        OUTOFADJUSTABLERANGE = 5
        UNSUITABLETABLE = 6
        TOODARK = 7
        TOOBRIGHT = 8
        NOTDETECTOBJECT = 9

    class CONFOCAL_SCANMODE(IntEnum):
        SIMULTANEOUS = 1
        SEQUENTIAL = 2

    class SUBUNIT_CONTROL(IntEnum):
        NOTINSTALLED = 0
        OFF = 1
        ON = 2

    class SUBUNIT_PINHOLESIZE(IntEnum):
        ERROR = 1
        SMALL = 2
        MEDIUM = 3
        LARGE = 4

    class MODE(IntEnum):
        OFF = 1
        ON = 2


class DCAMDEV_OPEN(Structure):
    _pack_ = 8
    _fields_ = [("size", c_int32), ("index", c_int32), ("hdcam", c_void_p)]  # out

    def __init__(self):
        self.size = sizeof(DCAMDEV_OPEN)
        self.index = 0


class DCAMAPI_INIT(Structure):
    _pack_ = 8
    _fields_ = [
        ("size", c_int32),
        ("iDeviceCount", c_int32),  # out
        ("reserved", c_int32),
        ("initoptionbytes", c_int32),
        ("initoption", POINTER(c_int32)),
        ("guid", c_void_p),  # const DCAM_GUID*
    ]

    def __init__(self):
        self.size = sizeof(DCAMAPI_INIT)


class DCAMWAIT_OPEN(Structure):
    _pack_ = 8
    _fields_ = [
        ("size", c_int32),
        ("supportevent", c_int32),  # out
        ("hwait", c_void_p),  # out
        ("hdcam", c_void_p),
    ]

    def __init__(self):
        self.size = sizeof(DCAMWAIT_OPEN)


class DCAMWAIT_START(Structure):
    _pack_ = 8
    _fields_ = [
        ("size", c_int32),
        ("eventhappened", c_int32),  # out
        ("eventmask", c_int32),
        ("timeout", c_int32),
    ]

    def __init__(self):
        self.size = sizeof(DCAMWAIT_START)


class DCAMERR(IntEnum):
    # success
    SUCCESS = (
        1  # 1, no error, general success code, app should check the value is positive
    )
    ALREADYOPENED = -520093694  # 0xE1000002
    NOTSUPPORT = (
        -2147479805
    )  # 0x80000f03, camera does not support the function or property
    # with current settings
    TIMEOUT = -2147483386  # 0x80000106, timeout

    # status error
    BUSY = -2147483391  # 0x80000101, API cannot process in busy state.
    NOTREADY = -2147483389  # 0x80000103, API requires ready state.
    NOTSTABLE = -2147483388  # 0x80000104, API requires stable or unstable state.
    UNSTABLE = -2147483387  # 0x80000105, API does not support in unstable state.

    # calling error
    INVALIDCAMERA = -2147481594  # 0x80000806, invalid camera
    INVALIDHANDLE = -2147481593  # 0x80000807, invalid camera handle
    INVALIDPARAM = -2147481592  # 0x80000808, invalid parameter
    INVALIDVALUE = -2147481567  # 0x80000821, invalid property value
    OUTOFRANGE = -2147481566  # 0x80000822, value is out of range
    NOTWRITABLE = -2147481565  # 0x80000823, the property is not writable
    NOTREADABLE = -2147481564  # 0x80000824, the property is not readable
    INVALIDPROPERTYID = -2147481563  # 0x80000825, the property id is invalid


class DCAMPROP_ATTR(Structure):
    _pack_ = 8
    _fields_ = [
        ("cbSize", c_int32),
        ("iProp", c_int32),
        ("option", c_int32),
        ("iReserved1", c_int32),
        ("attribute", c_int32),
        ("iGroup", c_int32),
        ("iUnit", c_int32),
        ("attribute2", c_int32),
        ("valuemin", c_double),
        ("valuemax", c_double),
        ("valuestep", c_double),
        ("valuedefault", c_double),
        ("nMaxChannel", c_int32),
        ("iReserved3", c_int32),
        ("nMaxView", c_int32),
        ("iProp_NumberOfElement", c_int32),
        ("iProp_ArrayBase", c_int32),
        ("iPropStep_Element", c_int32),
    ]

    def __init__(self):
        self.cbSize = sizeof(DCAMPROP_ATTR)


class DCAM_TIMESTAMP(Structure):
    """DCAM timestamp ABI; its physical timing meaning is device dependent."""

    _pack_ = 8
    _fields_ = [("sec", c_uint32), ("microsec", c_int32)]


class DCAMBUF_FRAME(Structure):
    """DCAM-API 4 copy descriptor (reserved fields remain zero)."""

    _pack_ = 8
    _fields_ = [
        ("size", c_int32),
        ("iKind", c_int32),
        ("option", c_int32),
        ("iFrame", c_int32),
        ("buf", c_void_p),
        ("rowbytes", c_int32),
        ("type", c_int32),
        ("width", c_int32),
        ("height", c_int32),
        ("left", c_int32),
        ("top", c_int32),
        ("timestamp", DCAM_TIMESTAMP),
        ("framestamp", c_int32),
        ("camerastamp", c_int32),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.size = sizeof(self)


class DCAMBUF_ATTACH(Structure):
    _pack_ = 8
    _fields_ = [
        ("size", c_int32),  # sizeof(*this)
        ("iKind", c_int32),  # DCAMBUF_ATTAHKIND: DCAMBUF_ATTACHKIND_FRAME = 0
        ("buffer", POINTER(c_void_p)),  # array of buffer pointers
        ("buffercount", c_int32),  # number of pointers in array "buffer"
    ]

    def __init__(self):
        self.size = sizeof(DCAMBUF_ATTACH)


class DCAMCAP_TRANSFERINFO(Structure):
    _pack_ = 8
    _fields_ = [
        ("size", c_int32),
        ("iKind", c_int32),
        ("nNewestFrameIndex", c_int32),
        ("nFrameCount", c_int32),
    ]

    def __init__(self):
        self.size = sizeof(DCAMCAP_TRANSFERINFO)
        self.iKind = 0
        self.nNewestFrameIndex = -1
        self.nFrameCount = 0


class DCAMDATA_HDR(Structure):
    _pack_ = 8
    _fields_ = [
        ("size", c_int32),
        ("iKind", c_int32),
        ("option", c_int32),
        ("reserved2", c_int32),
    ]

    def __init__(self):
        self.size = sizeof(DCAMDATA_HDR)
        self.iKind = 0
        self.option = 0
        self.reserved2 = 0


class DCAMDATA_REGIONRECT(Structure):
    _pack_ = 8
    _fields_ = [
        ("left", c_short),
        ("top", c_short),
        ("right", c_short),
        ("bottom", c_short),
    ]


class DCAMDATA_REGION(Structure):
    _pack_ = 8
    _fields_ = [
        ("hdr", POINTER(DCAMDATA_HDR)),
        ("option", c_int32),
        ("type", c_int32),
        ("data", c_void_p),
        ("datasize", c_int32),
        ("reserved", c_int32),
    ]


class DCAMDEV_STRING(Structure):
    _fields_ = [
        ("size", c_int32),
        ("iString", c_int32),
        ("text", c_char_p),
        ("textbytes", c_int32),
    ]


property_dict = {
    "bits_per_channel": 0x00420130,
    "image_pixel_type": 0x00420270,
    "image_row_bytes": 0x00420230,
    "image_frame_bytes": 0x00420240,
    "buffer_pixel_type": 0x00420360,
    "buffer_row_bytes": 0x00420330,
    "buffer_frame_bytes": 0x00420340,
    "buffer_top_offset": 0x00420350,
    "exposure_time": 2031888,  # 0x001F0110, R/W, sec, "EXPOSURE TIME"
    "sensor_mode": 4194832,  # 0x00400210, R/W, mode,  "SENSOR MODE"
    "hot_pixel_correct_level": 0x00470030,  # HOT PIXEL CORRECT LEVEL
    "defect_correct_mode": 4653072,  # 0x00470010, R/W, mode,  "DEFECT CORRECT MODE"
    "binning": 4198672,  # 0x00401110, R/W, mode, "BINNING"
    "subarray_mode": 4202832,  # 0x00402150, R/W, mode,   "SUBARRAY MODE"
    "readout_speed": 4194576,  # 0x00400110, R/W, long,    "READOUT SPEED"
    "readout_direction": 4194608,  # 0x00400130, R/W, mode,   "READOUT DIRECTION"
    "readout_time": 4206608,  # 0x00403010, R/O, sec,   "TIMING READOUT TIME"
    "trigger_active": 1048864,  # 0x00100120, R/W, mode,   "TRIGGER ACTIVE"
    "trigger_mode": 1049104,  # 0x00100210, R/W, mode,    "TRIGGER MODE"
    "trigger_polarity": 1049120,  # 0x00100220, R/W, mode, "TRIGGER POLARITY"
    "trigger_source": 1048848,  # 0x00100110, R/W, mode,   "TRIGGER SOURCE"
    "trigger_delay": 1049184,  # 0x00100260,	/* R/W, sec,	"TRIGGER DELAY"
    "internal_line_interval": 4208720,  # 0x00403850, R/W, sec, "INTERNAL LINE INTERVAL"
    "internal_line_speed": 4208704,  # 0x00403840, R/W, m/sec,    "INTERNAL LINE SPEED"
    "image_width": 4325904,  # 0x00420210, R/O, long, "IMAGE WIDTH"
    "image_height": 4325920,  # 0x00420220, R/O, long,    "IMAGE HEIGHT"
    "exposuretime_control": 2031920,  # 0x001F0130, R/W, mode,
    # "EXPOSURE TIME CONTROL"
    "subarray_hpos": 4202768,  # 0x00402110, R/W, long,    "SUBARRAY HPOS"
    "subarray_hsize": 4202784,  # 0x00402120, R/W, long,   "SUBARRAY HSIZE"
    "subarray_vpos": 4202800,  # 0x00402130, R/W, long,    "SUBARRAY VPOS"
    "subarray_vsize": 4202816,  # 0x00402140, R/W, long,   "SUBARRAY VSIZE"
    "cyclic_trigger_period": 4206624,  # 0x00403020, R/O, sec,
    # "TIMING CYCLIC TRIGGER PERIOD"
    "minimum_trigger_blank": 4206640,  # 0x00403030, R/O, sec,
    # "TIMING MINIMUM TRIGGER BLANKING"
    "minimum_trigger_interval": 4206672,  # 0x00403050, R/O, sec,
    # "TIMING MINIMUM TRIGGER INTERVAL"
    "pixel_width": 4327440,  # 0x00420810, R/O, micro-meter,
    # "IMAGE DETECTOR PIXEL WIDTH"
    "pixel_height": 4327456,  # 0x00420820, R/O, micro-meter,
    # "IMAGE DETECTOR PIXEL HEIGHT"
    "cooling": 2097952,  # 0x00200320, R/W, mode,    "SENSOR COOLER"
    "cooling_temperature": 2097968,  # 0x00200330, R/W, Celsius, temperature target
    "temperature": 2097936,  # 0x00200310, R/O, celsius,"SENSOR TEMPERATURE"
}


class DCAMPROP_VALUETEXT(Structure):
    """DCAM value-text descriptor (SDK ABI uses eight-byte packing)."""

    _pack_ = 8
    _fields_ = [
        ("cbSize", c_int32),
        ("iProp", c_int32),
        ("value", c_double),
        ("text", c_char_p),
        ("textbytes", c_int32),
    ]

    def __init__(self):
        super().__init__()
        self.cbSize = sizeof(self)


# ==== api function references ====
dcamapi_init = __dll.dcamapi_init
dcamapi_uninit = __dll.dcamapi_uninit
dcamdev_open = __dll.dcamdev_open
dcamdev_close = __dll.dcamdev_close
dcamwait_open = __dll.dcamwait_open
dcamwait_close = __dll.dcamwait_close
dcamprop_getattr = __dll.dcamprop_getattr
dcamprop_getvalue = __dll.dcamprop_getvalue
dcamprop_setvalue = __dll.dcamprop_setvalue
dcamprop_setgetvalue = __dll.dcamprop_setgetvalue
dcamprop_queryvalue = __dll.dcamprop_queryvalue
dcamprop_getvaluetext = __dll.dcamprop_getvaluetext
dcambuf_attach = __dll.dcambuf_attach
dcambuf_release = __dll.dcambuf_release
dcamcap_start = __dll.dcamcap_start
dcamcap_stop = __dll.dcamcap_stop
dcamcap_transferinfo = __dll.dcamcap_transferinfo
dcamwait_start = __dll.dcamwait_start
dcamwait_abort = __dll.dcamwait_abort
dcamcap_firetrigger = __dll.dcamcap_firetrigger
# dcamdev_setdata = __dll.dcamdev_setdata
dcamdev_getstring = __dll.dcamdev_getstring
dcambuf_alloc = getattr(__dll, "dcambuf_alloc", None)
dcambuf_copyframe = getattr(__dll, "dcambuf_copyframe", None)

# DCAM uses signed 32-bit status codes and pointer-sized device/wait handles.
# Explicit prototypes also prevent structures being passed by value on Linux.
_function_signatures = [
    (dcamapi_init, [POINTER(DCAMAPI_INIT)]),
    (dcamapi_uninit, []),
    (dcamdev_open, [POINTER(DCAMDEV_OPEN)]),
    (dcamdev_close, [c_void_p]),
    (dcamwait_open, [POINTER(DCAMWAIT_OPEN)]),
    (dcamwait_close, [c_void_p]),
    (dcamprop_getattr, [c_void_p, POINTER(DCAMPROP_ATTR)]),
    (dcamprop_getvalue, [c_void_p, c_int32, POINTER(c_double)]),
    (dcamprop_setvalue, [c_void_p, c_int32, c_double]),
    (dcamprop_setgetvalue, [c_void_p, c_int32, POINTER(c_double), c_int32]),
    (dcamprop_queryvalue, [c_void_p, c_int32, POINTER(c_double), c_int32]),
    (dcamprop_getvaluetext, [c_void_p, POINTER(DCAMPROP_VALUETEXT)]),
    (dcambuf_attach, [c_void_p, POINTER(DCAMBUF_ATTACH)]),
    (dcambuf_release, [c_void_p, c_int32]),
    (dcamcap_start, [c_void_p, c_int32]),
    (dcamcap_stop, [c_void_p]),
    (dcamcap_transferinfo, [c_void_p, POINTER(DCAMCAP_TRANSFERINFO)]),
    (dcamwait_start, [c_void_p, POINTER(DCAMWAIT_START)]),
    (dcamwait_abort, [c_void_p]),
    (dcamcap_firetrigger, [c_void_p, c_int32]),
    (dcamdev_getstring, [c_void_p, POINTER(DCAMDEV_STRING)]),
]
for _function, _argtypes in _function_signatures:
    _function.argtypes = _argtypes
    _function.restype = c_int32
for _function, _argtypes in (
    (dcambuf_alloc, [c_void_p, c_int32]),
    (dcambuf_copyframe, [c_void_p, POINTER(DCAMBUF_FRAME)]),
):
    if _function is not None:
        _function.argtypes = _argtypes
        _function.restype = c_int32


class camReg(object):
    """
    Keep track of the number of cameras initialised so we can initialise and
    finalise the library.

    Cribbed from https://github.com/python-microscopy/python-microscopy/
                 blob/master/PYME/Acquire/Hardware/HamamatsuDCAM/HamamatsuDCAM.py
    """

    numCameras = 0
    maxCameras = 0

    @classmethod
    def regCamera(cls):
        if cls.numCameras <= 0:
            # Initialize the API
            paraminit = DCAMAPI_INIT()
            if int(dcamapi_init(byref(paraminit))) < 0:
                # NOTE: This is an AttributeError to match the other error thrown by
                # this class in startup functions. This really makes no sense as an
                # attribute error.
                dcamapi_uninit()
                logger.error("DCAM initialization failed.")
                raise Exception("DCAM initialization failed.")
            cls.maxCameras = paraminit.iDeviceCount
            cls.numCameras = 0

        cls.numCameras += 1
        # print(f"Number of cameras is {cls.numCameras}")

    @classmethod
    def unregCamera(cls):
        cls.numCameras -= 1
        if cls.numCameras == 0:
            dcamapi_uninit()


class DCAM:
    def __init__(self, index: int = 0, *, preserve_subarray: bool = False) -> None:
        self.__hdcam = 0
        self.__hdcamwait = 0
        self._frame_receipts = CameraReceiptState()
        self._receipt_final_observation: tuple[int, int] = (0, -1)
        self.number_of_frames: int = 0
        self._slab_copy_enabled: bool = False
        self._slab_allocated: bool = False
        self._slab_shape: tuple[int, int] = (0, 0)
        self._slab_stamp_base: int | None = None
        self._slab_next_copy: int = 0
        self._slab_last_transfer: int = 0

        # open camera
        self.dev_open(index)
        self.__open_hdcamwait()

        # TODO: Is turning binning off necessary?
        if not preserve_subarray:
            self.prop_setvalue(property_dict["subarray_mode"], DCAMPROP_MODE__OFF)
        _, self.max_image_width, _ = self.get_property_range("image_width")
        _, self.max_image_height, _ = self.get_property_range("image_height")
        self.min_image_width, _, self.step_image_width = self.get_property_range(
            "subarray_hsize"
        )
        self.min_image_height, _, self.step_image_height = self.get_property_range(
            "subarray_vsize"
        )

        # print(f"steps {self.step_image_height} {self.step_image_width}")

        self._serial_number = self.get_string_value(
            c_int32(int("0x04000102", 0))
        ).strip("S/N: ")

    def __del__(self):
        self.dev_close()

    def __result(self, errvalue):
        """
        Internal use. Keep last error code
        """
        if errvalue < 0:
            try:
                logger.debug(f"error message: {DCAMERR(errvalue)}")
            except Exception:
                logger.debug(f"error message: {errvalue}")
            return False

        return True

    # dcamwait functions

    def __open_hdcamwait(self):
        """
        Get HDCAMWAIT handle
        """
        if not self.__hdcamwait == 0:
            return True

        paramwaitopen = DCAMWAIT_OPEN()
        paramwaitopen.hdcam = self.__hdcam
        ret = self.__result(dcamwait_open(byref(paramwaitopen)))
        if ret is False:
            return False

        if paramwaitopen.hwait == 0:
            return self.__result(DCAMERR.INVALIDWAITHANDLE)

        self.__hdcamwait = c_void_p(paramwaitopen.hwait)
        return True

    def __close_hdcamwait(self):
        """
        Close HDCAMWAIT handle
        """

        if self.__hdcamwait == 0:
            return True

        ret = self.__result(dcamwait_close(self.__hdcamwait))
        if ret is False:
            return False

        self.__hdcamwait = 0
        return True

    @property
    def device_index(self) -> int:
        """Return the index of this open handle within the current DCAM runtime."""
        return self.__iDevice

    def dev_open(self, index=-1):
        """
        Get HDCAM handle for controling camera.
        After calling close(), call this again if you need to resume measurement.

        Args:
            arg1(int): device index

        Returns:
            True:   if dcamdev_open() succeeded.
            False:  if dcamdev_open() returned DCAMERR except SUCCESS.  lasterr()
                    returns the DCAMERR value.
        """
        # print("Opening Camera")
        if self.__hdcam:
            # print("Camera already open")
            return self.__result(
                DCAMERR.ALREADYOPENED
            )  # instance is already opened. New Error.

        camReg.regCamera()  # Make sure DCAMAPI is initialized

        paramopen = DCAMDEV_OPEN()
        if index >= 0:
            paramopen.index = index
        else:
            paramopen.index = self.__iDevice

        ret = self.__result(dcamdev_open(byref(paramopen)))
        if ret is False:
            camReg.unregCamera()
            print("Camera dev_open failed")
            return False

        self.__hdcam = c_void_p(paramopen.hdcam)
        self.__iDevice = paramopen.index

        return True

    def dev_close(self):
        """
        Close dcam handle.
        Call this if you need to close the current device.

        Returns:
            True:
        """
        if self.__hdcam:
            if getattr(self, "_slab_allocated", False):
                with self._receipt_state().lock:
                    self._stop_slab_capture()
                    self._release_slab_buffers()
            self.__close_hdcamwait()
            dcamdev_close(self.__hdcam)
            self.__hdcam = 0

            camReg.unregCamera()

        return True

    def reinitialize(self) -> bool:
        """Reset a sole camera's DCAM session, preserving supported settings.

        This opt-in workaround clears stale USB capture state observed with
        ORCA-Quest 2 on Linux DCAM 4.0.7087. The caller must stop capture first.
        Refuse a reset while other cameras use the shared DCAM runtime.
        """
        if camReg.numCameras != 1:
            raise DCAMRestartRefused(
                "DCAM reinitialization requires the only open camera."
            )
        names = [
            "sensor_mode",
            "readout_speed",
            "binning",
            "readout_direction",
            "trigger_source",
            "trigger_active",
            "trigger_mode",
            "trigger_polarity",
            "trigger_delay",
            "defect_correct_mode",
            "subarray_hsize",
            "subarray_vsize",
            "subarray_hpos",
            "subarray_vpos",
            "subarray_mode",
            "internal_line_interval",
            "exposure_time",
        ]
        settings = {name: self.get_property_value(name) for name in names}
        if any(value is False for value in settings.values()):
            raise RuntimeError("Cannot snapshot DCAM settings for restart.")
        format_settings = {
            name: self.get_property_value(name)
            for name in (
                "image_pixel_type",
                "bits_per_channel",
                "hot_pixel_correct_level",
            )
        }
        format_settings = {
            name: value for name, value in format_settings.items() if value is not False
        }
        writable_format = {
            name for name in format_settings if self.is_property_writable(name)
        }
        # Sensor/readout mode precede depth; ROI and timing follow it.
        settings = dict(
            list(settings.items())[:2]
            + list(format_settings.items())
            + list(settings.items())[2:]
        )
        from navigate.model.devices.camera.hamamatsu_outputs import (
            HamamatsuOutputTriggers,
        )

        outputs = HamamatsuOutputTriggers(self)
        output_snapshot = outputs.snapshot()
        index = self.__iDevice
        self.dev_close()
        if not self.dev_open(index) or not self.__open_hdcamwait():
            raise RuntimeError("Cannot reopen DCAM camera after restart.")
        # Make ROI restoration independent of the driver's initial ROI state.
        for name, value in [
            ("subarray_mode", 1),
            ("subarray_hpos", 0),
            ("subarray_vpos", 0),
            *settings.items(),
        ]:
            if name in format_settings and name not in writable_format:
                continue
            if not self.prop_setvalue(property_dict.get(name, name), value):
                raise RuntimeError(f"Cannot restore DCAM property {name}.")
        for name, value in settings.items():
            actual = self.get_property_value(name)
            if actual is False or abs(actual - value) > max(1e-12, abs(value) * 1e-6):
                raise RuntimeError(f"DCAM restart changed {name}: {value} -> {actual}.")
        outputs.restore(output_snapshot)
        return True

    # dcamprop functions

    def prop_getattr(self, idprop):
        """
        Get property attribute

        args:
            arg1(DCAM_IDPROP): property id

        Returns:
            DCAMPROP_ATTR
            if False, error happened.  lasterr() returns the DCAMERR value
        """
        if not self.__hdcam:
            self.__result(DCAMERR.INVALIDHANDLE)  # instance is not opened yet.
            return None

        propattr = DCAMPROP_ATTR()
        propattr.iProp = idprop
        ret = self.__result(dcamprop_getattr(self.__hdcam, byref(propattr)))
        if ret is False:
            return None

        return propattr

    def prop_getvalue(self, idprop):
        """
        Get property value

        args:
            arg1(DCAM_IDPROP): property id

        Returns:
            double
            if False, error happened.  lasterr() returns the DCAMERR value
        """
        if not self.__hdcam:
            return self.__result(DCAMERR.INVALIDHANDLE)  # instance is not opened yet.

        cDouble = c_double()
        ret = self.__result(dcamprop_getvalue(self.__hdcam, idprop, byref(cDouble)))
        # print("prop_getvalue response:", cDouble.value)
        # print("property id:", idprop)
        if ret is False:
            return False

        return cDouble.value

    def prop_setvalue(self, idprop, fValue):
        """
        Set property value

        args:
            arg1(DCAM_IDPROP): property id
            arg2(double): setting value

        Returns:
            True   success
            False  error happened.  lasterr() returns the DCAMERR value
        """
        if not self.__hdcam:
            return self.__result(DCAMERR.INVALIDHANDLE)  # instance is not opened yet.

        fValue = c_double(fValue)
        ret = self.__result(dcamprop_setvalue(self.__hdcam, idprop, fValue))
        if ret is False:
            return False

        return True

    def prop_setgetvalue(self, idprop, fValue, option=0):
        """
        Set and get property value

        args:
            arg1(DCAM_IDPROP): property id
            arg2(double): input value for setting and receive actual set value by ref

        Returns:
            double
            if False, error happened.  lasterr() returns the DCAMERR value
        """
        if not self.__hdcam:
            return self.__result(DCAMERR.INVALIDHANDLE)  # instance is not opened yet.

        cDouble = c_double(fValue)
        cOption = c_int32(option)
        cIDProp = c_int32(idprop)
        ret = self.__result(
            dcamprop_setgetvalue(self.__hdcam, cIDProp, byref(cDouble), cOption)
        )
        if ret is False:
            return False

        return cDouble.value

    def is_property_writable(self, name: Union[str, int]) -> bool:
        """Query whether the SDK marks a named property as writable.

        Parameters
        ----------
        name : str
            Name in property_dict.

        Returns
        -------
        bool
            False for unknown properties or failed attribute queries. Actual
            writes still require idle-state checks and readback in the adapter.
        """
        if name not in property_dict and not (type(name) is int and name > 0):
            return False
        attributes = self.prop_getattr(property_dict.get(name, name))
        return attributes is not None and bool(
            attributes.attribute & DCAMPROP_ATTR_WRITABLE
        )

    def get_property_value_text(
        self, name: Union[str, int], value: float
    ) -> Optional[str]:
        """Read the camera's label for a value; unavailable text stays unknown.

        Parameters
        ----------
        name : str or int
            Property name in ``property_dict`` or a positive DCAM property ID.
        value : float
            A value discovered by ``get_property_values``.

        Returns
        -------
        str or None
            Device-provided text, never a label inferred from global enums.
        """
        if (
            name not in property_dict and not (type(name) is int and name > 0)
        ) or not self.__hdcam:
            return None
        buffer = create_string_buffer(256)
        descriptor = DCAMPROP_VALUETEXT()
        descriptor.iProp = property_dict.get(name, name)
        descriptor.value = value
        descriptor.text = ctypes.cast(buffer, c_char_p)
        descriptor.textbytes = len(buffer)
        if dcamprop_getvaluetext(self.__hdcam, byref(descriptor)) <= 0:
            return None
        return buffer.value.decode("utf-8", errors="replace").strip() or None

    def get_property_values(self, name: Union[str, int]) -> Optional[tuple[float, ...]]:
        """Enumerate a small discrete property using read-only DCAM queries.

        Parameters
        ----------
        name : str
            Name in property_dict. Intended for discrete settings such as depth,
            not continuous exposure ranges.

        Returns
        -------
        tuple of float or None
            Supported values, or None if discovery fails or is inconsistent.
            Partial results are never advertised. Enumeration is bounded to
            256 values to protect against malformed or non-discrete properties.
        """
        if (
            name not in property_dict and not (type(name) is int and name > 0)
        ) or not self.__hdcam:
            return None
        prop = property_dict.get(name, name)
        attributes = self.prop_getattr(prop)
        if attributes is None:
            return None
        low, high = attributes.valuemin, attributes.valuemax
        if not (math.isfinite(low) and math.isfinite(high) and low <= high):
            return None
        values = []
        value = c_double(low)
        option = DCAMPROP_OPTION_SUPPORT
        for _ in range(256):
            result = dcamprop_queryvalue(self.__hdcam, prop, byref(value), option)
            if result <= 0:
                return None
            current = value.value
            if not math.isfinite(current) or not low <= current <= high:
                return None
            if values and current <= values[-1]:
                return None
            values.append(current)
            if current == high:
                return tuple(values)
            option = DCAMPROP_OPTION_NEXT
        return None

    def get_property_range(self, name: Union[str, int]) -> list[Optional[float]]:
        """
        # Returns the range of appropriate values start, stop, step
        """
        if name not in property_dict and not (type(name) is int and name > 0):
            print(
                "could not set value for",
                name,
                "please make sure the property name",
                "is correct and is added to property_dict!",
            )
            return [None, None, None]

        # get property code setPropertyValue
        idprop = property_dict.get(name, name)

        property_attribute = self.prop_getattr(idprop)
        if property_attribute is not None:
            return [
                float(property_attribute.valuemin),
                float(property_attribute.valuemax),
                float(property_attribute.valuestep),
            ]
        return [None, None, None]

    def set_property_value(
        self,
        name: Union[str, int],
        value: float,
        *,
        absolute_tolerance: Optional[float] = None,
    ) -> bool:
        """Set a named property and validate the SDK-confirmed value.

        Parameters
        ----------
        name : str or int
            Property name in ``property_dict`` or a positive DCAM property ID.
        value : float
            Requested value, clamped to the SDK's reported range.
        absolute_tolerance : float, optional
            Explicit device quantization allowance, in the property's units.
            Replaces the legacy relative tolerance when supplied.
        """
        if absolute_tolerance is not None and (
            isinstance(absolute_tolerance, bool)
            or not isinstance(absolute_tolerance, (int, float))
            or not math.isfinite(absolute_tolerance)
            or absolute_tolerance < 0
        ):
            raise ValueError("Property tolerance must be finite and nonnegative.")
        if name not in property_dict and not (type(name) is int and name > 0):
            print(
                "could not set value for",
                name,
                "please make sure the property name",
                "is correct and is added to property_dict!",
            )
            return False
        # get property code setPropertyValue
        idprop = property_dict.get(name, name)

        # Find property limits and correct value if necessary
        (
            property_value_min,
            property_value_max,
            property_value_step,
        ) = self.get_property_range(name)

        if property_value_min is None:
            print("Could not set attribute", name)
            print("property range:", name, property_value_min, property_value_max)
            return False

        # Cast value to a multiple of step size
        # The cast will cause accuracy problems when setting exposure time
        # if property_value_step > 0:
        #     value = int(value // property_value_step) * property_value_step

        if value < property_value_min:
            print(
                " The property value of ",
                value,
                "is less than minimum of",
                property_value_min,
                name,
                "setting to minimum",
            )
            value = property_value_min
        if value > property_value_max:
            print(
                " The property value of",
                value,
                "is greater than maximum of",
                property_value_max,
                name,
                "setting to maximum",
            )
            value = property_value_max

        # Set value and get what is set
        final_configuration = self.prop_setgetvalue(idprop, value)

        # False is the native-call failure sentinel, not a numeric zero.
        # A nonzero absolute tolerance permits legitimate zero-valued offsets;
        # transactional restoration still verifies exact property readback.
        if final_configuration is not False and math.isclose(
            final_configuration,
            value,
            rel_tol=0.01 if absolute_tolerance is None else 0,
            abs_tol=1e-12 if absolute_tolerance is None else absolute_tolerance + 1e-12,
        ):
            return True
        else:
            print(name, "Configuration Failed", value, final_configuration)
            return False

    def get_property_value(self, name: Union[str, int]) -> Union[float, bool]:
        """
        Provides the idprop value after looking it up in the property_dict
        """
        return self.prop_getvalue(property_dict.get(name, name))

    def get_string_value(self, id_str):
        """
        Get attribute value from the camera by IDSTR (or ERR) as a string.

        Parameters
        ----------
        id_str : c_int32

        Returns
        -------
        Value of IDSTR or ERR as a string.
        """

        c_buf_len = 256
        c_buf = create_string_buffer(c_buf_len)
        param = DCAMDEV_STRING()
        param.size = sizeof(param)
        param.text = addressof(c_buf)
        param.textbytes = c_int32(c_buf_len)
        param.iString = id_str
        dcamdev_getstring(self.__hdcam, byref(param))

        return c_buf.value.decode()

    def set_ROI(self, left, top, right, bottom):
        """
        # this function set 'subarray' properties.
        # Width - Can be an even or odd number.
        # Height - Can be an even number.
        # Horizontal Position - Can be even or odd number.
        # Vertical Position - Can be even number.
        # Bottom must be even number.
        """
        # Set subarray mode off. This setting is not mandatory, but you have to control
        # the setting order of offset and size when mode is on
        self.prop_setgetvalue(property_dict["subarray_mode"], DCAMPROP_MODE__OFF)

        left = int(left // self.step_image_width) * self.step_image_width
        top = int(top // self.step_image_height) * self.step_image_height
        hsize = int((right - left) // self.step_image_width) * self.step_image_width
        vsize = int((bottom - top) // self.step_image_height) * self.step_image_height

        self.prop_setvalue(property_dict["subarray_hpos"], left)
        self.prop_setvalue(property_dict["subarray_vpos"], top)
        self.prop_setvalue(property_dict["subarray_hsize"], hsize)
        self.prop_setvalue(property_dict["subarray_vsize"], vsize)

        # set subarray on
        self.prop_setgetvalue(property_dict["subarray_mode"], DCAMPROP_MODE__ON)

        # Update minimum image sizes based on subarray mode
        self.min_image_width, _, self.step_image_width = self.get_property_range(
            "subarray_hsize"
        )
        self.min_image_height, _, self.step_image_height = self.get_property_range(
            "subarray_vsize"
        )

        return (
            self.prop_getvalue(property_dict["image_width"]),
            self.prop_getvalue(property_dict["image_height"]),
        )

    def get_frame_layout(self) -> DCAMFrameLayout:
        """Read and validate the layout required by ``dcambuf_attach``."""
        return DCAMFrameLayout(
            self.get_property_value("image_width"),
            self.get_property_value("image_height"),
            self.get_property_value("buffer_pixel_type"),
            self.get_property_value("buffer_row_bytes"),
            self.get_property_value("buffer_frame_bytes"),
            self.get_property_value("buffer_top_offset"),
        )

    def configure_frame_format(self, image_format: CameraImageFormat) -> None:
        """Set the adapter's normalized output contract before attaching frames.

        Parameters
        ----------
        image_format : CameraImageFormat
            Confirmed meaningful depth and NumPy storage type.
        """
        layout = self.get_frame_layout()
        if (
            image_format.bit_depth is not None
            and image_format.bit_depth > np.dtype(layout.dtype).itemsize * 8
        ):
            raise ValueError(
                "Native DCAM container cannot hold the reported precision."
            )
        self._output_format = image_format

    def _prepare_frame_buffers(self, data_buffer: list, number_of_frames: int) -> list:
        """Validate destinations and allocate native storage only when required."""
        layout = self.get_frame_layout()
        dtype = np.dtype(self._output_format.dtype)
        if number_of_frames < 1 or len(data_buffer) < number_of_frames:
            raise ValueError("DCAM requires a nonempty destination buffer ring.")
        for frame in data_buffer[:number_of_frames]:
            if (
                frame.shape != (layout.height, layout.width)
                or frame.dtype != dtype
                or not frame.flags.c_contiguous
                or not frame.flags.writeable
            ):
                raise ValueError(
                    "DCAM destination buffer does not match the output format."
                )
        direct = (
            layout.dtype == dtype.name
            and layout.top_offset == 0
            and layout.row_bytes == layout.width * dtype.itemsize
            and layout.frame_bytes == layout.height * layout.row_bytes
        )
        self._native_buffers = (
            data_buffer
            if direct
            else [
                np.empty(layout.frame_bytes, dtype=np.uint8)
                for _ in range(number_of_frames)
            ]
        )
        self._native_frame_views = [
            layout.view(frame) for frame in self._native_buffers[:number_of_frames]
        ]
        self._copy_native_frames = not direct
        return self._native_buffers

    def _normalize_frames(self, frame_ids: list[int]) -> None:
        """Copy padded/native frames without changing counts or truncating values."""
        if getattr(self, "_output_format", None) is None:
            return
        limit = np.iinfo(self._output_format.dtype).max
        if self._output_format.bit_depth is not None:
            limit = (1 << self._output_format.bit_depth) - 1
        for index in frame_ids:
            source = self._native_frame_views[index]
            if limit < np.iinfo(source.dtype).max and np.max(source) > limit:
                self.stop_acquisition()
                raise RuntimeError(
                    "DCAM pixel range does not match the reported precision/alignment."
                )
            if self._copy_native_frames:
                np.copyto(self.data_buffer[index], source, casting="unsafe")

    def _receipt_state(self) -> CameraReceiptState:
        """Return state shared by all wrappers of this physical DCAM connection."""
        if "_frame_receipts" not in self.__dict__:
            self._frame_receipts = CameraReceiptState()
        return self._frame_receipts

    def get_frame_receipt_capabilities(self) -> FrameReceiptCapabilities:
        """Report metadata support without claiming DMA-safe ownership."""
        stable = bool(getattr(self, "_slab_copy_enabled", False))
        return FrameReceiptCapabilities(
            True,
            stable,
            "dcam_transfer_count",
            "receipt_poll",
            (
                "SDK-owned checked copy is enabled; physical acceptance is pending."
                if stable
                else "Enable SDK-owned copy while idle; legacy attached buffers "
                "have no stable-copy guarantee."
            ),
        )

    def arm_frame_receipts(self, stream: FrameStream) -> None:
        """Bind the next capture while the shared camera controller is idle."""
        state = self._receipt_state()
        with state.lock:
            if getattr(self, "_slab_allocated", False):
                raise RuntimeError(
                    "Release the previous SDK receipt buffers before arming."
                )
            state.arm(stream)

    def disarm_frame_receipts(self) -> None:
        """Explicitly restore legacy slot polling after receipt capture stops."""
        state = self._receipt_state()
        with state.lock:
            self._release_slab_buffers()
            state.disarm()
            self._slab_copy_enabled = False

    def read_slab_readbacks(self) -> QuestReadbacks:
        """Read installed identity/settings without opening or configuring hardware."""
        state = self._receipt_state()
        errors = []
        identity = {}
        with state.lock:
            for name, identifier in (
                ("transport", 0x04000101),
                ("camera_id", 0x04000102),
                ("camera_model", 0x04000104),
                ("camera_version", 0x04000105),
                ("driver_version", 0x04000106),
                ("api_version", 0x04000108),
            ):
                try:
                    buffer = create_string_buffer(256)
                    descriptor = DCAMDEV_STRING()
                    descriptor.iString = identifier
                    descriptor.text = ctypes.cast(buffer, c_char_p)
                    descriptor.textbytes = len(buffer)
                    result = dcamdev_getstring(self.__hdcam, byref(descriptor))
                    if result <= 0:
                        raise RuntimeError(f"DCAM status {result}")
                    value = buffer.value.decode("utf-8").strip()
                    if not value:
                        raise ValueError("empty device string")
                    identity[name] = value
                except Exception as error:  # noqa: BLE001
                    identity[name] = None
                    errors.append(f"{name}: {type(error).__name__}: {error}")
            properties = []
            for name in QUEST_PROPERTIES:
                try:
                    value = self._slab_property(name)
                    properties.append((name, value))
                except Exception as error:  # noqa: BLE001
                    properties.append((name, None))
                    errors.append(f"{name}: {type(error).__name__}: {error}")
            # The connection lock serializes receipt operations. Other legacy
            # owners may write properties; detect changes during this snapshot.
            for name, value in properties:
                if value is None:
                    continue
                try:
                    if self._slab_property(name) != value:
                        errors.append(f"{name} changed during the readback snapshot.")
                except Exception as error:  # noqa: BLE001
                    errors.append(
                        f"{name} verification: {type(error).__name__}: {error}"
                    )
            if state.running or state.blocked_reason:
                errors.append("Camera is active or previous cleanup is unconfirmed.")
            if getattr(self, "_slab_allocated", False):
                errors.append(
                    "SDK capture buffers remain owned; "
                    "drain and disarm before rearming."
                )
            stable = self.get_frame_receipt_capabilities().stable_copy
        return QuestReadbacks(
            **identity,
            properties=tuple(properties),
            errors=tuple(errors),
            stable_copy=stable,
            copy_method="dcambuf_copyframe" if stable else None,
        )

    def _slab_property(self, name: str) -> float:
        value = c_double()
        result = dcamprop_getvalue(self.__hdcam, property_dict[name], byref(value))
        if result <= 0 or not math.isfinite(value.value):
            raise RuntimeError(f"Invalid DCAM property readback (status {result}).")
        return value.value

    def enable_slab_frame_copy(self) -> None:
        """Select SDK-owned receipt buffers while idle; perform no device writes.

        This software capability is not a physical performance certificate.
        ``disarm_frame_receipts`` releases stopped buffers and restores legacy
        attached-buffer behavior. A new opt-in is required for another capture.
        """
        state = self._receipt_state()
        with state.lock:
            if (
                state.running
                or state.blocked_reason
                or getattr(self, "_slab_allocated", False)
            ):
                raise RuntimeError(
                    "Stop and release camera buffers before selecting slab copy."
                )
            if not callable(dcambuf_alloc) or not callable(dcambuf_copyframe):
                raise NotImplementedError(
                    "Installed DCAM lacks alloc/copyframe support."
                )
            self._slab_copy_enabled = True

    def _start_slab_capture(self, number_of_frames: int) -> bool:
        state = self._receipt_state()
        if not state.enabled:
            raise RuntimeError(
                "SDK-owned capture requires an explicitly armed receipt stream."
            )
        if getattr(self, "_slab_allocated", False):
            raise RuntimeError(
                "Release the previous SDK capture buffers before starting."
            )
        if number_of_frames < 2:
            raise ValueError("SDK receipt capture needs at least two ring buffers.")
        allocate = dcambuf_alloc
        if not callable(allocate):
            raise NotImplementedError("Installed DCAM lacks buffer allocation support.")
        width, height, pixel = (
            self._slab_property(name)
            for name in ("image_width", "image_height", "buffer_pixel_type")
        )
        if (
            width < 1
            or height < 1
            or width != int(width)
            or height != int(height)
            or pixel != 2
        ):
            raise ValueError(
                "SDK receipt copying requires positive MONO16 image dimensions."
            )
        self._slab_shape = (int(height), int(width))
        self._slab_stamp_base = None
        self._slab_next_copy = 0
        self._slab_last_transfer = 0
        self._receipt_final_observation = (0, -1)
        self.number_of_frames = number_of_frames
        # Retain uncertain ownership if an SDK call raises after side effects.
        self._slab_allocated = True
        try:
            if cast(int, allocate(self.__hdcam, number_of_frames)) <= 0:
                raise RuntimeError("DCAM SDK buffer allocation failed.")
            state.running = True
            if dcamcap_start(self.__hdcam, DCAMCAP_START_SEQUENCE) <= 0:
                raise RuntimeError("DCAM SDK capture start failed.")
        except BaseException:
            state.blocked_reason = (
                "SDK capture preparation failed; stop and release required."
            )
            raise
        return True

    def _slab_transfer(self) -> tuple[int, int]:
        info = DCAMCAP_TRANSFERINFO()
        result = dcamcap_transferinfo(self.__hdcam, byref(info))
        if result <= 0:
            raise RuntimeError(f"DCAM transfer query failed with status {result}.")
        total, newest = info.nFrameCount, info.nNewestFrameIndex
        if (
            total < max(self._slab_last_transfer, self._receipt_state().latest_total)
            or total < 0
        ):
            raise RuntimeError("DCAM transfer counter reset or rolled over.")
        self._slab_last_transfer = total
        return total, newest

    def _stop_slab_capture(self) -> bool:
        """Stop capture but retain SDK buffers for a bounded final receipt drain."""
        state = self._receipt_state()
        if not getattr(self, "_slab_allocated", False):
            return True
        if state.running:
            try:
                result = dcamcap_stop(self.__hdcam)
                if result <= 0:
                    raise RuntimeError(f"DCAM stop failed with status {result}.")
            except BaseException:
                state.blocked_reason = "DCAM SDK capture stop failed."
                state.fail("sdk_stop_error", state.blocked_reason)
                raise
            state.running = False
        try:
            self._receipt_final_observation = self._slab_transfer()
        except Exception as error:  # noqa: BLE001
            state.fail("sdk_transfer_error", f"Final DCAM transfer query: {error}")
        state.blocked_reason = None
        return True

    def _release_slab_buffers(self) -> None:
        state = self._receipt_state()
        if state.running:
            raise RuntimeError("Stop SDK capture before releasing buffers.")
        if getattr(self, "_slab_allocated", False):
            try:
                if dcambuf_release(self.__hdcam, DCAMBUF_ATTACHKIND_FRAME) <= 0:
                    raise RuntimeError("DCAM SDK buffer release failed.")
            except BaseException:
                state.blocked_reason = "DCAM SDK buffer release failed."
                raise
            self._slab_allocated = False
            state.blocked_reason = None

    def copy_frame(self, receipt: FrameReceipt, target: np.ndarray) -> None:
        """Copy one SDK image into owned storage, rejecting reuse around the copy.

        Live transfers leave one additional ring slot unused to cover an inflight
        DMA frame. Frame stamps are anchored to the observed first copied image,
        not guessed from the DCAM transfer counter or assumed to start at zero.
        Copies must be ordered from sequence zero. Returned SDK timestamps are
        deliberately not promoted to exposure timestamps.
        """
        state = self._receipt_state()
        with state.lock:
            if not getattr(self, "_slab_copy_enabled", False):
                raise NotImplementedError(
                    "DCAM legacy buffers lack DMA-safe ownership; "
                    "enable the SDK-owned path."
                )
            try:
                if not getattr(self, "_slab_allocated", False) or state.issue:
                    raise RuntimeError(
                        "SDK receipt buffers are unavailable or capture failed."
                    )
                if (
                    not isinstance(receipt, FrameReceipt)
                    or receipt.stream != state.require_stream()
                ):
                    raise ValueError(
                        "Frame receipt belongs to a different camera capture."
                    )
                sequence = receipt.camera_sequence
                if sequence != self._slab_next_copy:
                    raise ValueError(
                        "SDK copies must preserve consecutive capture sequence order."
                    )
                if (
                    not isinstance(target, np.ndarray)
                    or target.shape != self._slab_shape
                    or target.dtype != np.dtype("uint16")
                    or not target.flags.c_contiguous
                    or not target.flags.writeable
                ):
                    raise ValueError(
                        "SDK copy target must be a writable contiguous MONO16 image."
                    )
                self._validate_slab_copy(receipt, self._slab_transfer())
                descriptor = DCAMBUF_FRAME()
                descriptor.iFrame = receipt.buffer_slot
                descriptor.buf = target.ctypes.data
                descriptor.rowbytes = target.strides[0]
                descriptor.width = target.shape[1]
                descriptor.height = target.shape[0]
                copy = dcambuf_copyframe
                if not callable(copy):
                    raise NotImplementedError("Installed DCAM lacks copyframe support.")
                result = cast(int, copy(self.__hdcam, byref(descriptor)))
                if result <= 0:
                    raise RuntimeError(f"DCAM copyframe failed with status {result}.")
                self._validate_slab_copy(receipt, self._slab_transfer())
                stamp = cast(int, descriptor.framestamp)
                if stamp < 0:
                    raise RuntimeError(
                        "DCAM frame stamp is unavailable or rolled over."
                    )
                if self._slab_stamp_base is None:
                    self._slab_stamp_base = stamp
                if stamp != self._slab_stamp_base + sequence:
                    raise RuntimeError(
                        "DCAM frame stamp disagrees with capture sequence."
                    )
                self._slab_next_copy += 1
            except Exception as error:
                state.fail("sdk_copy_error", f"{type(error).__name__}: {error}")
                raise

    def _validate_slab_copy(
        self, receipt: FrameReceipt, observation: tuple[int, int]
    ) -> None:
        state = self._receipt_state()
        total, newest = observation
        sequence = receipt.camera_sequence
        if total <= sequence or total > sequence + state.capacity - int(state.running):
            raise RuntimeError(
                "Frame is unavailable or within the inflight overwrite guard."
            )
        if not 0 <= newest < state.capacity:
            raise RuntimeError("DCAM newest slot is invalid.")
        origin = (newest - total + 1) % state.capacity
        if (
            state.origin is None
            or origin != state.origin
            or receipt.buffer_slot != (origin + sequence) % state.capacity
            or receipt.buffer_generation != sequence // state.capacity
        ):
            raise RuntimeError("Frame receipt and current DCAM ring identity disagree.")

    def get_frame_receipts(
        self, timeout_ms: int = 0, *, max_frames: int | None = None
    ) -> FrameBatch:
        """Poll checked transfer counts; timestamps describe host observation only."""
        if (
            isinstance(timeout_ms, bool)
            or not isinstance(timeout_ms, int)
            or not 0 <= timeout_ms <= 5000
        ):
            raise ValueError("Receipt timeout must be an integer from 0 to 5000 ms.")
        if max_frames is not None and (
            isinstance(max_frames, bool)
            or not isinstance(max_frames, int)
            or max_frames < 1
        ):
            raise ValueError("Receipt batch limit must be a positive integer.")
        state = self._receipt_state()
        with state.lock:
            state.require_stream()
            if state.issue is not None:
                return state.fail(state.issue.code, state.issue.detail)
            if not state.running:
                total, newest = self._receipt_final_observation
                return state.observe(
                    total,
                    newest,
                    source="dcam_transfer_count",
                    status="stopped",
                    max_frames=max_frames,
                )
            wait = DCAMWAIT_START()
            wait.eventmask = DCAMWAIT_CAPEVENT_FRAMEREADY | DCAMWAIT_CAPEVENT_STOPPED
            wait.timeout = timeout_ms
            try:
                result = dcamwait_start(self.__hdcamwait, byref(wait))
            except Exception as error:  # noqa: BLE001
                return state.fail("sdk_wait_error", f"{type(error).__name__}: {error}")
            if result <= 0 and result != DCAMERR.TIMEOUT:
                return state.fail(
                    "sdk_wait_error", f"DCAM frame wait failed with status {result}."
                )
            info = DCAMCAP_TRANSFERINFO()
            try:
                result_info = dcamcap_transferinfo(self.__hdcam, byref(info))
            except Exception as error:  # noqa: BLE001
                return state.fail(
                    "sdk_transfer_error", f"{type(error).__name__}: {error}"
                )
            if result_info <= 0:
                return state.fail(
                    "sdk_transfer_error",
                    f"DCAM transfer query failed with status {result_info}.",
                )
            status = "ready"
            if wait.eventhappened & DCAMWAIT_CAPEVENT_STOPPED:
                status = "stopped"
            elif info.nFrameCount == state.observed_count:
                status = "timeout"
            return state.observe(
                info.nFrameCount,
                info.nNewestFrameIndex,
                source="dcam_transfer_count",
                status=status,
                max_frames=max_frames,
            )

    def start_acquisition(self, data_buffer: list, number_of_frames: int = 100) -> bool:
        """Start legacy or explicitly armed receipt capture on the shared controller."""
        state = self._receipt_state()
        with state.lock:
            state.check_start(number_of_frames)
            started = (
                self._start_slab_capture(number_of_frames)
                if getattr(self, "_slab_copy_enabled", False)
                else self._start_acquisition(data_buffer, number_of_frames)
            )
            if started:
                state.started(number_of_frames)
                self._receipt_final_observation = (0, -1)
            return started

    def _start_acquisition(self, data_buffer, number_of_frames=100):
        """
        # this function will initialize parameters, attach buffer, start capture
        """
        # initialize buffer index
        self.pre_index = -1
        self.number_of_frames = number_of_frames

        # prepare buffer pointer array
        self.data_buffer = data_buffer
        native_buffers = (
            self._prepare_frame_buffers(data_buffer, number_of_frames)
            if getattr(self, "_output_format", None) is not None
            else data_buffer
        )
        ptr_array = c_void_p * number_of_frames
        self.data_ptr = ptr_array()
        for i in range(number_of_frames):
            np_array = native_buffers[i]
            self.data_ptr[i] = np_array.ctypes.data

        # attach buffer
        attach_param = DCAMBUF_ATTACH()
        attach_param.iKind = DCAMBUF_ATTACHKIND_FRAME
        attach_param.buffer = self.data_ptr
        attach_param.buffercount = self.number_of_frames
        attach_result = dcambuf_attach(self.__hdcam, byref(attach_param))
        receipt_mode = self._receipt_state().enabled
        attached = attach_result > 0 if receipt_mode else self.__result(attach_result)
        if attached:
            if receipt_mode:
                self._receipt_buffers_attached = True
            self.pre_frame_count = 0
            self.pre_index = 0
            start_result = dcamcap_start(self.__hdcam, DCAMCAP_START_SEQUENCE)
            started = start_result > 0 if receipt_mode else self.__result(start_result)
            if not started:
                # Callers may skip cleanup when capture never became active.
                self.stop_acquisition()
            return started
        return False

    def stop_acquisition(self) -> bool:
        """
        # this function will stop capture and detach buffer
        """
        state = self._receipt_state()
        with state.lock:
            if getattr(self, "_slab_copy_enabled", False):
                return self._stop_slab_capture()
            if (
                state.enabled
                and not state.running
                and not getattr(self, "_receipt_buffers_attached", False)
            ):
                return True
            if not state.enabled:
                # Legacy callers may retry capture, but cannot switch to strict
                # receipt ownership until both stop and release are confirmed.
                state.legacy_cleanup_unconfirmed = True
                state.blocked_reason = None
                stopped = False
                try:
                    stopped = dcamcap_stop(self.__hdcam) > 0
                    if stopped:
                        state.running = False
                finally:
                    released = (
                        dcambuf_release(self.__hdcam, DCAMBUF_ATTACHKIND_FRAME) > 0
                    )
                state.legacy_cleanup_unconfirmed = not (stopped and released)
                return stopped and released
            try:
                result = dcamcap_stop(self.__hdcam)
            except Exception:
                state.blocked_reason = "DCAM capture stop failed."
                state.fail("sdk_stop_error", state.blocked_reason)
                raise
            if state.running and result <= 0:
                # Legacy acquisition shares this controller with receipt owners.
                # A failed stop cannot establish idle or authorize a new stream.
                state.blocked_reason = "DCAM capture stop failed."
                state.fail(
                    "sdk_stop_error",
                    f"DCAM capture stop failed with status {result}.",
                )
                return False
            was_running = state.running
            state.running = False
            if state.enabled and was_running:
                info = DCAMCAP_TRANSFERINFO()
                try:
                    transfer_result = dcamcap_transferinfo(self.__hdcam, byref(info))
                except Exception as error:  # noqa: BLE001
                    # Capture is already stopped. A metadata failure must not
                    # prevent release or require another successful stop on retry.
                    state.fail(
                        "sdk_transfer_error",
                        "Final DCAM transfer query raised "
                        f"{type(error).__name__}: {error}",
                    )
                else:
                    if transfer_result <= 0:
                        state.fail(
                            "sdk_transfer_error",
                            "Final DCAM transfer query failed with status "
                            f"{transfer_result}.",
                        )
                    else:
                        self._receipt_final_observation = (
                            info.nFrameCount,
                            info.nNewestFrameIndex,
                        )
            try:
                release_result = dcambuf_release(self.__hdcam, DCAMBUF_ATTACHKIND_FRAME)
            except Exception:
                state.blocked_reason = "DCAM buffer release failed."
                state.fail("sdk_release_error", state.blocked_reason)
                raise
            released = release_result > 0
            if released:
                self._receipt_buffers_attached = False
            state.blocked_reason = None if released else "DCAM buffer release failed."
            if not released:
                state.fail("sdk_release_error", "DCAM buffer release failed.")
            return released

    def get_frames(self):
        """
        # this function will return a list of frame index
        # following lines are from documents: 'dcamapi4-en.html'
        # The host software can check the capturing status with the dcamcap_status()
        # function. It will return a DCAMCAP_STATUS.
        # The dcamcap_transferinfo() function returns the total number of images
        # captured and the frame index of the last captured image.
        # These functions do not wait for any events and will return with their
        # values immediately.
        # These functions are useful for polling however this is stressful to the CPU.
        # We recommend using dcamwait functions to wait for events such as the arrival
        # of new frames, then calling these functions to check status and/or
        # transferred information.
        """
        if self._receipt_state().enabled:
            raise RuntimeError("Legacy frame polling cannot consume a receipt capture.")
        # current solution: wait for a new frame, then call dcamcap_transferinfo()
        frame_idx_list = []
        wait_param = DCAMWAIT_START()
        wait_param.eventmask = DCAMWAIT_CAPEVENT_FRAMEREADY | DCAMWAIT_CAPEVENT_STOPPED
        wait_param.timeout = 500  # 500ms
        #  Timeout Duration - Will throw an error if the timeout is too small.
        #  Currently set to a value > maximum typical integration time.

        if self.__result(dcamwait_start(self.__hdcamwait, byref(wait_param))):
            cap_info = DCAMCAP_TRANSFERINFO()
            dcamcap_transferinfo(self.__hdcam, byref(cap_info))
            # after testing with the camera, we find out that:
            # nNewestFrameIndex starts from 0;
            # nFrameCount increments all the frames from beginning even we have already
            # pulled the info out
            frame_count = cap_info.nFrameCount - self.pre_frame_count

            # print("Frame Count - cap_info", cap_info.nFrameCount, frame_count)
            # print("Newest Frame Index - cap_info", cap_info.nNewestFrameIndex)

            if frame_count <= cap_info.nNewestFrameIndex + 1:
                frame_idx_list = list(
                    range(
                        cap_info.nNewestFrameIndex - frame_count + 1,
                        cap_info.nNewestFrameIndex + 1,
                    )
                )
            else:
                if frame_count > self.number_of_frames:
                    # We waited so long that we've missed at least a buffer's
                    # worth of frames
                    msg = (
                        "Hamamatsu API - Dropping frames! Number of frames "
                        f"since last poll {frame_count} exceeds buffer size  "
                        f"{self.number_of_frames}. This is likely due to slow "
                        "file saving."
                    )
                    logger.debug(msg)
                    print(msg)

                    # Update the frame count to grab the last N usable frames
                    frame_count = self.number_of_frames

                frame_idx_list = list(
                    range(
                        self.number_of_frames
                        - frame_count
                        + cap_info.nNewestFrameIndex
                        + 1,
                        self.number_of_frames,
                    )
                ) + list(range(0, cap_info.nNewestFrameIndex + 1))

            # check if backlog happens
            # if (self.pre_index+1) % self.number_of_frames != frame_idx_list[0]:
            #    print('backlog happens!')
            self.pre_index = cap_info.nNewestFrameIndex
            self.pre_frame_count = cap_info.nFrameCount

        self._normalize_frames(frame_idx_list)
        return frame_idx_list

    def get_camera_handler(self):
        return self.__hdcam

    def fire_software_trigger(self):
        trigger_source = self.get_property_value("trigger_source")
        if trigger_source == 3.0:
            # fire trigger to camera
            err = dcamcap_firetrigger(self.__hdcam, 0)
            if err < 0:
                print("an error happened when sending trigger to the camera", err)
        else:
            print(f"Camera is in mode {trigger_source}, not software mode (3).")


if __name__ == "__main__":
    print("start testing Hamamatsu API!")

    # create shared memory buffer
    import sys

    sys.path.append("../../../concurrency")
    import threading
    import time

    from concurrency_tools import SharedNDArray

    number_of_frames = 200
    # TODO: Get the shape of the image from the configuration file (at least for the
    # real software not testing)
    # CameraParameters:
    # # Hamamatsu Orca Flash 4.0
    # number_of_cameras: 1
    # x_pixels: 2048.0
    # y_pixels: 2048.0

    start_time = time.time()
    data_buffer = [
        SharedNDArray(shape=(2048, 2048), dtype="uint16")
        for i in range(number_of_frames)
    ]
    stop_time = time.time()
    print(
        "Duration of time to create a buffer for ",
        number_of_frames,
        stop_time - start_time,
    )
    # Grows linearly with the number of frames.

    # start camera
    camera = DCAM(0)

    # initialize camera
    configuration = {
        "image_width": 2048.0,
        "image_height": 2048.0,
        "sensor_mode": 12,  # 12 for progressive
        "defect_correct_mode": 2.0,
        "binning": 1.0,
        "readout_speed": 1.0,
        "trigger_active": 1.0,
        "trigger_mode": 1.0,  # external light-sheet mode
        "trigger_polarity": 2.0,  # positive pulse
        "trigger_source": 3.0,  # software
        "exposure_time": 0.02,
        "internal_line_interval": 0.000075,
    }
    # camera.prop_getvalue(property_dict['exposuretime_control'])

    # configure camera
    for key in configuration:
        # INVALIDVALUE = -2147481567  # 0x80000821, invalid property value
        # INVALIDPROPERTYID = -2147481563  # 0x80000825, the property id is invalid
        # print("property:", property_dict[key], " key:", key)
        camera.prop_setvalue(property_dict[key], configuration[key])

    # start data process
    def data_func():
        while True:
            frames = camera.get_frames()
            if not frames:
                break
            # print('get image frame:', frames)

    def test_acquisition():
        data_process = threading.Thread(target=data_func)
        data_process.name = "HamamatsuAPI Data Process"
        data_process.start()

        # start acquisition
        camera.start_acquisition(data_buffer, number_of_frames)

        # set camera that trigger from software
        TRIGGERSOURCE_SOFTWARE = 3
        if camera.prop_setgetvalue(
            property_dict["trigger_source"], TRIGGERSOURCE_SOFTWARE
        ):

            # fire trigger to camera
            for i in range(10):
                err = dcamcap_firetrigger(camera.get_camera_handler(), 0)
                if err < 0:
                    print("an error happened when sending trigger to the camera", err)
                    break
                time.sleep(configuration["exposure_time"] + 0.005)
        # end acquisition
        camera.stop_acquisition()
        data_process.join()

    def get_buffer_duration():
        # get time cost of attaching and detaching buffer
        number_of_frames = 0
        for i in range(20):
            number_of_frames += 100
            start_time = time.perf_counter()
            camera.start_acquisition()
            camera.stop_acquisition()
            end_time = time.perf_counter()
            print(
                "time cost to attach a buffer(",
                number_of_frames,
                "):",
                end_time - start_time,
            )

    # test ROI setting
    def test_ROI(roi_height=2048, roi_width=2048):
        camera_height = 2048
        camera_width = 2048

        roi_top = (camera_height - roi_height) / 2
        roi_bottom = roi_top + roi_height - 1
        roi_left = (camera_width - roi_width) / 2
        roi_right = roi_left + roi_width - 1

        width, height = camera.set_ROI(roi_left, roi_top, roi_right, roi_bottom)

        print("image width and height:", width, height)
        print("subarray_hpos", camera.prop_getvalue(property_dict["subarray_hpos"]))
        print("subarray_hsize", camera.prop_getvalue(property_dict["subarray_hsize"]))
        print("subarray_vpos", camera.prop_getvalue(property_dict["subarray_vpos"]))
        print("subarray_vsize", camera.prop_getvalue(property_dict["subarray_vsize"]))
        print(
            "sub array mode(1: OFF, 2: ON): ",
            camera.prop_getvalue(property_dict["subarray_mode"]),
        )

    test_ROI(512, 512)

    data_buffer = [
        SharedNDArray(shape=(512, 512), dtype="uint16") for i in range(number_of_frames)
    ]
    test_acquisition()
