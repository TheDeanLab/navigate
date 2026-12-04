# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Counted camera connections independent of a particular SDK or transport.

One physical serial identity cannot be opened through incompatible producers.
The final successful close evicts the connection; uncertain cleanup retains a
blocked record and must be retried explicitly before another connection opens.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from threading import RLock
from typing import Any, Callable, ClassVar


@dataclass(frozen=True)
class CameraConnectionSpec:
    """Physical identity, compatible producer settings and builder arguments."""

    physical_key: tuple[str, str]
    identity: tuple[str, ...]
    args: tuple[Any, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.physical_key, tuple)
            or len(self.physical_key) != 2
            or any(
                not isinstance(item, str) or not item.strip()
                for item in self.physical_key
            )
            or not isinstance(self.identity, tuple)
            or not self.identity
            or any(
                not isinstance(item, str) or not item.strip() for item in self.identity
            )
            or not isinstance(self.args, tuple)
        ):
            raise ValueError("Shared camera connection identity must be explicit")


@dataclass
class _Connection:
    spec: CameraConnectionSpec
    connection: Any
    owners: int = 0
    close_failed: bool = False


class SharedCameraConnectionFactory:
    """Serialize construction and retain one counted SDK owner per camera."""

    _lock = RLock()
    _connections: ClassVar[dict[tuple[str, str], _Connection]] = {}

    @classmethod
    def acquire_connection(
        cls, spec: CameraConnectionSpec, builder: Callable[..., Any]
    ) -> CameraConnectionLease:
        """Acquire a compatible transport without opening a duplicate device."""
        if not isinstance(spec, CameraConnectionSpec) or not callable(builder):
            raise TypeError("A shared camera requires a connection spec and builder")
        with cls._lock:
            record = cls._connections.get(spec.physical_key)
            if record is None:
                try:
                    connection = builder(*spec.args)
                except Exception as error:
                    cleanup = getattr(error, "cleanup_handle", None)
                    if callable(getattr(cleanup, "close", None)):
                        cls._connections[spec.physical_key] = _Connection(
                            spec, cleanup, owners=1, close_failed=True
                        )
                    raise
                if not callable(getattr(connection, "close", None)):
                    raise TypeError("Camera transport must provide explicit close")
                record = _Connection(spec, connection)
                cls._connections[spec.physical_key] = record
            elif record.close_failed:
                raise RuntimeError(
                    "Shared camera cleanup is unresolved; retry close before reopening"
                )
            elif record.spec.identity != spec.identity:
                raise ValueError(
                    "Camera serial is already open with incompatible producer settings"
                )
            record.owners += 1
            return CameraConnectionLease(cls, record)

    @classmethod
    def _release(cls, record: _Connection) -> None:
        with cls._lock:
            if cls._connections.get(record.spec.physical_key) is not record:
                return
            if record.owners > 1:
                record.owners -= 1
                return
            try:
                record.connection.close()
            except BaseException:
                record.close_failed = True
                raise
            record.owners = 0
            del cls._connections[record.spec.physical_key]

    @classmethod
    def retry_failed_close(cls, physical_key: tuple[str, str]) -> None:
        """Explicitly retry a retained final close, including constructor failures.

        This does not reset an SDK, discard frames, or force ownership release.
        The transport must confirm cleanup before the connection is evicted.
        """
        with cls._lock:
            record = cls._connections.get(physical_key)
            if record is None:
                return
            if not record.close_failed or record.owners != 1:
                raise RuntimeError("Camera does not have one failed final-close owner")
            cls._release(record)


class CameraConnectionLease:
    """One microscope's reference, separate from exclusive capture ownership."""

    def __init__(
        self, factory: type[SharedCameraConnectionFactory], record: _Connection
    ) -> None:
        self._factory, self._record = factory, record
        self.owner_token = object()
        self.closed = False

    @property
    def connection(self) -> Any:
        """Return the shared transport only while this reference is open."""
        if self.closed:
            raise RuntimeError("Camera connection lease is closed")
        return self._record.connection

    def close(self) -> None:
        """Release once atomically, retaining uncertain final cleanup for retry."""
        with self._factory._lock:
            if not self.closed:
                self._factory._release(self._record)
                self.closed = True

    def __del__(self) -> None:
        try:
            if not self._record.close_failed:
                self.close()
        except Exception:
            logging.getLogger(__name__).debug(
                "Shared camera cleanup remains blocked", exc_info=True
            )
