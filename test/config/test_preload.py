# Copyright (c) 2021-2026  The University of Texas Southwestern Medical Center.
# All rights reserved.

from multiprocessing import Manager
from multiprocessing.managers import DictProxy
from pathlib import Path

import pytest
import yaml

from navigate.config.config import (
    load_configs,
    update_config_dict,
    verify_experiment_config,
)
from navigate.config.device_schema import canonical_device_type
from navigate.config.preload import (
    PreloadError,
    PreloadReport,
    _log_report,
    preload_configuration,
)
from navigate.config.preload_rules.configuration import (
    _allows_structured_setting_value,
    _default_reference_value,
)
from navigate.config.preload_rules.positions import validate_positions
from navigate.config.configuration_schema import SettingSpec

CONFIG_DIR = Path(__file__).resolve().parents[2] / "src" / "navigate" / "config"


def test_legacy_laser_yaml_needs_no_new_fields(loaded_configuration):
    manager, configuration = loaded_configuration
    preload_configuration(manager, configuration)
    for scope in configuration["configuration"]["microscopes"].values():
        for laser in scope["laser"]:
            assert "software_control" not in laser
            assert "source" not in laser["power"]
    for channel in configuration["experiment"]["MicroscopeState"]["channels"].values():
        assert "confirmed_setpoint_mw" not in channel


