# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Decode SPIM Data filesystem references consistently across XML workflows."""

from __future__ import annotations

import nturl2path
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlsplit


def local_reference_path(
    text: str, reference_type: str | None, *, windows: bool
) -> str:
    """Decode a filesystem XML reference without accessing its target.

    Parameters
    ----------
    text : str
        Native path or file URI saved in an XML path element.
    reference_type : str or None
        XML path type, normally ``relative`` or ``absolute``. A file URI
        already identifies an absolute target independently of this attribute.
    windows : bool
        Select Windows drive/UNC conventions or POSIX path conventions.

    Returns
    -------
    str
        Native absolute path, or a decoded relative path. Drive-relative and
        rooted drive-less Windows paths are rejected because their target
        depends on process state. UNC file URIs are supported only on Windows.
    """
    if not text or "\x00" in text:
        raise ValueError("Invalid local XML path reference")
    if reference_type not in (None, "relative", "absolute"):
        raise ValueError("Invalid local XML path type")
    path_type = PureWindowsPath if windows else PurePosixPath
    native = path_type(text)
    # Check native paths before URL parsing: C:\\data is not a URI with scheme c.
    # Native names may contain literal percent signs, '#' or '?'; only file
    # URIs and encoded relative XML references are URL-decoded below.
    if reference_type == "absolute" and native.is_absolute():
        return text

    parsed = urlsplit(text)
    if parsed.scheme:
        if parsed.scheme != "file" or parsed.query or parsed.fragment:
            raise ValueError("Only filesystem references can be normalized")
        host = parsed.netloc
        if host.lower() == "localhost":
            host = ""
        if host and (
            not windows or any(char in host for char in ("@", ":", "\\", "%"))
        ):
            raise ValueError("Unsupported file URI authority")
        if not parsed.path.startswith("/"):
            raise ValueError("File URI must identify an absolute filesystem path")
        if windows:
            # nturl2path accepts legacy drive-relative inputs such as C:folder
            # by adding a slash. Reject them before conversion rather than
            # silently changing which file the XML identifies.
            uri_path = ("//" + host if host else "") + unquote(parsed.path)
            if not host and not uri_path.startswith("//"):
                uri_path = uri_path[1:]
            if not PureWindowsPath(uri_path).is_absolute():
                raise ValueError("File URI must identify an absolute filesystem path")
        decoded = (
            nturl2path.url2pathname(("//" + host if host else "") + parsed.path)
            if windows
            else unquote(parsed.path)
        )
        # A Windows drive or UNC URI cannot be mapped to a POSIX mount
        # automatically. Preserve the original XML and require an explicit
        # path relocation rather than publishing an unusable relative path.
        if not windows and (
            decoded.startswith("//") or PureWindowsPath(decoded.lstrip("/")).drive
        ):
            raise ValueError("Windows file URI requires Windows path conventions")
        if not path_type(decoded).is_absolute() or "\x00" in decoded:
            raise ValueError("File URI must identify an absolute filesystem path")
        return decoded

    decoded = unquote(text)
    relative = path_type(decoded)
    if (
        reference_type == "relative"
        and not relative.drive
        and not relative.root
        and not (windows and any(":" in part for part in relative.parts))
        and "\x00" not in decoded
    ):
        return decoded
    raise ValueError("Invalid local XML path reference")
