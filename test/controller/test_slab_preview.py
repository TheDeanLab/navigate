"""Real Tk surface, worker-only processing, stale epochs and paused rendering."""

import gc
import threading
from dataclasses import replace
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from navigate.controller.slab_preview import (
    PreviewDisplaySettings,
    SlabImageFeedback,
    render_preview,
)
from navigate.tools.tk_thread_guard import install_tk_thread_guard
from test.model.test_slab_preview import offer_pattern


def packet():
    output = Queue(1)
    offer_pattern(output, shape=(6, 8))
    return output.get_nowait()


def test_render_preserves_orientation_clips_manual_limits_and_bounds_size():
    value = packet()
    settings = PreviewDisplaySettings(8, 6, False, 10, 30, "Gray")
    image, histogram = render_preview(value, settings)
    expected = np.clip((value.pixels.astype(float) - 10) * 255 / 20, 0, 255).astype(
        "uint8"
    )
    np.testing.assert_allclose(image[:, :, 0], expected, atol=1)
    assert histogram.sum() == value.pixels.size
    assert image[0, 0, 0] == 0 and image[-1, -1, 0] == 255
    for cmap in ("Inferno", "Viridis"):
        image, _ = render_preview(
            value, replace(settings, colormap=cmap, width=4, height=4)
        )
        assert image.shape == (3, 4, 3)


@pytest.fixture
def feedback(tk_root):
    from tkinter import Toplevel, ttk

    install_tk_thread_guard(tk_root)
    window = Toplevel(tk_root)
    notebook = ttk.Notebook(window)
    notebook.pack(fill="both", expand=True)
    tab = ttk.Frame(notebook)
    notebook.add(tab, text="Camera")
    notebook.camera_tab = tab
    window.geometry("800x600")
    window.update()
    jobs, callbacks = [], []
    parent = SimpleNamespace(
        slab_preview_queue=Queue(1),
        view=SimpleNamespace(camera_waveform=notebook),
        threads_pool=SimpleNamespace(
            createThread=lambda name, worker: jobs.append((name, worker))
        ),
        _run_on_main_thread=lambda fn, *args: callbacks.append((fn, args)),
    )
    value = SlabImageFeedback(parent)
    value.start("request")
    value.handle_status(
        {
            "request_id": "request",
            "status": "running",
            "preview_generation": "generation",
        }
    )
    tk_root.update()
    yield value, jobs, callbacks
    value.shutdown()
    window.destroy()
    # Pytest may retain the fixture object until a later worker triggers GC.
    # Release its Tk references here, on their owning thread.
    value._photo = None
    value.view = value.parent = None
    jobs.clear()
    callbacks.clear()
    gc.collect()


def work(value, jobs, callbacks, *, finish=True):
    value._next = 0
    value.pump()
    value._next = 0
    value.pump()
    assert len(jobs) == 1  # no unbounded render backlog
    name, worker = jobs.pop()
    assert name == "slab_preview"
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    if finish:
        fn, args = callbacks.pop()
        fn(*args)


def test_worker_and_ui_boundaries_pause_hidden_and_contrast(feedback):
    value, jobs, callbacks = feedback
    first = packet()
    value.output.put(first)
    work(value, jobs, callbacks)
    assert value.last_packet is first and value._photo is not None
    assert "reverse" in value.view.identity.get()
    value.view.paused.set(True)
    value.output.put(replace(first, generation="old"))
    work(value, jobs, callbacks)
    assert value.output.empty() and value.last_packet is first
    value.view.minimum.set("5")
    value.view.autoscale.set(False)
    work(value, jobs, callbacks)
    assert value._settings.minimum == 5
    value.view.place_forget()
    value.output.put(replace(first, request_id="other"))
    work(value, jobs, callbacks)
    assert value.output.empty() and value.last_packet is first


def test_late_worker_and_old_generation_cannot_replace_new_scan(feedback):
    value, jobs, callbacks = feedback
    value.output.put(packet())
    work(value, jobs, callbacks, finish=False)
    value.start("new-request")
    fn, args = callbacks.pop()
    fn(*args)
    assert value.last_packet is None and value._photo is None
    value.output.put(packet())
    work(value, jobs, callbacks)
    assert value.last_packet is None


@pytest.mark.parametrize("status", ["complete", "cancelled", "failed", "recovered"])
def test_terminal_preserves_last_image_and_legacy_surface_can_return(feedback, status):
    value, jobs, callbacks = feedback
    value.output.put(packet())
    work(value, jobs, callbacks)
    first = value.last_packet
    value.handle_status(
        {"request_id": "request", "status": status, "cleanup_safe": True}
    )
    assert value.last_packet is first
    assert status in value.view.status.get()
    value.close()
    assert not value._visible and value.last_packet is None


def test_display_failure_is_optional_and_retains_no_hardware_controls(
    feedback, monkeypatch
):
    value, jobs, callbacks = feedback
    monkeypatch.setattr(
        "navigate.controller.slab_preview.render_preview",
        Mock(side_effect=RuntimeError("display fault")),
    )
    value.output.put(packet())
    work(value, jobs, callbacks)
    assert value._error == "display fault"
    assert "acquisition continues" in value.view.status.get()
    assert value._busy


def test_closed_or_unchanged_completed_preview_does_not_schedule_workers(feedback):
    value, jobs, callbacks = feedback
    value.output.put(packet())
    work(value, jobs, callbacks)
    value.handle_status(
        {"request_id": "request", "status": "complete", "cleanup_safe": True}
    )
    value._accept_until = value._next = 0
    value.pump()
    assert not jobs
    value.close()
    value.pump()
    assert not jobs