def test_serial_laser_options_survive_preload_without_new_experiment_fields(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    name = next(iter(configuration["configuration"]["microscopes"].keys()))
    laser = configuration["configuration"]["microscopes"][name]["laser"][0]
    update_config_dict(
        manager, laser, "power", {"source": "Serial", "hardware": {"type": "Synthetic"}}
    )
    update_config_dict(manager, laser, "software_control", {"type": "synthetic"})
    preload_configuration(manager, configuration)
    assert laser["power"]["source"] == "serial"
    assert laser["software_control"]["type"] == "Synthetic"
    assert "percent_reference_mw" not in laser["power"]
    assert "mode" not in laser["software_control"]


@pytest.mark.parametrize(
    "backend,canonical,baudrate,timeout",
    [
        ("obis", "OBIS", 115200, 0.5),
        ("luxx", "LuxX", 500000, 0.5),
        ("vortran", "Vortran", 19200, 2.0),
    ],
)
def test_laser_backend_defaults_survive_preload(
    loaded_configuration, backend, canonical, baudrate, timeout
):
    from navigate.config.laser import resolve_laser_software_config

    manager, configuration = loaded_configuration
    name = next(iter(configuration["configuration"]["microscopes"].keys()))
    laser = configuration["configuration"]["microscopes"][name]["laser"][0]
    update_config_dict(
        manager, laser, "power", {"source": "serial", "hardware": {"type": "Synthetic"}}
    )
    update_config_dict(
        manager,
        laser,
        "onoff",
        {"hardware": {"type": "NI", "channel": "Dev1/port0/line0"}},
    )
    update_config_dict(
        manager, laser, "software_control", {"type": backend, "port": "COM7"}
    )
    preload_configuration(manager, configuration)
    assert laser["software_control"]["type"] == canonical
    assert "baudrate" not in laser["software_control"]
    assert "timeout" not in laser["software_control"]
    assert "mode" not in laser["software_control"]
    assert resolve_laser_software_config(laser).baudrate == baudrate
    assert resolve_laser_software_config(laser).timeout == timeout
    assert resolve_laser_software_config(laser).mode == "preserve"


@pytest.mark.parametrize("mode", ["digital", "mixed"])
def test_luxx_unsupported_configured_modes_are_rejected(loaded_configuration, mode):
    manager, configuration = loaded_configuration
    name = next(iter(configuration["configuration"]["microscopes"].keys()))
    laser = configuration["configuration"]["microscopes"][name]["laser"][0]
    update_config_dict(
        manager,
        laser,
        "software_control",
        {"type": "LuxX", "port": "COM7", "mode": mode},
    )
    with pytest.raises(PreloadError, match="LuxX"):
        preload_configuration(manager, configuration)


@pytest.mark.parametrize("duplicate", [True, False])
def test_compatible_serial_ports_can_be_shared_across_microscopes(
    loaded_configuration, duplicate
):
    manager, configuration = loaded_configuration
    scopes = list(configuration["configuration"]["microscopes"].values())
    assert len(scopes) >= 2
    for scope, port in zip(scopes[:2], ["COM7", "com7" if duplicate else "COM8"]):
        update_config_dict(
            manager,
            scope["laser"][0],
            "software_control",
            {"type": "Vortran", "port": port},
        )
    preload_configuration(manager, configuration)


def test_windows_serial_port_identity_ignores_case_and_device_prefix():
    from navigate.config.laser import laser_serial_port_key

    assert laser_serial_port_key(r"\\.\COM7") == laser_serial_port_key("com7")


@pytest.mark.parametrize(
    "different", [{"type": "OBIS"}, {"baudrate": 9600}, {"timeout": 3}]
)
def test_shared_laser_connection_options_must_match(loaded_configuration, different):
    manager, configuration = loaded_configuration
    scopes = list(configuration["configuration"]["microscopes"].values())
    for scope, options in zip(scopes[:2], [{}, different]):
        update_config_dict(
            manager,
            scope["laser"][0],
            "software_control",
            {"type": "Vortran", "port": "COM7", **options},
        )
    with pytest.raises(PreloadError, match="Incompatible shared laser port"):
        preload_configuration(manager, configuration)


def test_serial_port_identity_resolves_aliases_without_io(tmp_path):
    from navigate.config.laser import laser_serial_port_key

    port = tmp_path / "ttyUSB1"
    port.touch()
    alias = tmp_path / "stable-id"
    try:
        alias.symlink_to(port)
    except OSError:
        pytest.skip("Creating symlinks requires privileges on this platform")
    assert laser_serial_port_key(str(alias)) == laser_serial_port_key(str(port))


def test_explicit_serial_bench_configuration_survives_preload(loaded_configuration):
    from navigate.config.laser import resolve_laser_software_config

    manager, configuration = loaded_configuration
    scope = next(iter(configuration["configuration"]["microscopes"].values()))
    laser = scope["laser"][0]
    update_config_dict(
        manager,
        laser,
        "power",
        {
            "source": "serial",
            "percent_reference_mw": 10,
            "hardware": {"type": "Synthetic"},
        },
    )
    update_config_dict(manager, laser, "onoff", {"hardware": {"type": "Synthetic"}})
    update_config_dict(
        manager,
        laser,
        "software_control",
        {"type": "Vortran", "port": "/dev/ttyUSB1", "bench_mode": True},
    )
    preload_configuration(manager, configuration)
    options = resolve_laser_software_config(laser)
    assert options.bench_mode
    assert options.power_reference_mw == 10
    assert options.mode == "preserve"


@pytest.mark.parametrize(
    "software,power",
    [
        ({"type": "unknown"}, {"source": "serial", "hardware": {"type": "Synthetic"}}),
        ({"type": "None"}, {"source": "serial", "hardware": {"type": "Synthetic"}}),
        ({"type": "Vortran"}, {"source": "serial", "hardware": {"type": "Synthetic"}}),
        (
            {"type": "Synthetic", "mode": "analog"},
            {"source": "serial", "hardware": {"type": "Synthetic"}},
        ),
        (
            {"type": "Synthetic"},
            {"source": "serial", "hardware": {"type": "NI", "channel": "Dev1/ao0"}},
        ),
        (
            {"type": "Synthetic", "timeout": 0},
            {"source": "serial", "hardware": {"type": "Synthetic"}},
        ),
    ],
)
def test_invalid_serial_routing_is_fatal_instead_of_falling_back(
    loaded_configuration, software, power
):
    manager, configuration = loaded_configuration
    name = next(iter(configuration["configuration"]["microscopes"].keys()))
    laser = configuration["configuration"]["microscopes"][name]["laser"][0]
    update_config_dict(manager, laser, "power", power)
    update_config_dict(manager, laser, "software_control", software)
    with pytest.raises(PreloadError):
        preload_configuration(manager, configuration)


@pytest.mark.parametrize("value", [None, "missing"])
def test_old_experiment_missing_or_null_channel_power_gets_default(
    loaded_configuration, value
):
    manager, configuration = loaded_configuration
    channels = configuration["experiment"]["MicroscopeState"]["channels"]
    channel = next(iter(channels.values()))
    if value == "missing":
        channel.pop("laser_power", None)
    else:
        channel["laser_power"] = None
    preload_configuration(manager, configuration)
    assert channel["laser_power"] == 20.0


@pytest.fixture
def loaded_configuration():
    with Manager() as manager:
        configuration = load_configs(
            manager,
            configuration=CONFIG_DIR / "configuration.yaml",
            experiment=CONFIG_DIR / "experiment.yml",
            waveform_constants=CONFIG_DIR / "waveform_constants.yml",
            rest_api_config=CONFIG_DIR / "rest_api_config.yml",
            waveform_templates=CONFIG_DIR / "waveform_templates.yml",
            gui=CONFIG_DIR / "gui_configuration.yml",
        )
        yield manager, configuration


@pytest.mark.parametrize("loader", [preload_configuration, verify_experiment_config])
@pytest.mark.parametrize("step", [0.01, 0.25, 1.75, "0.25"])
def test_experiment_loading_preserves_fractional_stage_steps(
    loaded_configuration, loader, step
):
    manager, configuration = loaded_configuration
    preload_configuration(manager, configuration)
    stages = configuration["experiment"]["StageParameters"]
    microscopes = list(configuration["configuration"]["microscopes"].keys())
    for microscope in microscopes:
        for axis in ("xy", "z", "theta", "f"):
            stages[microscope][f"{axis}_step"] = step

    loader(manager, configuration)

    for microscope in microscopes:
        for axis in ("xy", "z", "theta", "f"):
            assert stages[microscope][f"{axis}_step"] == float(step)


def test_preload_warning_and_fatal_logs_are_wrapped_with_separators(caplog):
    report = PreloadReport()
    report.add_issue("warning.path", "warning-rule", "warning message")
    report.add_issue("fatal.path", "fatal-rule", "fatal message", fatal=True)

    with caplog.at_level("WARNING", logger="config"):
        _log_report(report)

    separator = "-" * 30
    assert (
        f"{separator}\nPreload issue warning.path: warning message\n{separator}"
        in caplog.text
    )
    assert (
        f"{separator}\nPreload issue fatal.path: fatal message\n{separator}"
        in caplog.text
    )


def test_preload_allows_stage_list_backed_text_settings():
    """Stage list settings are valid structured values for legacy text fields."""
    for name in (
        "axes",
        "axes_mapping",
        "feedback_alignment",
        "joystick_axes",
    ):
        assert _allows_structured_setting_value(name, ["x"])


def test_preload_keeps_loaded_sections_as_shared_dicts(loaded_configuration):
    manager, configuration = loaded_configuration

    preload_configuration(manager, configuration)

    for name in (
        "configuration",
        "experiment",
        "waveform_constants",
        "rest_api_config",
        "waveform_templates",
        "gui",
    ):
        assert isinstance(configuration[name], DictProxy)


def test_preload_removes_camera_trigger_source_backups(loaded_configuration):
    manager, configuration = loaded_configuration

    preload_configuration(manager, configuration)

    camera_parameters = configuration["experiment"]["CameraParameters"]
    microscope_name = configuration["experiment"]["MicroscopeState"]["microscope_name"]
    camera_parameters["trigger_source_backup"] = "External"
    camera_parameters[microscope_name]["trigger_source_backup"] = "External"

    preload_configuration(manager, configuration)

    assert "trigger_source_backup" not in camera_parameters
    assert "trigger_source_backup" not in camera_parameters[microscope_name]


def test_preload_renames_lasers_without_user_facing_report(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["lasers"] = microscope.pop("laser")

    report = preload_configuration(manager, configuration)

    assert "laser" in microscope
    assert "lasers" not in microscope
    assert not any("lasers" in change.path for change in report.changes)
    assert any("laser" in change.path for change in report.debug_changes)


def test_preload_renames_remote_focus_device_without_user_facing_report(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["remote_focus_device"] = microscope.pop("remote_focus")

    report = preload_configuration(manager, configuration)

    assert "remote_focus" in microscope
    assert "remote_focus_device" not in microscope
    assert not any("remote_focus_device" in change.path for change in report.changes)
    assert any("remote_focus" in change.path for change in report.debug_changes)


def test_preload_adds_synthetic_missing_required_device(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope.pop("camera")

    report = preload_configuration(manager, configuration)

    assert microscope["camera"]["hardware"]["type"] == "synthetic.Synthetic"
    assert any(
        change.rule == "missing-required-device" and change.path.endswith(".camera")
        for change in report.changes
    )


def test_preload_generates_unified_laser_hardware(loaded_configuration):
    manager, configuration = loaded_configuration
    laser = configuration["configuration"]["microscopes"]["Mesoscale"]["laser"][0]
    laser["onoff"]["hardware"]["type"] = "ASI"
    laser["onoff"]["hardware"]["channel"] = "output"
    laser["power"]["hardware"]["type"] = "Synthetic"
    laser["wavelength"] = "488"
    laser.pop("hardware", None)

    preload_configuration(manager, configuration)

    assert laser["wavelength"] == 488
    assert laser["hardware"]["type"] == "asi.ASI"
    assert laser["hardware"]["channel"] == "output"
    assert laser["hardware"]["wavelength"] == 488


def test_preload_raises_for_invalid_laser_wavelength(loaded_configuration):
    manager, configuration = loaded_configuration
    laser = configuration["configuration"]["microscopes"]["Mesoscale"]["laser"][0]
    laser["wavelength"] = "not-a-wavelength"

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "wavelength"
        and issue.path == "configuration.microscopes.Mesoscale.laser"
        for issue in error.value.report.issues
    )


def test_preload_adds_zoom_hardware_defaults(loaded_configuration):
    manager, configuration = loaded_configuration
    zoom = configuration["configuration"]["microscopes"]["Mesoscale"]["zoom"]
    zoom.pop("hardware", None)

    preload_configuration(manager, configuration)

    assert zoom["hardware"]["type"] == "synthetic.Synthetic"
    assert zoom["hardware"]["servo_id"] == 0


def test_preload_adds_zoom_position_and_pixel_size_defaults(loaded_configuration):
    manager, configuration = loaded_configuration
    zoom = configuration["configuration"]["microscopes"]["Mesoscale"]["zoom"]
    zoom.pop("position", None)
    zoom.pop("pixel_size", None)

    preload_configuration(manager, configuration)

    assert dict(zoom["position"]) == {"N/A": 0}
    assert dict(zoom["pixel_size"]) == {"N/A": 1.0}


def test_preload_adds_missing_zoom_pixel_size_with_warning(loaded_configuration):
    manager, configuration = loaded_configuration
    zoom = configuration["configuration"]["microscopes"]["Mesoscale"]["zoom"]
    update_config_dict(manager, zoom, "position", {"1x": 0, "2x": 100})
    update_config_dict(manager, zoom, "pixel_size", {"1x": 0.5})

    report = preload_configuration(manager, configuration)

    assert zoom["pixel_size"]["2x"] == 1.0
    assert any(
        issue.rule == "zoom-pixel-size-default" and "2x" in issue.path
        for issue in report.issues
    )


def test_preload_removes_empty_zoom_stage_positions(loaded_configuration):
    manager, configuration = loaded_configuration
    zoom = configuration["configuration"]["microscopes"]["Mesoscale"]["zoom"]
    update_config_dict(manager, zoom, "stage_positions", {})

    preload_configuration(manager, configuration)

    assert "stage_positions" not in zoom


def test_preload_normalizes_filter_wheel_shape_and_name(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    filter_wheel = microscope["filter_wheel"]
    filter_wheel.pop("name", None)
    filter_wheel["hardware"]["name"] = "Emission Wheel"
    microscope["filter_wheel"] = filter_wheel

    preload_configuration(manager, configuration)

    assert len(microscope["filter_wheel"]) == 1
    assert microscope["filter_wheel"][0]["name"] == "Emission Wheel"
    assert microscope["filter_wheel"][0]["hardware"]["name"] == "Emission Wheel"


def test_preload_filter_wheel_uses_config_name_for_matching_reference(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    first_wheel = microscope["filter_wheel"]
    second_wheel = {
        "name": "Duplicate Reference Name",
        "hardware": {
            "type": first_wheel["hardware"]["type"],
            "wheel_number": first_wheel["hardware"]["wheel_number"],
        },
        "available_filters": dict(first_wheel["available_filters"]),
        "filter_wheel_delay": first_wheel.get("filter_wheel_delay", 0.03),
    }
    first_wheel.pop("name", None)
    first_wheel["hardware"].pop("name", None)
    update_config_dict(
        manager,
        microscope,
        "filter_wheel",
        [dict(first_wheel), second_wheel],
    )

    preload_configuration(manager, configuration)

    for wheel in microscope["filter_wheel"]:
        assert wheel["name"] == "Duplicate Reference Name"
        assert wheel["hardware"]["name"] == "Duplicate Reference Name"


def test_preload_adds_empty_filter_for_synthetic_filter_wheel(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    filter_wheel = microscope["filter_wheel"]
    filter_wheel["hardware"]["type"] = "Synthetic"
    filter_wheel.pop("available_filters", None)

    report = preload_configuration(manager, configuration)

    assert dict(microscope["filter_wheel"][0]["available_filters"]) == {"Empty": 0}
    assert any(issue.rule == "filter-wheel-default-filter" for issue in report.issues)


def test_preload_adds_empty_filter_for_synthetic_mode_filter_wheel(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    filter_wheel = microscope["filter_wheel"]
    filter_wheel["hardware"]["type"] = "Sutter"
    update_config_dict(manager, filter_wheel, "available_filters", {})

    report = preload_configuration(manager, configuration, is_synthetic=True)

    assert dict(microscope["filter_wheel"][0]["available_filters"]) == {"Empty": 0}
    assert any(issue.rule == "filter-wheel-default-filter" for issue in report.issues)


def test_preload_raises_for_real_filter_wheel_without_filters(loaded_configuration):
    manager, configuration = loaded_configuration
    filter_wheel = configuration["configuration"]["microscopes"]["Mesoscale"][
        "filter_wheel"
    ]
    filter_wheel["hardware"]["type"] = "Sutter"
    filter_wheel.pop("available_filters", None)

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "filter-wheel-missing-filters"
        for issue in error.value.report.issues
    )


def test_preload_raises_for_ni_filter_wheel_without_valid_channel(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    filter_wheel = configuration["configuration"]["microscopes"]["Mesoscale"][
        "filter_wheel"
    ]
    filter_wheel["hardware"]["type"] = "NI"
    update_config_dict(manager, filter_wheel, "available_filters", {"GFP": 1})

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "filter-wheel-invalid-ni-channel"
        for issue in error.value.report.issues
    )


def test_preload_accepts_ni_filter_wheel_valid_channel(loaded_configuration):
    manager, configuration = loaded_configuration
    filter_wheel = configuration["configuration"]["microscopes"]["Mesoscale"][
        "filter_wheel"
    ]
    filter_wheel["hardware"]["type"] = "NI"
    update_config_dict(
        manager, filter_wheel, "available_filters", {"GFP": "PXI6733/port0/line1"}
    )

    report = preload_configuration(manager, configuration)

    assert not any(
        issue.rule == "filter-wheel-invalid-ni-channel" for issue in report.issues
    )


def test_preload_raises_for_ni_remote_focus_without_valid_channel(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    remote_focus = configuration["configuration"]["microscopes"]["Mesoscale"][
        "remote_focus"
    ]
    remote_focus["hardware"]["type"] = "NI"
    remote_focus["hardware"]["channel"] = "ao2"

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "ni-invalid-channel" for issue in error.value.report.issues
    )


def test_preload_raises_for_ni_daq_without_valid_trigger_channels(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    daq = configuration["configuration"]["microscopes"]["Mesoscale"]["daq"]
    daq["hardware"]["type"] = "NI"
    daq["trigger_source"] = "PFI0"
    daq["master_trigger_out_line"] = "PXI6259/port0/line1"
    daq["camera_trigger_out_line"] = "/PXI6259/ctr0"

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "ni-invalid-channel"
        and issue.path.endswith("daq[0].trigger_source")
        for issue in error.value.report.issues
    )


def test_preload_warns_for_invalid_ni_daq_laser_port_switcher(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    daq = configuration["configuration"]["microscopes"]["Mesoscale"]["daq"]
    daq["hardware"]["type"] = "NI"
    daq["laser_port_switcher"] = "port0line0"

    report = preload_configuration(manager, configuration)

    assert any(
        issue.rule == "ni-invalid-optional-channel"
        and issue.path.endswith("daq[0].laser_port_switcher")
        and not issue.fatal
        for issue in report.issues
    )


def test_preload_allows_empty_ni_daq_laser_port_switcher(loaded_configuration):
    manager, configuration = loaded_configuration
    daq = configuration["configuration"]["microscopes"]["Mesoscale"]["daq"]
    daq["hardware"]["type"] = "NI"
    daq["laser_port_switcher"] = ""

    report = preload_configuration(manager, configuration)

    assert not any(
        issue.path.endswith("daq[0].laser_port_switcher") for issue in report.issues
    )


def test_preload_synthetic_mode_skips_ni_channel_validation(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["daq"]["hardware"]["type"] = "NI"
    microscope["daq"]["trigger_source"] = "PFI0"
    microscope["daq"]["laser_port_switcher"] = "port0line0"
    microscope["remote_focus"]["hardware"]["type"] = "NI"
    microscope["remote_focus"]["hardware"]["channel"] = "ao2"

    report = preload_configuration(manager, configuration, is_synthetic=True)

    assert not any(issue.rule.startswith("ni-") for issue in report.issues)


def test_preload_raises_for_ni_galvo_without_valid_channel(loaded_configuration):
    manager, configuration = loaded_configuration
    galvo = configuration["configuration"]["microscopes"]["Mesoscale"]["galvo"][0]
    galvo["hardware"]["type"] = "NI"
    galvo["hardware"]["channel"] = "PXI6259/"

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "ni-invalid-channel" for issue in error.value.report.issues
    )


def test_preload_raises_for_ni_stage_without_valid_axes_mapping(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    stage = configuration["configuration"]["microscopes"]["Mesoscale"]["stage"][
        "hardware"
    ][0]
    stage["type"] = "NI"
    stage["axes"] = ["f"]
    stage["axes_mapping"] = ["ao0"]

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "ni-invalid-channel"
        and issue.path.endswith("stage.hardware[0].axes_mapping[0]")
        for issue in error.value.report.issues
    )


def test_preload_raises_for_ni_stage_with_incomplete_axes_mapping(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    stage = configuration["configuration"]["microscopes"]["Mesoscale"]["stage"][
        "hardware"
    ][0]
    stage["type"] = "NI"
    stage["axes"] = ["f", "theta"]
    stage["axes_mapping"] = ["PXI6259/ao0"]

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "ni-stage-invalid-axes-mapping"
        for issue in error.value.report.issues
    )


def test_preload_raises_for_ni_shutter_without_channel(loaded_configuration):
    manager, configuration = loaded_configuration
    shutter = configuration["configuration"]["microscopes"]["Mesoscale"]["shutter"]
    shutter["hardware"]["type"] = "NI"
    shutter["hardware"].pop("channel", None)

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "ni-invalid-channel" for issue in error.value.report.issues
    )


def test_preload_raises_for_ni_laser_branch_without_valid_channel(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    laser = configuration["configuration"]["microscopes"]["Mesoscale"]["laser"][0]
    laser["onoff"]["hardware"]["type"] = "NI"
    laser["onoff"]["hardware"]["channel"] = "port0line2"

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "ni-invalid-channel" for issue in error.value.report.issues
    )


def test_preload_repairs_gui_channel_count_and_defaults(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["camera"]["count"] = 8
    configuration["gui"].pop("channel_settings", None)
    configuration["gui"].pop("remote_focus_waveform", None)

    preload_configuration(manager, configuration)

    assert configuration["gui"]["channel_settings"]["count"] == 8
    assert (
        configuration["gui"]["remote_focus_waveform"]["amplitude_step_size"] == 0.0001
    )


def test_preload_adds_gui_popup_defaults_and_display_toggles(loaded_configuration):
    manager, configuration = loaded_configuration
    configuration["gui"].pop("stage_limits", None)
    configuration["gui"].pop("stack_acquisition", None)
    configuration["gui"].pop("time", None)
    configuration["gui"].pop("histogram", None)
    configuration["gui"].pop("mip_display", None)

    report = preload_configuration(manager, configuration)

    assert configuration["gui"]["stack_acquisition"]["step_size"]["step"] == 0.01
    assert configuration["gui"]["stage_limits"]["min"] == -1000000
    assert configuration["gui"]["stage_limits"]["max"] == 1000000
    assert configuration["gui"]["time"]["timepoints"]["step"] == 1
    assert configuration["gui"]["histogram"]["enabled"] is True
    assert configuration["gui"]["mip_display"]["enabled"] is True
    assert any(change.rule == "gui-default" for change in report.changes)


def test_preload_normalizes_valid_gui_setting_types(loaded_configuration):
    manager, configuration = loaded_configuration
    configuration["gui"]["channel_settings"]["laser_power"]["max"] = "75"
    configuration["gui"]["time"]["timepoints"]["step"] = "2"
    update_config_dict(manager, configuration["gui"], "histogram", {"enabled": "false"})

    report = preload_configuration(manager, configuration)

    assert configuration["gui"]["channel_settings"]["laser_power"]["max"] == 75.0
    assert configuration["gui"]["time"]["timepoints"]["step"] == 2
    assert configuration["gui"]["histogram"]["enabled"] is False
    assert any(change.rule == "gui-type-normalized" for change in report.changes)


def test_preload_replaces_invalid_gui_setting_with_default(loaded_configuration):
    manager, configuration = loaded_configuration
    configuration["gui"]["remote_focus_waveform"]["amplitude_step_size"] = 0
    configuration["gui"]["channel_settings"]["laser_power"]["min"] = -1
    update_config_dict(manager, configuration["gui"], "mip_display", {"enabled": "bad"})

    report = preload_configuration(manager, configuration)

    assert (
        configuration["gui"]["remote_focus_waveform"]["amplitude_step_size"] == 0.0001
    )
    assert configuration["gui"]["channel_settings"]["laser_power"]["min"] == 0
    assert configuration["gui"]["mip_display"]["enabled"] is True
    assert any(issue.rule == "gui-invalid-default" for issue in report.issues)


def test_preload_removes_invalid_unknown_gui_setting(loaded_configuration):
    manager, configuration = loaded_configuration
    update_config_dict(manager, configuration["gui"], "custom", {"setting": "bad"})

    report = preload_configuration(manager, configuration)

    assert "setting" not in configuration["gui"]["custom"]
    assert any(
        issue.rule == "gui-invalid-removed" and issue.path == "gui.custom.setting"
        for issue in report.issues
    )


def test_preload_preserves_calibration_preferences(loaded_configuration):
    manager, configuration = loaded_configuration
    preferences = {"axis": "y", "channel": "CH2", "step": "3", "reverse": False}
    update_config_dict(
        manager,
        configuration["gui"],
        "pixel_size_calibration",
        {"scope": {"20x": preferences}},
    )

    preload_configuration(manager, configuration)

    saved = configuration["gui"]["pixel_size_calibration"]["scope"]["20x"]
    assert dict(saved) == preferences
    assert saved["reverse"] is False


def test_preload_preserves_gui_theme_values(loaded_configuration):
    manager, configuration = loaded_configuration
    configuration["gui"]["theme"]["palette"]["accent"] = "not-a-number"

    preload_configuration(manager, configuration)

    assert configuration["gui"]["theme"]["palette"]["accent"] == "not-a-number"


def test_preload_detects_canonical_ni_remote_focus_for_autofocus(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["remote_focus"]["hardware"]["type"] = "NIRemoteFocus"
    microscope["remote_focus"]["hardware"]["channel"] = "PXI6259/ao9"
    configuration["experiment"].pop("AutoFocusParameters", None)

    preload_configuration(manager, configuration)

    autofocus = configuration["experiment"]["AutoFocusParameters"]
    assert "PXI6259/ao9" in autofocus["Mesoscale"]["remote_focus"]


def test_preload_adds_synthetic_stage_axes_to_autofocus(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["stage"]["hardware"][0]["type"] = "Synthetic"
    microscope["stage"]["hardware"][0]["axes"] = ["x", "y", "z", "theta", "f"]
    configuration["experiment"].pop("AutoFocusParameters", None)

    preload_configuration(manager, configuration)

    autofocus_stage = configuration["experiment"]["AutoFocusParameters"]["Mesoscale"][
        "stage"
    ]
    assert set(autofocus_stage.keys()) == {"x", "y", "z", "theta", "f"}


def test_preload_preserves_stale_autofocus_entries(loaded_configuration):
    manager, configuration = loaded_configuration
    update_config_dict(
        manager,
        configuration["experiment"],
        "AutoFocusParameters",
        {
            "Mesoscale": {
                "stage": {"x": {}, "stale_axis": {}},
                "stale_device": {"ref": {}},
            },
            "StaleMicroscope": {"stage": {"x": {}}},
        },
    )

    preload_configuration(manager, configuration)

    autofocus = configuration["experiment"]["AutoFocusParameters"]
    assert "StaleMicroscope" in autofocus
    assert "stale_device" in autofocus["Mesoscale"]
    assert "stale_axis" in autofocus["Mesoscale"]["stage"]
    assert "y" in autofocus["Mesoscale"]["stage"]
    assert "coarse_range" in autofocus["Mesoscale"]["stage"]["x"]


def test_preload_saving_defaults_do_not_add_label(loaded_configuration):
    manager, configuration = loaded_configuration
    configuration["experiment"].pop("Saving", None)

    preload_configuration(manager, configuration)

    assert "label" not in configuration["experiment"]["Saving"]


def test_preload_camera_parameters_preserve_stale_microscope_and_sync_root(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    update_config_dict(
        manager,
        configuration["experiment"],
        "CameraParameters",
        {
            "x_pixels": 1,
            "y_pixels": 1,
            "Mesoscale": {
                "x_pixels": 1000,
                "y_pixels": 500,
                "sensor_mode": "Light-Sheet",
                "readout_direction": "Bidirectional",
                "number_of_pixels": 20,
                "binning": "2x2",
                "databuffer_size": 50,
                "is_centered": True,
                "readout_time": 0,
            },
            "StaleMicroscope": {"x_pixels": 10, "y_pixels": 10},
        },
    )
    configuration["experiment"]["MicroscopeState"]["microscope_name"] = "Mesoscale"

    preload_configuration(manager, configuration)

    camera_parameters = configuration["experiment"]["CameraParameters"]
    assert "StaleMicroscope" in camera_parameters
    assert camera_parameters["x_pixels"] == 1000
    assert camera_parameters["y_pixels"] == 500
    assert camera_parameters["img_x_pixels"] == 500
    assert camera_parameters["img_y_pixels"] == 250
    assert camera_parameters["center_x"] == 500
    assert camera_parameters["center_y"] == 250


def test_preload_preserves_stage_axes_as_lists(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]

    preload_configuration(manager, configuration)

    stage_hardware = microscope["stage"]["hardware"][0]
    assert list(stage_hardware["axes"]) == ["x", "y", "z", "theta", "f"]


@pytest.mark.parametrize(
    "axes_yaml",
    [
        "['x', 'y', 'z']",
        '["x", "y", "z"]',
        "[x, y, z]",
    ],
)
def test_preload_accepts_yaml_stage_axes_list_forms(loaded_configuration, axes_yaml):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    stage_hardware = microscope["stage"]["hardware"][0]
    stage_hardware["axes"] = yaml.load(axes_yaml, Loader=yaml.FullLoader)
    stage_hardware["axes_mapping"] = ["X", "Y", "Z"]

    preload_configuration(manager, configuration)

    assert list(stage_hardware["axes"]) == ["x", "y", "z"]


def test_preload_synthetic_stage_axes_are_lists(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope.pop("stage")

    preload_configuration(manager, configuration)

    stage_hardware = microscope["stage"]["hardware"][0]
    assert list(stage_hardware["axes"]) == ["x", "y", "z", "theta", "f"]


def test_preload_adds_synthetic_stage_for_missing_required_axes(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["stage"]["hardware"][0]["axes"] = ["x", "z"]
    microscope["stage"]["hardware"][0]["axes_mapping"] = ["X", "Z"]

    report = preload_configuration(manager, configuration)

    stage_hardware = microscope["stage"]["hardware"]
    assert len(stage_hardware) == 2
    assert list(stage_hardware[0]["axes"]) == ["x", "z"]
    assert list(stage_hardware[1]["axes"]) == ["y", "f", "theta"]
    assert stage_hardware[1]["type"].lower().startswith("synthetic")
    assert str(stage_hardware[1]["serial_number"]).startswith("stage_")
    assert any(change.rule == "missing-stage-axes" for change in report.changes)


def test_preload_does_not_add_stage_when_required_axes_are_covered(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]

    preload_configuration(manager, configuration)

    assert len(microscope["stage"]["hardware"]) == 1


def test_preload_removes_invalid_stage_coupled_axes_pairs(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["stage"]["hardware"][0]["axes"] = ["x", "y", "z", "theta", "f"]
    update_config_dict(
        manager,
        microscope["stage"],
        "coupled_axes",
        {"x": "y", "z": "missing", "missing": "f"},
    )

    preload_configuration(manager, configuration)

    assert dict(microscope["stage"]["coupled_axes"]) == {"x": "y"}


def test_preload_removes_stage_coupled_axes_when_no_pairs_valid(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    update_config_dict(
        manager,
        microscope["stage"],
        "coupled_axes",
        {"missing": "y", "x": "missing"},
    )

    preload_configuration(manager, configuration)

    assert "coupled_axes" not in microscope["stage"]


def test_preload_removes_invalid_stage_joystick_axes(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["stage"]["hardware"][0]["axes"] = ["x", "y", "z"]
    update_config_dict(
        manager,
        microscope["stage"],
        "joystick_axes",
        ["x", "missing", "z"],
    )

    preload_configuration(manager, configuration)

    assert list(microscope["stage"]["joystick_axes"]) == ["x", "z"]


def test_preload_removes_stage_joystick_axes_when_none_valid(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    update_config_dict(
        manager,
        microscope["stage"],
        "joystick_axes",
        ["missing", "other"],
    )

    preload_configuration(manager, configuration)

    assert "joystick_axes" not in microscope["stage"]


def test_preload_synthetic_mode_adds_missing_stage_reference_serial_number(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    stage_hardware = microscope["stage"]["hardware"][0]
    stage_hardware["type"] = "ASI"
    stage_hardware.pop("serial_number", None)

    preload_configuration(manager, configuration, is_synthetic=True)

    assert stage_hardware["type"] == "ASI"
    assert stage_hardware["serial_number"].startswith("stage_")


def test_preload_adds_missing_required_devices_after_inheritance(loaded_configuration):
    manager, configuration = loaded_configuration
    microscopes = configuration["configuration"]["microscopes"]
    microscopes["Child (Mesoscale)"] = {}
    microscopes["Mesoscale"].pop("zoom")

    report = preload_configuration(manager, configuration)

    assert "Child" in microscopes
    assert "Child (Mesoscale)" not in microscopes
    assert microscopes["Child"]["zoom"]["hardware"]["type"] == "synthetic.Synthetic"
    assert any(change.path.endswith(".Mesoscale.zoom") for change in report.changes)
    assert any(change.path.endswith(".Child.zoom") for change in report.changes)


def test_preload_does_not_syntheticize_existing_real_type_in_synthetic_mode(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["hardware"]["type"] = "HamamatsuOrca"

    preload_configuration(manager, configuration, is_synthetic=True)

    assert camera["hardware"]["type"] == "hamamatsu.HamamatsuOrca"


def test_preload_does_not_change_laser_control_types_in_synthetic_mode(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    laser = configuration["configuration"]["microscopes"]["Mesoscale"]["laser"][0]
    laser["onoff"]["hardware"]["type"] = "RealOnOffController"
    laser["power"]["hardware"]["type"] = "RealPowerController"

    preload_configuration(manager, configuration, is_synthetic=True)

    assert laser["onoff"]["hardware"]["type"] == "RealOnOffController"
    assert laser["power"]["hardware"]["type"] == "RealPowerController"


def test_preload_synthetic_mode_skips_real_schema_validation(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration

    def schema(category, manufacturer, model):
        if category == "camera" and manufacturer == "hamamatsu":
            return {"real_required": SettingSpec(str, required=True)}
        return {}

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        schema,
    )

    report = preload_configuration(manager, configuration, is_synthetic=True)

    assert not report.has_fatal_issues
    assert not any(issue.path.endswith(".real_required") for issue in report.issues)


def test_preload_synthetic_mode_adds_synthetic_schema_defaults_silently(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera.pop("synthetic_required", None)

    def schema(category, manufacturer, model):
        if category == "camera" and manufacturer == "synthetic":
            return {
                "synthetic_required": SettingSpec(str, default="present", required=True)
            }
        if category == "camera":
            return {"real_required": SettingSpec(str, required=True)}
        return {}

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        schema,
    )

    report = preload_configuration(manager, configuration, is_synthetic=True)

    assert camera["synthetic_required"] == "present"
    assert not report.has_fatal_issues
    assert not any(
        change.rule == "schema-required-default" for change in report.changes
    )


@pytest.mark.parametrize(
    "category,raw_type,expected",
    [
        ("camera", "hamamatsu.HamamatsuOrca", "hamamatsu.HamamatsuOrca"),
        ("camera", "hamamatsu.HamamatsuOrcaCamera", "hamamatsu.HamamatsuOrca"),
        ("camera", "HamamatsuOrcaCamera", "hamamatsu.HamamatsuOrca"),
        ("camera", "HamamatsuOrca", "hamamatsu.HamamatsuOrca"),
        ("zoom", "SyntheticZoom", "synthetic.Synthetic"),
        ("zoom", "synthetic", "synthetic.Synthetic"),
        ("galvo", "NIGalvo", "ni.NI"),
    ],
)
def test_canonical_device_type_uses_device_python_file_name(
    category, raw_type, expected
):
    assert canonical_device_type(category, raw_type) == expected


def test_preload_normalizes_device_types_before_reference_check(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["camera"]["hardware"]["type"] = "hamamatsu.HamamatsuOrcaCamera"
    microscope["zoom"]["hardware"]["type"] = "SyntheticZoom"
    microscope["galvo"][0]["hardware"]["type"] = "NIGalvo"

    report = preload_configuration(manager, configuration)

    assert microscope["camera"]["hardware"]["type"] == "hamamatsu.HamamatsuOrca"
    assert microscope["zoom"]["hardware"]["type"] == "synthetic.Synthetic"
    assert microscope["galvo"][0]["hardware"]["type"] == "ni.NI"
    assert any(change.rule == "device-type-normalized" for change in report.changes)


@pytest.mark.parametrize(
    "raw_type,expected",
    [
        ("ni.NI", "NI"),
        ("asi.ASI", "ASI"),
        ("synthetic.Synthetic", "Synthetic"),
    ],
)
def test_preload_normalizes_prefixed_daq_type_to_startup_token(
    loaded_configuration, raw_type, expected
):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    microscope["daq"]["hardware"]["type"] = raw_type

    report = preload_configuration(manager, configuration)

    assert microscope["daq"]["hardware"]["type"] == expected
    assert any(change.rule == "device-type-normalized" for change in report.changes)


def test_preload_silently_adds_optional_reference_field(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    zoom = configuration["configuration"]["microscopes"]["Mesoscale"]["zoom"]
    zoom["hardware"]["type"] = "synthetic"
    zoom["hardware"].pop("servo_id", None)

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {"hardware/servo_id": SettingSpec(int, required=False)}
            if category == "zoom"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert zoom["hardware"]["servo_id"] == 0
    assert not any(
        change.rule == "device-reference-fields" for change in report.changes
    )
    assert not report.has_fatal_issues


def test_reference_default_adds_unused_zoom_servo_id():
    assert (
        _default_reference_value(
            "zoom", "servo_id", 0, existing_values={0, "1", "not-a-number"}
        )
        == 2
    )


def test_preload_adds_unused_filter_wheel_number(loaded_configuration, monkeypatch):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    first_wheel = microscope["filter_wheel"]
    second_wheel = {
        "hardware": {
            "type": first_wheel["hardware"]["type"],
            "name": "Second Wheel",
        },
        "available_filters": dict(first_wheel["available_filters"]),
        "filter_wheel_delay": first_wheel.get("filter_wheel_delay", 0.03),
    }
    update_config_dict(
        manager,
        microscope,
        "filter_wheel",
        [dict(first_wheel), second_wheel],
    )
    filter_wheels = microscope["filter_wheel"]

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {"hardware/wheel_number": SettingSpec(int, required=False)}
            if category == "filter_wheel"
            else {}
        ),
    )

    preload_configuration(manager, configuration)

    assert (
        filter_wheels[1]["hardware"]["wheel_number"]
        != filter_wheels[0]["hardware"]["wheel_number"]
    )


def test_preload_warns_for_duplicate_device_reference(loaded_configuration):
    manager, configuration = loaded_configuration
    microscope = configuration["configuration"]["microscopes"]["Mesoscale"]
    first_wheel = microscope["filter_wheel"]
    second_wheel = {
        "hardware": {
            "type": first_wheel["hardware"]["type"],
            "wheel_number": first_wheel["hardware"]["wheel_number"],
            "name": "Duplicate Wheel",
        },
        "available_filters": dict(first_wheel["available_filters"]),
        "filter_wheel_delay": first_wheel.get("filter_wheel_delay", 0.03),
    }
    update_config_dict(
        manager,
        microscope,
        "filter_wheel",
        [dict(first_wheel), second_wheel],
    )

    report = preload_configuration(manager, configuration)

    duplicate_issues = [
        issue for issue in report.issues if issue.rule == "duplicate-device-reference"
    ]
    assert duplicate_issues
    assert not duplicate_issues[0].fatal
    assert "only the first one will be loaded" in duplicate_issues[0].message


def test_preload_raises_for_required_reference_field(loaded_configuration, monkeypatch):
    manager, configuration = loaded_configuration
    zoom = configuration["configuration"]["microscopes"]["Mesoscale"]["zoom"]
    zoom["hardware"].pop("servo_id", None)

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {"hardware/servo_id": SettingSpec(int, required=True)}
            if category == "zoom"
            else {}
        ),
    )

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "schema-required-missing" for issue in error.value.report.issues
    )


def test_preload_adds_required_schema_default(loaded_configuration, monkeypatch):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera.pop("required_default", None)

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {"required_default": SettingSpec(str, default="present", required=True)}
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert camera["required_default"] == "present"
    assert any(change.rule == "schema-required-default" for change in report.changes)


def test_preload_uses_hardware_connection_value_for_schema_serial_number(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera.pop("serial_number", None)
    camera["hardware"]["serial_number"] = "camera-serial-123"

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {"serial_number": SettingSpec(str, default="", required=True)}
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert "serial_number" not in camera
    assert camera["hardware"]["serial_number"] == "camera-serial-123"
    assert not any(
        change.path.endswith(".camera.serial_number") for change in report.changes
    )


def test_preload_replaces_structured_required_scalar_with_default(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    update_config_dict(manager, camera, "required_scalar", {"bad": 1})

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "required_scalar": SettingSpec(
                    float,
                    default=1.0,
                    required=True,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert camera["required_scalar"] == 1.0
    assert any(
        change.rule == "schema-invalid-default"
        and change.path.endswith(".required_scalar")
        for change in report.changes
    )


def test_preload_replaces_structured_hamamatsu_defect_correct_mode_with_default(
    loaded_configuration,
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    update_config_dict(manager, camera, "defect_correct_mode", {"bad": 1})

    report = preload_configuration(manager, configuration)

    assert camera["defect_correct_mode"] == 1.0
    assert any(
        change.rule == "schema-invalid-default"
        and change.path.endswith(".defect_correct_mode")
        for change in report.changes
    )


def test_preload_normalizes_required_int_within_range(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    cameras = [
        microscope["camera"]
        for microscope in configuration["configuration"]["microscopes"].values()
    ]
    for camera in cameras:
        camera["required_int"] = "3"

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "required_int": SettingSpec(
                    int,
                    minimum=1,
                    maximum=4,
                    required=True,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert all(camera["required_int"] == 3 for camera in cameras)
    assert any(
        change.rule == "schema-type-normalized"
        and change.path.endswith(".required_int")
        for change in report.changes
    )


def test_preload_replaces_out_of_range_required_int_with_default_warning(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["required_int"] = 10

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "required_int": SettingSpec(
                    int,
                    default=2,
                    minimum=1,
                    maximum=4,
                    required=True,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert camera["required_int"] == 2
    assert any(
        issue.rule == "schema-invalid-default"
        and issue.path.endswith(".required_int")
        and not issue.fatal
        for issue in report.issues
    )


def test_preload_replaces_out_of_range_optional_int_with_default_warning(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["optional_int"] = 10

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "optional_int": SettingSpec(
                    int,
                    default=2,
                    minimum=1,
                    maximum=4,
                    required=False,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert camera["optional_int"] == 2
    assert any(
        issue.rule == "schema-optional-invalid-default"
        and issue.path.endswith(".optional_int")
        and not issue.fatal
        for issue in report.issues
    )


def test_preload_normalizes_required_float_within_range(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    cameras = [
        microscope["camera"]
        for microscope in configuration["configuration"]["microscopes"].values()
    ]
    for camera in cameras:
        camera["required_float"] = "3.5"

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "required_float": SettingSpec(
                    float,
                    minimum=1.0,
                    maximum=4.0,
                    required=True,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert all(camera["required_float"] == 3.5 for camera in cameras)
    assert any(
        change.rule == "schema-type-normalized"
        and change.path.endswith(".required_float")
        for change in report.changes
    )


def test_preload_replaces_out_of_range_required_float_with_default_warning(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["required_float"] = 10.0

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "required_float": SettingSpec(
                    float,
                    default=2.5,
                    minimum=1.0,
                    maximum=4.0,
                    required=True,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert camera["required_float"] == 2.5
    assert any(
        issue.rule == "schema-invalid-default"
        and issue.path.endswith(".required_float")
        and not issue.fatal
        for issue in report.issues
    )


def test_preload_replaces_out_of_range_optional_float_with_default_warning(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["optional_float"] = 10.0

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "optional_float": SettingSpec(
                    float,
                    default=2.5,
                    minimum=1.0,
                    maximum=4.0,
                    required=False,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert camera["optional_float"] == 2.5
    assert any(
        issue.rule == "schema-optional-invalid-default"
        and issue.path.endswith(".optional_float")
        and not issue.fatal
        for issue in report.issues
    )


def test_preload_ignores_missing_optional_schema_choice(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera.pop("optional_choice", None)

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "optional_choice": SettingSpec(
                    str,
                    default="valid",
                    choices=("valid", "other"),
                    required=False,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert "optional_choice" not in camera
    assert not any("optional_choice" in issue.path for issue in report.issues)


def test_preload_replaces_invalid_optional_schema_choice_with_default(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["optional_choice"] = "invalid"

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "optional_choice": SettingSpec(
                    str,
                    default="valid",
                    choices=("valid", "other"),
                    required=False,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert camera["optional_choice"] == "valid"
    assert any(
        issue.rule == "schema-optional-invalid-default"
        and issue.path.endswith(".optional_choice")
        and not issue.fatal
        for issue in report.issues
    )


def test_preload_replaces_structured_optional_schema_choice_with_default(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    update_config_dict(manager, camera, "optional_choice", {"bad": 1})

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "optional_choice": SettingSpec(
                    str,
                    default="valid",
                    choices=("valid", "other"),
                    required=False,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert camera["optional_choice"] == "valid"
    assert any(
        issue.rule == "schema-optional-invalid-default"
        and issue.path.endswith(".optional_choice")
        and not issue.fatal
        for issue in report.issues
    )


def test_preload_removes_invalid_optional_schema_choice_without_default(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["optional_choice"] = "invalid"

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "optional_choice": SettingSpec(
                    str,
                    choices=("valid", "other"),
                    required=False,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    report = preload_configuration(manager, configuration)

    assert "optional_choice" not in camera
    assert any(
        issue.rule == "schema-optional-invalid-removed"
        and issue.path.endswith(".optional_choice")
        and not issue.fatal
        for issue in report.issues
    )


def test_preload_raises_for_required_schema_value_without_default(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {"missing_required": SettingSpec(str, required=True)}
            if category == "camera"
            else {}
        ),
    )

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert error.value.report.has_fatal_issues
    assert any(
        issue.rule == "schema-required-missing" for issue in error.value.report.issues
    )


def test_preload_raises_for_structured_required_scalar_without_default(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    update_config_dict(manager, camera, "required_scalar", {"bad": 1})

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {"required_scalar": SettingSpec(float, required=True)}
            if category == "camera"
            else {}
        ),
    )

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "schema-invalid-value" and issue.path.endswith(".required_scalar")
        for issue in error.value.report.issues
    )


def test_preload_raises_for_out_of_range_required_int_without_default(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["required_int"] = 10

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "required_int": SettingSpec(
                    int,
                    minimum=1,
                    maximum=4,
                    required=True,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "schema-invalid-value"
        and issue.path.endswith(".required_int")
        and issue.fatal
        for issue in error.value.report.issues
    )


def test_preload_raises_for_out_of_range_required_float_without_default(
    loaded_configuration, monkeypatch
):
    manager, configuration = loaded_configuration
    camera = configuration["configuration"]["microscopes"]["Mesoscale"]["camera"]
    camera["required_float"] = 10.0

    monkeypatch.setattr(
        "navigate.config.preload_rules.configuration.get_configuration_schema",
        lambda category, manufacturer, model: (
            {
                "required_float": SettingSpec(
                    float,
                    minimum=1.0,
                    maximum=4.0,
                    required=True,
                )
            }
            if category == "camera"
            else {}
        ),
    )

    with pytest.raises(PreloadError) as error:
        preload_configuration(manager, configuration)

    assert any(
        issue.rule == "schema-invalid-value"
        and issue.path.endswith(".required_float")
        and issue.fatal
        for issue in error.value.report.issues
    )


def test_preload_validates_multi_positions(loaded_configuration):
    manager, configuration = loaded_configuration
    positions = [
        ["X", "Y", "Z"],
        [1, 2, 3],
        ["bad", 2, 3],
    ]

    preload_configuration(manager, configuration, multi_positions=positions)

    assert configuration["multi_positions"] == [["X", "Y", "Z"], [1, 2, 3]]


def test_preload_sets_empty_multi_positions_when_not_provided(loaded_configuration):
    manager, configuration = loaded_configuration
    configuration.pop("multi_positions", None)

    preload_configuration(manager, configuration)

    assert configuration["multi_positions"] == []


def test_positions_rule_discards_partial_header_before_validation():
    positions = [
        ["X", "bad", "header"],
        [1, 2, 3],
        ["bad", 2, 3],
        [4, 5, 6],
    ]

    assert validate_positions(positions) == [[1, 2, 3], [4, 5, 6]]


def test_positions_rule_returns_empty_list_for_missing_or_invalid_positions():
    assert validate_positions(None) == []
    assert validate_positions({}) == []
    assert validate_positions([["X", "Y", "Z"]]) == []


def test_positions_rule_removes_scalar_rows_without_crashing():
    assert validate_positions([1, [2, 3], "bad"]) == [[2, 3]]
