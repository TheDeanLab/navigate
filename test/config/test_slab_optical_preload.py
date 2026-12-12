"""Microscope optical defaults validate independently of specimen references."""

from copy import deepcopy
from multiprocessing import Manager
from types import SimpleNamespace

import pytest

from navigate.config.config import update_config_dict
from navigate.config.preload import PreloadError, PreloadReport, _run_rules
from navigate.config.preload_rules.configuration import CONFIGURATION_RULES
from navigate.tools.slab_optical_geometry import default_optical_geometry
from test.tools.test_slab_geometry import make_calibration


def nominal_optics() -> dict:
    """Return a nominal +135-degree preset with no specimen coordinates."""
    document = default_optical_geometry(make_calibration())
    document["geometry_id"] = "scope-nominal-plus135"
    view = document["views"][0]
    view.update(mode="angle_xz", angle_xz_deg=135, camera_identity="camera-1")
    view["qualification"]["status"] = "nominal"
    return document


def optical_rule():
    return next(
        rule for rule in CONFIGURATION_RULES if rule.name == "slab_optical_geometry"
    )


def test_microscope_optics_validate_without_hardware_or_specimen_and_remain_nominal():
    optics = nominal_optics()
    config = {
        "configuration": {
            "microscopes": {"scope": {"slab_optical_geometry": optics}, "old": {}}
        }
    }
    before = deepcopy(config)
    report = PreloadReport()
    _run_rules(SimpleNamespace(configuration=config, report=report), [optical_rule()])
    assert not report.issues
    assert config == before


@pytest.mark.parametrize("malformed", [None, {}, "optics.json", {"schema_version": 2}])
def test_invalid_microscope_optical_preset_stops_preload_without_repair(malformed):
    config = {
        "configuration": {
            "microscopes": {"scope": {"slab_optical_geometry": malformed}}
        }
    }
    before = deepcopy(config)
    report = PreloadReport()
    with pytest.raises(PreloadError):
        _run_rules(
            SimpleNamespace(configuration=config, report=report), [optical_rule()]
        )
    assert len(report.fatal_issues) == 1
    issue = report.fatal_issues[0]
    assert issue.path == "configuration.microscopes.scope.slab_optical_geometry"
    assert issue.rule == "slab-optical-geometry"
    assert config == before


def test_optical_preset_accepts_nested_manager_proxies():
    optics = nominal_optics()
    with Manager() as manager:
        config = manager.dict()
        update_config_dict(
            manager,
            config,
            "configuration",
            {"microscopes": {"scope": {"slab_optical_geometry": optics}}},
        )
        report = PreloadReport()
        _run_rules(
            SimpleNamespace(configuration=config, report=report), [optical_rule()]
        )
        assert not report.issues
        saved = config["configuration"]["microscopes"]["scope"]["slab_optical_geometry"]
        assert saved["views"][0]["angle_xz_deg"] == 135
        assert saved["views"][0]["qualification"]["status"] == "nominal"
