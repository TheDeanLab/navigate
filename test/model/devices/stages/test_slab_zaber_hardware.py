"""Opt-in motion-only qualification of the real slab adapter; no DAQ or camera."""

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

import pytest

from navigate.config.slab_instrument import SlabInstrument
from navigate.model.device_startup_functions import start_device
from navigate.model.devices.stage.slab_zaber import ZaberSlabStageAdapter
from test.model.devices.stages.test_slab_zaber import plan_for, profile_data, spec_for
from test.model.devices.stages.test_zaber import configuration

pytestmark = pytest.mark.hardware


def test_finite_slab_motion_preserves_stacked_stage_settings():
    """Exercise both motors/directions/speeds with existing acceleration/tuning.

    Requires a clear +/- 4.5 mm envelope around each initial position, the
    identified X-MCC/LDQ stack, and exclusive serial access. The optional knob
    permission affects only this commissioning harness, never the adapter.
    """
    port = os.getenv("NAVIGATE_ZABER_SLAB_PORT")
    if not port:
        pytest.skip("Set NAVIGATE_ZABER_SLAB_PORT for an authorized hardware run")
    from zaber_motion.ascii import ServoTuner, ServoTuningParamset

    output = Path(
        os.getenv(
            "NAVIGATE_ZABER_SLAB_REPORT", ".cache/zaber-slab/hardware-motion.json"
        )
    )
    if output.exists():
        raise FileExistsError(f"Preserve the previous hardware report: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "completed": False,
        "runs": [],
    }

    def save():
        output.write_text(json.dumps(report, indent=2), encoding="utf-8")

    stage = start_device("scope", configuration(port=port), "stage")
    device = stage.controller.devices[2]
    axes = stage._axes
    units = stage.controller.units

    def snapshot():
        return {
            "state": json.loads(device.get_state()),
            "tuning": {
                axis: {
                    "live": ServoTuner(handle)
                    .get_tuning(ServoTuningParamset.LIVE)
                    .to_dict(),
                    "startup": str(ServoTuner(handle).get_startup_paramset()),
                }
                for axis, handle in axes.items()
            },
            "positions_um": {
                axis: handle.get_position(units.LENGTH_MICROMETRES)
                for axis, handle in axes.items()
            },
            "encoder_um": {
                axis: handle.settings.get("encoder.pos", units.LENGTH_MICROMETRES)
                for axis, handle in axes.items()
            },
            "idle": all(not handle.is_busy() for handle in axes.values()),
            "warnings": {
                axis: sorted(handle.warnings.get_flags())
                for axis, handle in axes.items()
            },
        }

    knobs = {}
    try:
        assert device.serial_number == 157208 and device.axis_count == 2
        assert [axes[a].peripheral_serial_number for a in ("x", "y")] == [
            157460,
            157459,
        ]
        before = report["before"] = snapshot()
        assert before["idle"] and not any(before["warnings"].values())
        assert all(4500 < value < 295500 for value in before["positions_um"].values())
        knobs = {
            axis: handle.settings.get("knob.enable") for axis, handle in axes.items()
        }
        if any(knobs.values()):
            assert (
                os.getenv("NAVIGATE_ZABER_SLAB_DISABLE_KNOBS") == "1"
            ), "Disable manual knobs or explicitly authorize temporary knob suppression"
            save()
            for axis, handle in axes.items():
                if knobs[axis]:
                    handle.settings.set("knob.enable", 0)
            report["temporarily_disabled_knobs"] = knobs
        for fast in ("x", "y"):
            slow = "y" if fast == "x" else "x"
            for speed in (14.0, 1400.0):
                for direction in (1, -1):
                    data = profile_data()
                    data["stage"]["axes"].update(fast=fast, slow=slow)
                    data["stage"]["adapter_settings"].update(
                        position_tolerance_um=0.6,
                        stationary_tolerance_um=0.15,
                        following_error_limit_um=200.0,
                        settle_time_s=0.5,
                        settle_timeout_s=10.0,
                    )
                    data["motion"].update(
                        return_speed_um_s=1400.0, row_speed_um_s=1400.0
                    )
                    plan = plan_for(fast=fast, speed=speed, direction=direction)
                    origin = before["positions_um"][fast]
                    sweep = replace(
                        plan.sweeps[0],
                        fast_start_um=origin,
                        fast_end_um=origin + direction * 12.6,
                        slow_um=before["positions_um"][slow],
                    )
                    plan = replace(plan, sweeps=(sweep,))
                    adapter = ZaberSlabStageAdapter(
                        stage=stage,
                        profile=SlabInstrument.from_dict(data),
                        controller_exclusive=True,
                    )
                    adapter.preflight(plan, native=False)
                    record = {
                        "axis": fast,
                        "speed_um_s": speed,
                        "direction": direction,
                        "context": adapter.confirmed_context(),
                        "evidence": {},
                    }
                    report["runs"].append(record)
                    save()
                    session = adapter.create_session(
                        (spec_for(plan),), record["evidence"]
                    )
                    start = time.monotonic()
                    try:
                        session.prepare()
                        session.verify_ready()
                        session.start()
                        while not session.poll_idle():
                            time.sleep(0.02)
                        session.wait_until_stopped()
                        session.stop(natural=True)
                        session.restore()
                        session.finalize_position(success=True)
                        session.release()
                    finally:
                        if stage.controller.slab_owner is session:
                            session.stop(natural=False)
                            session.restore()
                            session.release()
                    record["elapsed_s"] = time.monotonic() - start
                    record["returned"] = session.returned
                    assert session.returned
                    assert stage.report_position() == {
                        f"{axis}_pos": value
                        for axis, value in before["positions_um"].items()
                    }
                    save()
                    print(
                        f"Completed {fast} {speed:g} um/s direction {direction:+d}",
                        flush=True,
                    )
        report["completed"] = True
    except BaseException as error:
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        if stage.controller.slab_owner is None:
            for axis, value in knobs.items():
                if axes[axis].settings.get("knob.enable") != value:
                    axes[axis].settings.set("knob.enable", value)
            after = report["after"] = snapshot()
            if "before" in report:
                report["configuration_unchanged"] = (
                    report["before"]["state"] == after["state"]
                )
                report["tuning_unchanged"] = (
                    report["before"]["tuning"] == after["tuning"]
                )
                report["commanded_positions_restored"] = (
                    report["before"]["positions_um"] == after["positions_um"]
                )
            stage.close()
            report["connection_closed"] = True
        save()
    assert report["configuration_unchanged"] and report["tuning_unchanged"]
    assert report["commanded_positions_restored"]
    assert report["after"]["idle"] and not any(report["after"]["warnings"].values())
