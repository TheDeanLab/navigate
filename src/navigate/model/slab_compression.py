# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Lossless full-frame storage shared by the slab writer and checked readers."""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numcodecs import Blosc, blosc

#: Maximum individual decode allocation, independent of the requested ROI.
MAX_PLANE_BYTES = 128 * 1024 * 1024


def pixel_codec() -> Blosc:
    """Return the fixed Zarr v2 codec for compressed slab format version one."""
    return Blosc(cname="lz4", clevel=1, shuffle=Blosc.BITSHUFFLE, blocksize=0)


@dataclass(frozen=True)
class FrameIntegrity:
    """Encoded file length and CRC of the original contiguous pixel bytes."""

    encoded_bytes: int
    crc32: int

    def __post_init__(self) -> None:
        if type(self.encoded_bytes) is not int or self.encoded_bytes < 16:
            raise ValueError("Invalid compressed frame length")
        if type(self.crc32) is not int or not 0 <= self.crc32 <= 0xFFFFFFFF:
            raise ValueError("Invalid frame checksum")

    def check(self, path: Path, raw_bytes: int) -> None:
        """Reject absent, substituted or oversized chunks before allocation."""
        if (
            raw_bytes > MAX_PLANE_BYTES
            or self.encoded_bytes > raw_bytes + blosc.MAX_OVERHEAD
            or path.is_symlink()
            or not path.is_file()
            or path.stat().st_size != self.encoded_bytes
        ):
            raise ValueError("Missing or invalid compressed frame chunk")

    def decode(
        self, path: Path, shape: tuple[int, int], dtype: np.dtype[Any]
    ) -> np.ndarray:
        """Decode into fixed-sized storage and verify the original pixel CRC."""
        size = shape[0] * shape[1] * dtype.itemsize
        self.check(path, size)
        with path.open("rb") as f:
            data = f.read(self.encoded_bytes + 1)
        if len(data) != self.encoded_bytes or struct.unpack_from("<I4xI", data, 4) != (
            size,
            len(data),
        ):
            raise ValueError("Invalid Blosc frame header")
        plane = np.empty(shape, dtype=dtype)
        try:
            pixel_codec().decode(data, out=plane)
        except (RuntimeError, ValueError) as exc:
            raise ValueError("Corrupt compressed frame") from exc
        if zlib.crc32(plane) != self.crc32:
            raise ValueError("Compressed frame checksum mismatch")
        plane.flags.writeable = False
        return plane
