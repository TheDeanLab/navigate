"""Preview ownership, backpressure and identity must not change saved acquisition."""

import multiprocessing as mp
from queue import Queue
from types import SimpleNamespace

import numpy as np
import pytest

from navigate.model.frame_pipeline import FrameStream, OwnedFramePool
from navigate.model.slab_acquisition import SlabAcquisitionService
from navigate.model.slab_preview import SlabPreviewPublisher
from navigate.model.sweep_coordinator import SweepCoordinator
from navigate.model.synthetic_multiview import SyntheticMultiViewBackend
from navigate.model.synthetic_sweep import SyntheticSweepBackend
from test.model.test_frame_pipeline import receipt, record
from test.model.test_multiview_sweep import grouped_plan
from test.model.test_slab_acquisition import settings_for, frozen
from test.model.test_synthetic_slab_acquisition import make_slab, read_attempt


def offer_pattern(output, *, shape=(2304, 4096)):
    pool = OwnedFramePool(1, shape, "uint16")
    identity = record(receipt(FrameStream("acq", "row", 2, "camera")))
    pixels = np.arange(np.prod(shape), dtype=np.uint16).reshape(shape)
    frame = pool.capture(identity, lambda target: np.copyto(target, pixels))
    publisher = SlabPreviewPublisher(output, "request", "generation")
    publisher.offer(frame, SimpleNamespace(sweep=SimpleNamespace(signed_step_um=-1.4)))
    frame.release()
    reused = pool.capture(identity, lambda target: target.fill(123))
    reused.release()
    assert pool.outstanding == 0
    return publisher, pixels


def test_thumbnail_detaches_before_pool_reuse_and_retains_provenance():
    output = Queue(1)
    publisher, original = offer_pattern(output)
    packet = output.get_nowait()
    np.testing.assert_array_equal(packet.pixels, original[::4, ::4])
    assert not packet.pixels.flags.writeable
    assert packet.pixels.shape == (576, 1024)
    assert packet.original_shape == (2304, 4096)
    assert packet.original_dtype == "uint16"
    assert packet.direction == "reverse"
    assert packet.record.receipt.timestamp.source == "exposure-start"
    assert packet.record.planned_position_um == (1, 2, 3)
    assert publisher.error is None


def test_full_or_broken_transport_never_retains_pool_ownership():
    output = Queue(1)
    output.put("occupied")
    publisher, _ = offer_pattern(output, shape=(6, 8))
    assert publisher.error is None and output.get_nowait() == "occupied"

    class Broken:
        def put_nowait(self, packet):
            raise BrokenPipeError("consumer gone")

    publisher, _ = offer_pattern(Broken(), shape=(6, 8))
    assert publisher.error == "consumer gone"


def test_rate_limit_precedes_thumbnail_copy(monkeypatch):
    times = iter((0, 0.1, 0.19))
    monkeypatch.setattr(
        "navigate.model.slab_preview.time",
        SimpleNamespace(monotonic=lambda: next(times)),
    )
    output = Queue(1)
    publisher, _ = offer_pattern(output, shape=(6, 8))
    # An invalid/released frame must not even be accessed between sample times.
    publisher.offer(None, None)
    publisher.offer(None, None)
    assert publisher.error is None and output.qsize() == 1


def test_failed_preview_transport_still_saves_complete_slab(tmp_path):
    class Broken:
        def put_nowait(self, packet):
            raise BrokenPipeError("preview consumer gone")

    service = SlabAcquisitionService(preview_queue=Broken())
    service.start(frozen(service, settings_for(tmp_path)))
    assert service.join(10)
    assert service.status()["status"] == "complete"
    assert service.status()["cleanup_safe"]
    assert service.status()["preview_error"] == "preview consumer gone"


def _exit_with_unconsumed_thumbnail(output):
    output.cancel_join_thread()
    offer_pattern(output)


def test_real_multiprocessing_producer_exits_with_full_unconsumed_queue():
    context = mp.get_context("spawn")
    output = context.Queue(1)
    process = context.Process(target=_exit_with_unconsumed_thumbnail, args=(output,))
    process.start()
    process.join(10)
    try:
        assert not process.is_alive()
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        output.close()


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("grouped", [False, True])
def test_both_capture_paths_offer_correct_identity_before_writer_release(
    tmp_path, direction, grouped, monkeypatch
):
    # Accelerate the preview clock independently of synthetic stage/camera time.
    times = iter(np.arange(10000, dtype=float))
    monkeypatch.setattr(
        "navigate.model.slab_preview.time",
        SimpleNamespace(monotonic=lambda: next(times)),
    )
    output = Queue()
    publisher = SlabPreviewPublisher(output, "request", "generation")
    plan = (grouped_plan if grouped else make_slab)(multi=True, direction=direction)
    backend = SyntheticMultiViewBackend() if grouped else SyntheticSweepBackend()
    result = SweepCoordinator(backend, preview_publisher=publisher).run_slab(
        plan, tmp_path / "slab", "test"
    )
    assert result.complete and publisher.error is None
    packets = [output.get_nowait() for _ in range(output.qsize())]
    saved = {}
    for attempt in result.attempts:
        for metadata, pixels in read_attempt(attempt)[0]:
            key = (attempt.stream.sweep_id, metadata["frame_ordinal"])
            saved[key] = pixels
    assert len(packets) == len(saved)
    for packet in packets:
        key = (packet.record.receipt.stream.sweep_id, packet.record.frame_ordinal)
        np.testing.assert_array_equal(packet.pixels, saved[key])
        sweep = next(s for s in plan.sweeps if str(s.sweep_id) == key[0])
        assert packet.record.row_index == sweep.row_index
        assert packet.record.height_index == sweep.height_index
        assert packet.record.view_id == sweep.view.view_id
        assert packet.direction == ("forward" if direction > 0 else "reverse")


def test_service_announces_same_generation_on_progress_and_terminal(tmp_path):
    output, events = Queue(1), []
    service = SlabAcquisitionService(preview_queue=output, emit=events.append)
    initial = service.start(frozen(service, settings_for(tmp_path)))
    assert service.join(10)
    packet = output.get_nowait()
    assert packet.generation == initial["preview_generation"]
    assert all(p["preview_generation"] == packet.generation for p in events)
    assert service.status()["status"] == "complete"
