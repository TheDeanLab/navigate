"""Counted startup ownership, alias conflicts and explicit failed-close recovery."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import RLock, get_ident
from unittest.mock import Mock

import pytest

from navigate.model.device_startup_functions import start_device
from navigate.model.devices.camera.base import CameraBase
from navigate.model.devices.camera.prodrive import ProdriveYooka21FCamera
from navigate.model.devices.camera.shared_connection import (
    CameraConnectionSpec,
    SharedCameraConnectionFactory,
)
from test.model.devices.camera.test_prodrive import Producer, configuration


class IncompleteOpenError(RuntimeError):
    def __init__(self, cleanup_handle: Producer) -> None:
        super().__init__("open failed and cleanup failed")
        self.cleanup_handle = cleanup_handle


@pytest.fixture(autouse=True)
def factory(monkeypatch):
    monkeypatch.setattr(SharedCameraConnectionFactory, "_connections", {})
    monkeypatch.setattr(
        CameraBase, "get_offset_variance_maps", lambda self: (None, None)
    )
    return SharedCameraConnectionFactory


def spec(path="/producer.cti"):
    return CameraConnectionSpec(("yooka", "serial"), (path,), (path, "serial"))


def test_concurrent_references_open_once_and_last_close_evicts(factory):
    connection = Producer()
    builder = Mock(return_value=connection)
    with ThreadPoolExecutor(max_workers=4) as executor:
        leases = list(
            executor.map(
                lambda _: factory.acquire_connection(spec(), builder), range(12)
            )
        )
    builder.assert_called_once_with("/producer.cti", "serial")
    assert len({id(lease.owner_token) for lease in leases}) == 12
    for lease in leases[:-1]:
        lease.close()
        lease.close()
    assert connection.closed == 0
    leases[-1].close()
    assert connection.closed == 1 and not factory._connections
    new = factory.acquire_connection(spec(), builder)
    assert builder.call_count == 2
    new.close()


def test_incompatible_producer_rejected_before_open(factory):
    connection = Producer()
    lease = factory.acquire_connection(spec(), lambda *args: connection)
    builder = Mock()
    with pytest.raises(ValueError, match="incompatible"):
        factory.acquire_connection(spec("/other.cti"), builder)
    builder.assert_not_called()
    lease.close()


def test_concurrent_close_releases_one_lease_once(
    factory: type[SharedCameraConnectionFactory], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing one alias concurrently must leave the other alias usable."""
    connection = Producer()
    first = factory.acquire_connection(spec(), lambda *args: connection)
    second = factory.acquire_connection(spec(), lambda *args: connection)
    waiting: Queue[int] = Queue()
    lock = RLock()
    main_thread = get_ident()

    class ObservedLock:
        def __enter__(self) -> None:
            if get_ident() != main_thread:
                waiting.put(get_ident())
            lock.acquire()

        def __exit__(self, *exc_info: object) -> None:
            lock.release()

    monkeypatch.setattr(factory, "_lock", ObservedLock())
    with ThreadPoolExecutor(max_workers=2) as executor:
        # Queue both close calls at the real reentrant lock. Before the fix,
        # both have already read closed=False by the time they reach this lock.
        with factory._lock:
            closes = [executor.submit(first.close) for _ in range(2)]
            assert len({waiting.get(timeout=30) for _ in range(2)}) == 2
        for close in closes:
            close.result(timeout=30)

    assert first.closed and not second.closed
    assert connection.closed == 0
    assert second.connection is connection
    assert factory._connections[spec().physical_key].owners == 1
    second.close()
    assert connection.closed == 1 and not factory._connections


