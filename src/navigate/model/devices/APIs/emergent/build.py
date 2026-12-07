# Copyright (c) 2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Build the optional C facade binding against locally installed vendor headers.

Run explicitly with --sdk-root and --output. Vendor files are never copied into
Navigate. The generated extension belongs outside the checkout and is selected
by the camera hardware binding_path. Building does not open a camera.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cffi import FFI

CDEF = """
typedef unsigned long Camera_Handle;
typedef enum { GVSP_PIX_MONO8, GVSP_PIX_MONO10, CONVERT_PIX_MONO8, CONVERT_PIX_MONO16, ... } PIXEL_FORMAT;
typedef enum { EVT_SUCCESS, EVT_ERROR_AGAIN, EVT_ERROR_BADFD, EVT_ERROR_SRCH,
    EVT_ERROR_DEVICE_LOST_CONNECTION, EVT_ERROR_GENICAM_NOT_MATCH, ... } EVT_ERROR;
typedef struct {
    PIXEL_FORMAT pixel_type;
    unsigned int size_x, size_y;
    int stride;
    unsigned int offset_x, offset_y, padding_x, padding_y, trailer_size_y;
    unsigned long long frame_id;
    unsigned char *imagePtr;
    unsigned int bufferSize;
    unsigned long long timestamp, nsecs;
    int convertColor, convertBitDepth;
    ...;
} EmergentFrame;
typedef struct { char serialNumber[16]; ...; } LabviewDeviceInfo;
typedef struct { int countDevice; ...; } LabviewDeviceSet;
struct EvtParamAttribute { int dataType; int accessMode; ...; };
const char *navigate_esdk_version(void);
const char *EVT_SDKVersion(void);
EVT_ERROR EVT_ListDevices(LabviewDeviceSet *, bool);
EVT_ERROR EVT_GetDeviceInfo(LabviewDeviceSet *, LabviewDeviceInfo *, int);
void EVT_DeviceInfoSetCleanup(LabviewDeviceSet *);
EVT_ERROR EVT_CameraOpen(Camera_Handle *, LabviewDeviceSet *, int);
EVT_ERROR EVT_CameraClose(Camera_Handle);
EVT_ERROR EVT_CameraGetParamAttr(Camera_Handle, const char *, struct EvtParamAttribute *);
EVT_ERROR EVT_CameraGetUInt32Param(Camera_Handle, const char *, unsigned int *);
EVT_ERROR EVT_CameraGetUInt32ParamMin(Camera_Handle, const char *, unsigned int *);
EVT_ERROR EVT_CameraGetUInt32ParamMax(Camera_Handle, const char *, unsigned int *);
EVT_ERROR EVT_CameraGetUInt32ParamInc(Camera_Handle, const char *, unsigned int *);
EVT_ERROR EVT_CameraSetUInt32Param(Camera_Handle, const char *, unsigned int);
EVT_ERROR EVT_CameraGetBoolParam(Camera_Handle, const char *, unsigned char *);
EVT_ERROR EVT_CameraSetBoolParam(Camera_Handle, const char *, unsigned char);
EVT_ERROR EVT_CameraGetStringParam(Camera_Handle, const char *, char *, unsigned long, unsigned long *);
EVT_ERROR EVT_CameraGetStringEnumParam(Camera_Handle, const char *, char *, unsigned long, unsigned long *);
EVT_ERROR EVT_CameraGetEnumParamRange(Camera_Handle, const char *, char *, unsigned long, unsigned long *);
EVT_ERROR EVT_CameraSetEnumParam(Camera_Handle, const char *, const char *);
EVT_ERROR EVT_CameraExecuteCommand(Camera_Handle, const char *);
EVT_ERROR EVT_CameraOpenStream(Camera_Handle);
EVT_ERROR EVT_CameraCloseStream(Camera_Handle);
EVT_ERROR EVT_AllocateFrameBuffer(Camera_Handle, EmergentFrame *, int);
EVT_ERROR EVT_ReleaseFrameBuffer(Camera_Handle, EmergentFrame *);
EVT_ERROR EVT_CameraQueueFrame(Camera_Handle, EmergentFrame *);
EVT_ERROR EVT_CameraGetFrame(Camera_Handle, EmergentFrame *, int);
void *EVT_GetLinesReorderHandle(Camera_Handle);
EVT_ERROR EVT_FrameConvert(EmergentFrame *, EmergentFrame *, int, int, void *);
#define EVT_FRAME_BUFFER_ZERO_COPY ...
#define EVT_FRAME_BUFFER_DEFAULT ...
#define EVT_CONVERT_NONE ...
#define EVT_COLOR_CONVERT_NONE ...
"""

SOURCE = """
#include "EmergentCameraC.h"
#include "esdk.h"
#include <cstddef>
static_assert(sizeof(((EmergentFrame *)0)->frame_id) == 8,
              "Build requires the reviewed 64-bit frame declaration");
const char *navigate_esdk_version(void) { return ESDK_VERSION; }
"""


def builder(sdk_root: str) -> FFI:
    """Create an API-mode builder; layout comes from the vendor C++ compiler."""
    from cffi import FFI

    root = Path(sdk_root).expanduser().resolve() / "eSDK"
    if not (root / "include/EmergentCameraC.h").is_file():
        raise FileNotFoundError("sdk-root must contain eSDK/include/EmergentCameraC.h")
    ffi = FFI()
    ffi.cdef(CDEF)
    ffi.set_source(
        "_navigate_emergent",
        SOURCE,
        source_extension=".cpp",
        include_dirs=[str(root / "include")],
        library_dirs=[str(root / "lib")],
        libraries=["EmergentCameraC"],
        runtime_library_dirs=[str(root / "lib")],
    )
    return ffi


def main() -> None:
    """Compile into an explicitly selected external directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-root", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    output = Path(args.output).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    print(builder(args.sdk_root).compile(tmpdir=str(output), verbose=True))


if __name__ == "__main__":
    main()
