"""Offline dual-path bindings, timing and independent NI monitor routing."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from navigate.config.preload import PreloadReport
from navigate.config.preload_rules.configuration import validate_slab_instruments
from navigate.config.slab_instrument import SlabInstrument


@pytest.fixture
def profile() -> dict[str, Any]:
    """Load the same synthetic profile users can select for commissioning."""
    path = (
        Path(__file__).parents[2]
        / "src/navigate/config/slab_instrument_dual_example.yml"
    )
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_legacy_and_dual_profiles_preload_together(profile: dict) -> None:
    legacy = (
        Path(__file__).parents[2] / "src/navigate/config/slab_instrument_example.yml"
    )
    old = yaml.safe_load(legacy.read_text(encoding="utf-8"))
    config = {
        "configuration": {
            "microscopes": {
                "old": {"continuous_slab": old},
                "new": {"continuous_slab": profile},
            }
        }
    }
    report = PreloadReport()
    validate_slab_instruments(SimpleNamespace(configuration=config, report=report))
    assert not report.issues
    original = SlabInstrument.from_dict(old)
    original.require_physical()
    assert original.to_dict() == old
    with pytest.raises(ValueError, match="schema v2"):
        original.paths_for("path_a")


def test_path_selection_order_and_frozen_snapshot(profile: dict) -> None:
    instrument = SlabInstrument.from_dict(profile)
    assert instrument.to_dict() == profile
    assert SlabInstrument.from_dict(instrument.to_dict()) == instrument
    a, b = instrument.paths_for("interleaved")
    assert instrument.paths_for("path_a") == (a,)
    assert instrument.paths_for("path_b") == (b,)
    assert [a["view_id"], b["view_id"]] == ["quest", "quest_b"]
    assert instrument.operating_point(37.5, 1, spacing_um=1.4)["speed_um_s"] == 52.5
    with pytest.raises(ValueError, match="configured operating point"):
        instrument.operating_point(75, 1, spacing_um=1.4)
    with pytest.raises(ValueError, match="Select path"):
        instrument.paths_for("unknown")
    profile["interleaving"]["order"].reverse()
    reverse = SlabInstrument.from_dict(profile)
    assert reverse.paths_for("interleaved") == (b, a)
    assert reverse.fingerprint != instrument.fingerprint
    a["camera"]["serial_number"] = "edited"
    assert instrument.paths_for("interleaved")[0]["camera"]["serial_number"] == "PHX2"
    assert instrument.to_dict()["interleaving"]["order"] == ["path_a", "path_b"]


def test_dual_profiles_never_bind_physical_resources(profile: dict) -> None:
    instrument = SlabInstrument.from_dict(profile)
    with pytest.raises(ValueError, match="synthetic only"):
        instrument.require_physical()
    with pytest.raises(ValueError, match="synthetic only"):
        instrument.resolved([])
    for native in (True, False):
        with pytest.raises(ValueError, match="synthetic only"):
            instrument.program(20, native=native)


def test_routes_resolve_without_sharing_counters(profile: dict) -> None:
    profile["daq"]["devices"]["sync"]["name"] = "Renamed6363"
    instrument = SlabInstrument.from_dict(profile)
    wiring = {row["signal"]: row["terminal"] for row in instrument.wiring()}
    assert wiring["path_a trigger output"] == "PXI1Slot4/port0/line0"
    assert wiring["path_b trigger output"] == "PXI1Slot4/ctr1 → PXI1Slot4/PFI2"
    assert wiring["Position"] == "PXI1Slot3/PFI39 → PXI1Slot3/ctr0, PXI1Slot3/ctr3"
    assert (
        wiring["path_a trigger feedback"]
        == "PXI1Slot3/PFI35 → PXI1Slot3/ctr1, PXI1Slot3/ctr4"
    )
    assert (
        wiring["path_a exposure feedback"]
        == "PXI1Slot3/PFI31 → PXI1Slot3/ctr2, PXI1Slot3/ctr5"
    )
    assert (
        wiring["path_b trigger feedback"]
        == "Renamed6363/PFI0 → Renamed6363/ctr2, Renamed6363/ctr3"
    )
    assert (
        wiring["path_b exposure feedback"]
        == "Renamed6363/PFI8 → Renamed6363/ctr0, Renamed6363/ctr1"
    )
    assert wiring["Native row SYNC"] == "Renamed6363/port0/line0"


def test_independent_rows_preserve_all_monitors_without_latches(profile: dict) -> None:
    profile["native"] = None
    del profile["daq"]["position"]["latched_counter"]
    for path in profile["paths"].values():
        for route in path["feedback"].values():
            del route["latched_counter"]
    instrument = SlabInstrument.from_dict(profile)
    wiring = {row["signal"]: row["terminal"] for row in instrument.wiring()}
    assert "Native row SYNC" not in wiring
    assert wiring["path_b exposure feedback"] == "PXI1Slot2/PFI8 → PXI1Slot2/ctr0"


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", 1),
        ("illumination_mode", "physical"),
        ("paths.path_a.camera.serial_number", " synthetic-quest-b "),
        ("paths.path_a.camera.shape", [48, False]),
        ("paths.path_b.camera.adapter", ""),
        ("paths.path_b.view_id", " QUEST "),
        ("paths.path_a.detection_arm", " "),
        ("paths.path_b.illumination_arm", None),
        ("interleaving.phase_fraction", 0),
        ("interleaving.phase_fraction", 1.0),
        ("interleaving.phase_fraction", float("nan")),
        ("interleaving.guard_ns", -1),
        ("interleaving.guard_ns", True),
        ("interleaving.order", ["path_b", "path_b"]),
        ("paths.path_a.timing.trigger_delay_ns", -1),
        ("paths.path_b.timing.trigger_latency_ns", True),
        ("paths.path_b.timing.row_group_size", 1),
        ("paths.path_a.timing.row_interval_ns", 0),
        ("paths.path_a.timing.row_model", "linearized_grouped"),
        ("paths.path_a.timing.row_direction", 0),
        ("paths.path_a.trigger.line", "waveform/port0/line1"),
        ("paths.path_b.trigger.counter", "sync/ctr7"),
        ("paths.path_b.trigger.terminal", "/WAVEFORM/PFI0"),
        ("paths.path_b.trigger.terminal", "/waveform/PFI7"),
        ("paths.path_a.feedback.trigger.counter", "/COUNTER/ctr0"),
        ("paths.path_a.feedback.exposure.latched_counter", "counter/ctr6"),
        ("paths.path_b.feedback.trigger.counter", "sync/ctr00"),
        ("paths.path_b.feedback.trigger.terminal", "/SYNC/PFI8"),
        ("paths.path_b.feedback.exposure.latched_counter", "/sync/ctr3"),
        ("paths.path_b.feedback.exposure.counter", "counter/ctr7"),
        ("paths.path_b.feedback.exposure.terminal", "missing/PFI8"),
        ("paths.path_a.feedback.exposure", {}),
        ("native.sample_clock", "counter/PXI_Trig2"),
        ("native.timestamp_hz", 100),
        ("native.sync_input", "waveform/port0/line3"),
    ],
)
def test_malformed_profiles_rejected_offline(
    profile: dict, field: str, value: Any
) -> None:
    keys = field.split(".")
    target = profile
    for key in keys[:-1]:
        target = target[key]
    target[keys[-1]] = value
    with pytest.raises((ValueError, TypeError)):
        SlabInstrument.from_dict(profile)


def test_preload_dedicated_pair_requires_dual_schema(profile) -> None:
    legacy = (
        Path(__file__).parents[2] / "src/navigate/config/slab_instrument_example.yml"
    )
    config = {
        "configuration": {
            "microscopes": {
                "pair": {"continuous_slab_pair": profile},
                "bad": {"continuous_slab_pair": yaml.safe_load(legacy.read_bytes())},
            }
        }
    }
    report = PreloadReport()
    validate_slab_instruments(SimpleNamespace(configuration=config, report=report))
    assert len(report.issues) == 1
    assert report.issues[0].path == "configuration.microscopes.bad.continuous_slab_pair"
    assert report.issues[0].fatal