def test_close_failure_retains_connection_until_explicit_retry(factory):
    connection = Producer()
    lease = factory.acquire_connection(spec(), lambda *args: connection)
    connection.fail_close = True
    with pytest.raises(RuntimeError, match="close failed"):
        lease.close()
    assert not lease.closed and factory._connections
    with pytest.raises(RuntimeError, match="retry close"):
        factory.acquire_connection(spec(), lambda *args: pytest.fail("reopened"))
    connection.fail_close = False
    factory.retry_failed_close(spec().physical_key)
    assert connection.closed == 1 and not factory._connections
    lease.close()
    assert connection.closed == 1


def test_canonical_cti_aliases_share_identity(tmp_path):
    real = tmp_path / "producer.cti"
    real.touch()
    alias = tmp_path / "alias.cti"
    alias.symlink_to(real)
    hardware = {"serial_number": "serial", "cti_path": str(real)}
    assert ProdriveYooka21FCamera.connection_spec(
        hardware
    ) == ProdriveYooka21FCamera.connection_spec({**hardware, "cti_path": str(alias)})


@pytest.mark.parametrize(
    "hardware",
    [
        {},
        {"serial_number": "", "cti_path": "p"},
        {"serial_number": 123, "cti_path": "p"},
        {"serial_number": "s"},
    ],
)
def test_missing_real_identity_fails_before_sdk_open(hardware):
    with pytest.raises(ValueError):
        ProdriveYooka21FCamera.connection_spec(hardware)


def test_startup_constructor_failure_releases_new_owner(factory, monkeypatch):
    connection = Producer()
    connection.values["PixelFormat"] = "Mono12p"
    monkeypatch.setattr(ProdriveYooka21FCamera, "connect", lambda *args: connection)
    with pytest.raises(ValueError, match="pixel format"):
        start_device("scope", configuration(), "camera")
    assert connection.closed == 1 and not factory._connections


def test_constructor_failure_does_not_close_existing_alias(factory, monkeypatch):
    connection = Producer()
    monkeypatch.setattr(ProdriveYooka21FCamera, "connect", lambda *args: connection)
    first = start_device("scope", configuration(), "camera")
    connection.values["PixelFormat"] = "Mono12p"
    with pytest.raises(ValueError, match="pixel format"):
        start_device("scope", configuration(), "camera")
    assert connection.closed == 0
    connection.values["PixelFormat"] = "Mono12"
    first.close_camera()
    assert connection.closed == 1


def test_constructor_and_final_cleanup_failure_are_both_reported(factory, monkeypatch):
    connection = Producer()
    connection.values["PixelFormat"] = "Mono12p"
    connection.fail_close = True
    monkeypatch.setattr(ProdriveYooka21FCamera, "connect", lambda *args: connection)
    with pytest.raises(
        RuntimeError, match="pixel format.*cleanup failed.*close failed"
    ):
        start_device("scope", configuration(), "camera")
    assert factory._connections
    connection.fail_close = False
    hardware = configuration()["configuration"]["microscopes"]["scope"]["camera"][
        "hardware"
    ]
    factory.retry_failed_close(
        ProdriveYooka21FCamera.connection_spec(hardware).physical_key
    )
    assert connection.closed == 1


def test_incomplete_open_cleanup_is_retained_without_reopening(factory):
    cleanup = Producer()
    error = IncompleteOpenError(cleanup)
    builder = Mock(side_effect=error)
    with pytest.raises(RuntimeError, match="open failed"):
        factory.acquire_connection(spec(), builder)
    with pytest.raises(RuntimeError, match="retry close"):
        factory.acquire_connection(spec(), builder)
    assert builder.call_count == 1
    factory.retry_failed_close(spec().physical_key)
    assert cleanup.closed == 1 and not factory._connections


def test_wrong_camera_model_rejected_during_startup(factory, monkeypatch):
    connection = Producer()
    connection.identity["model"] = "Yooka-21M"
    monkeypatch.setattr(ProdriveYooka21FCamera, "connect", lambda *args: connection)
    with pytest.raises(ValueError, match="identity"):
        start_device("scope", configuration(), "camera")
    assert connection.closed == 1
