"""Opt-in full-travel Zaber qualification; never run against an occupied port.

Set NAVIGATE_ZABER_PORT, NAVIGATE_ZABER_ADDRESS, and NAVIGATE_ZABER_SERIAL,
then explicitly select this file with ``pytest -m hardware``. The connected
linear stages must both have a clear 0--300 mm travel envelope. Acceleration
and tuning are never written. Speed and starting positions are restored.
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
import time

import pytest

pytestmark = pytest.mark.hardware


def test_zaber_full_travel_stress() -> None:
    """Exercise movement, fine steps, monitoring, cancellation, and reopening."""
    port = os.environ.get("NAVIGATE_ZABER_PORT")
    if not port:
        pytest.skip("Set NAVIGATE_ZABER_PORT to authorize physical stage motion.")
    from zaber_motion import Units
    from navigate.model.device_startup_functions import start_device

    duration = float(os.environ.get("NAVIGATE_ZABER_DURATION", "600"))
    max_speed = float(os.environ.get("NAVIGATE_ZABER_MAX_SPEED", "100"))
    assert 0 < max_speed <= 1500
    output = Path(os.environ.get("NAVIGATE_ZABER_REPORT", ".cache/zaber-stress.json"))
    output.parent.mkdir(parents=True, exist_ok=True)
    config = {
        "configuration": {
            "microscopes": {
                "zaber_test": {
                    "stage": {
                        "hardware": [
                            {
                                "type": "Zaber",
                                "port": port,
                                "device_number": int(
                                    os.environ["NAVIGATE_ZABER_ADDRESS"]
                                ),
                                "serial_number": os.environ["NAVIGATE_ZABER_SERIAL"],
                                "axes": ["x", "y"],
                                "axes_mapping": [1, 2],
                                "timeout": 0.5,
                            }
                        ],
                        "x_min": 0.0,
                        "x_max": 300000.0,
                        "y_min": 0.0,
                        "y_max": 300000.0,
                    }
                }
            }
        }
    }
    stage = start_device("zaber_test", config, "stage")
    handles = stage._axes
    velocity_unit = Units.VELOCITY_MILLIMETRES_PER_SECOND
    length_unit = Units.LENGTH_MICROMETRES
    original = stage.report_position()
    speeds = {
        axis: handle.settings.get("maxspeed", velocity_unit)
        for axis, handle in handles.items()
    }
    # Save the exact native acceleration for a final equality check; never set it.
    accelerations = {
        axis: handle.settings.get("accel") for axis, handle in handles.items()
    }
    report = {
        "port": port,
        "original_positions_um": original,
        "original_speeds_mm_s": speeds,
        "acceleration_native": accelerations,
        "moves": [],
        "fine_steps": [],
        "readback_seconds": [],
        "stop_seconds": [],
        "reconnect_seconds": [],
        "stationary_encoder_um": [],
        "monitor_reads": 0,
        "monitor_skips": 0,
        "monitor_errors": [],
        "completed": False,
    }
    monitor_stop = Event()

    def save() -> None:
        output.write_text(json.dumps(report, indent=2), encoding="utf-8")

    def snapshot() -> dict:
        with stage.controller.lock:
            return {
                axis: {
                    "pos": handle.get_position(length_unit),
                    "encoder": handle.settings.get("encoder.pos", length_unit),
                    "warnings": sorted(handle.warnings.get_flags()),
                }
                for axis, handle in handles.items()
            }

    def move(targets: dict[str, float], phase: str, speed: float) -> None:
        before = stage.report_position()
        started = time.perf_counter()
        assert stage.move_absolute(
            targets, wait_until_done=True
        ), f"Move failed: {phase}, {targets}"
        elapsed = time.perf_counter() - started
        state = snapshot()
        report["moves"].append(
            dict(
                phase=phase,
                speed_mm_s=speed,
                targets_um=targets,
                before_um=before,
                elapsed_s=elapsed,
                after=state,
            )
        )
        for key, target in targets.items():
            axis = key.removesuffix("_abs")
            assert abs(state[axis]["pos"] - target) <= 0.001
            assert abs(state[axis]["encoder"] - target) <= 1.0
            assert not state[axis]["warnings"], state

    def monitor() -> None:
        while not monitor_stop.wait(0.05):
            try:
                positions = stage.read_position_for_monitor()
                report["monitor_skips" if positions is None else "monitor_reads"] += 1
            except Exception as error:
                report["monitor_errors"].append(repr(error))

    thread = Thread(target=monitor, daemon=True)
    started = time.perf_counter()
    try:
        for handle in handles.values():
            assert handle.is_homed() and not handle.is_busy()
            assert handle.settings.get("limit.min", length_unit) == 0
            assert handle.settings.get("limit.max", length_unit) == 300000
        report["initial_state"] = snapshot()
        for _ in range(200):
            read_started = time.perf_counter()
            stage.report_position()
            report["readback_seconds"].append(time.perf_counter() - read_started)
        print("Zaber readback latency collected", flush=True)
        thread.start()
        for speed in [
            value for value in (100, 250, 500, 1000, 1500) if value <= max_speed
        ]:
            with stage.controller.lock:
                for handle in handles.values():
                    handle.settings.set("maxspeed", speed, velocity_unit)
            for axes in (("x",), ("y",), ("x", "y")):
                for target in (0.0, 300000.0, 0.0):
                    move({f"{axis}_abs": target for axis in axes}, "speed_sweep", speed)
            save()
            print(f"Zaber speed sweep {speed} mm/s complete", flush=True)
        with stage.controller.lock:
            for axis, handle in handles.items():
                handle.settings.set("maxspeed", speeds[axis], velocity_unit)
        move({"x_abs": 150000.0, "y_abs": 150000.0}, "fine_step_setup", 100)
        for _ in range(100):
            report["stationary_encoder_um"].append(snapshot())
            time.sleep(0.01)
        for step in (10.0, 1.0, 0.1, 0.025, 0.01, 0.001):
            for _ in range(20):
                for offset in (step, 0.0):
                    target = 150000.0 + offset
                    assert stage.move_absolute({"x_abs": target, "y_abs": target}, True)
                    time.sleep(0.03)
                    state = snapshot()
                    report["fine_steps"].append(
                        dict(step_um=step, offset_um=offset, after=state)
                    )
                    assert all(
                        abs(value["pos"] - target) <= 0.001 and not value["warnings"]
                        for value in state.values()
                    )
            save()
            print(f"Zaber fine-step {step} um complete", flush=True)
        for _ in range(10):
            with ThreadPoolExecutor() as executor:
                current = stage.report_position()
                target = 0.0 if current["x_pos"] > 150000 else 300000.0
                moving = executor.submit(
                    stage.move_absolute, {"x_abs": target, "y_abs": target}, True
                )
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with stage.controller.lock:
                        busy = all(handle.is_busy() for handle in handles.values())
                    if busy:
                        break
                    time.sleep(0.01)
                assert busy
                stop_started = time.perf_counter()
                stage.stop()
                assert moving.result(timeout=10) is False
                with stage.controller.lock:
                    for handle in handles.values():
                        handle.wait_until_idle()
                report["stop_seconds"].append(time.perf_counter() - stop_started)
        print("Zaber stop/interruption tests complete", flush=True)
        cycle = 0
        while time.perf_counter() - started < duration:
            for target in (0.0, 300000.0):
                move({"x_abs": target, "y_abs": target}, "endurance", 100)
            cycle += 1
            save()
            if cycle % 5 == 0:
                print(f"Zaber endurance {cycle} full-range cycles complete", flush=True)
        assert not report["monitor_errors"]
    finally:
        monitor_stop.set()
        if thread.is_alive():
            thread.join(timeout=5)
        try:
            stage.stop()
            for axis, handle in handles.items():
                handle.wait_until_idle()
                handle.settings.set("maxspeed", speeds[axis], velocity_unit)
                assert handle.settings.get("accel") == accelerations[axis]
            assert stage.move_absolute(
                {key.replace("_pos", "_abs"): value for key, value in original.items()},
                True,
            )
            report["restored_state"] = snapshot()
            report["restored_speeds_mm_s"] = {
                axis: handle.settings.get("maxspeed", velocity_unit)
                for axis, handle in handles.items()
            }
            report["restored_acceleration_native"] = {
                axis: handle.settings.get("accel") for axis, handle in handles.items()
            }
        finally:
            stage.close()
            report["elapsed_seconds"] = time.perf_counter() - started
            save()
    for _ in range(20):
        reopen_started = time.perf_counter()
        reopened = start_device("zaber_test", config, "stage")
        try:
            assert reopened.report_position() == original
        finally:
            reopened.close()
        report["reconnect_seconds"].append(time.perf_counter() - reopen_started)
    report["completed"] = True
    save()
    print(f"Zaber report: {output.resolve()}", flush=True)
