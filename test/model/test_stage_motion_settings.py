"""Axis capabilities, readback checks and device transaction tests."""

from __future__ import annotations

from threading import RLock
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock

import pytest

from navigate.model.devices.APIs.sutter.MP285 import MP285
from navigate.model.devices.stage.asi import ASIStage, MS2000Stage, MFC2000Stage
from navigate.model.devices.stage.conex import ConexStage
from navigate.model.devices.stage.pi import PIStage
from navigate.model.devices.stage.sutter import MP285Stage
from navigate.model.devices.stage.synthetic import SyntheticStage
from navigate.model.devices.stage.thorlabs import KIM001Stage, KST101Stage, KINESISStage
from navigate.model.stage_motion_settings import stage_motion_settings
from test.model.devices.APIs.asi import test_asi_scan
from test.model.devices.stages import test_zaber, test_zaber_servo

# Reuse the existing serial emulator and Zaber device fixtures.
tiger = test_asi_scan.tiger
sdk = test_zaber.sdk
stage = test_zaber.stage
servo = test_zaber_servo.servo


def configuration(axes=("x",), mapping=("Z",), **kwargs):
    hardware = dict(
        axes=axes,
        axes_mapping=mapping,
        apply_default_settings=False,
        serial_number="123",
        **kwargs,
    )
    return {
        "configuration": {"microscopes": {"scope": {"stage": {"hardware": hardware}}}}
    }


def model_for(device, **stages):
    scope = NS(stages={"x": device, **stages})
    return NS(
        microscopes={"scope": scope}, is_acquiring=False, _require_slab_idle=Mock()
    )


def read(model):
    return stage_motion_settings(
        model, dict(operation="read", request_id=1, microscope="scope")
    )


def apply(model, before, *, axis="x", confirmed=None, **changes):
    return stage_motion_settings(
        model,
        dict(
            operation="apply",
            request_id=2,
            microscope="scope",
            axis=axis,
            expected=before["axes"][axis],
            confirmed="velocity" in changes if confirmed is None else confirmed,
            changes=changes,
        ),
    )


@pytest.mark.parametrize("cls", [ASIStage, MS2000Stage, MFC2000Stage])
def test_asi_uses_mapped_motor_and_keeps_speed_and_ramp_independent(tiger, cls):
    device = cls("scope", tiger, configuration())
    model = model_for(device, y=object())
    tiger.serial.fail_once["ACCEL Z?"] = b":Z=10 A\r\n"
    before = read(model)
    assert before["axes"]["y"] == {}
    row = before["axes"]["x"]
    assert row["velocity"]["value"] == 0.5
    assert row["acceleration"]["unit"] == "ms ramp"
    assert row["acceleration"]["value"] == 10
    assert not tiger.serial.mutations
    assert apply(model, before, axis="y", velocity=1)["error"]
    changed = apply(model, before, acceleration=75)
    assert changed["error"] is None
    assert changed["axes"]["x"]["acceleration"]["value"] == 75
    assert apply(model, changed, velocity=0.625)["error"] is None
    assert tiger.serial.mutations == ["ACCEL Z=75", "SPEED Z=0.625000"]
    assert apply(model, before, velocity=0.72)["error"]
    assert len(tiger.serial.mutations) == 2


@pytest.mark.parametrize("bad", [0, -5, 0.1, float("inf"), float("nan"), True, "1"])
def test_invalid_ramp_blocks_entire_row_before_write(tiger, bad):
    model = model_for(ASIStage("scope", tiger, configuration()))
    assert apply(model, read(model), velocity=0.6, acceleration=bad)["error"]
    assert tiger.serial.mutations == []


def test_asi_busy_card_reservation_and_partial_support(tiger):
    model = model_for(ASIStage("scope", tiger, configuration()))
    tiger.serial.overrides["ACCEL Z?"] = b":N-1\r\n"
    before = read(model)
    assert "error" in before["axes"]["x"]["acceleration"]
    assert "value" in before["axes"]["x"]["velocity"]
    assert apply(model, before, acceleration=100)["error"]
    tiger.serial.motor_busy.add("Z")
    assert apply(model, before, velocity=1)["error"]
    tiger.serial.motor_busy.clear()
    tiger._scan_sessions["Z"] = NS(capabilities=NS(card_address="2", card_axes=("Z",)))
    assert apply(model, before, velocity=1)["error"]
    assert not tiger.serial.mutations
    tiger._scan_sessions.clear()
    assert apply(model, before, velocity=1)["error"] is None
    tiger.axis_types = {"Z": "p"}
    assert read(model)["axes"]["x"] == {}


def test_velocity_limits_include_asi_resolution_ceiling_and_switch(tiger):
    tiger.serial.overrides["INFO Z"] = (
        b"Axis Name ChZ: Z    Limits Status: U\r"
        b"Run Speed : 1.28625 [S]mm/s vmax_enc*16 : 1029\r\n"
    )
    tiger._max_speeds = [10, 5, 2]
    model = model_for(ASIStage("scope", tiger, configuration()))
    before = read(model)
    field = before["axes"]["x"]["velocity"]
    assert (field["minimum"], field["maximum"]) == (0.00125, 2)
    assert "upper limit" in field["note"]
    assert "load" in apply(model, before, confirmed=False, velocity=1)["error"]
    for value in (0.001, 2.001):
        assert apply(model, before, velocity=value, acceleration=100)["error"]
    assert tiger.serial.mutations == []
    assert not apply(model, before, velocity=1)["error"]


def test_asi_alternate_encoder_scale_and_no_cached_maximum(tiger):
    tiger.serial.overrides["INFO Z"] = (
        b"Run Speed : 1.28638 [S]mm/s vmax_enc*64 : 7475\r\n"
    )
    assert tiger.velocity_limits("Z") == (1.28638 / 7475, None, "")
    assert tiger.serial.commands == ["INFO Z"]


def emulate_asi_speed(tiger, step: float) -> None:
    """Emulate the encoder grid and six-place SPEED response."""

    def quantize(command: str) -> None:
        if command.startswith("SPEED Z="):
            ticks = round(float(command.split("=")[1]) / step)
            tiger.serial.overrides["SPEED Z?"] = f":A Z={ticks * step:.6f}\r\n".encode()

    tiger.serial.on_write = quantize


def test_asi_snaps_velocity_before_writing_and_verifying(tiger) -> None:
    tiger.serial.overrides["INFO Z"] = (
        b"Run Speed : 1.28625 [S]mm/s vmax_enc*16 : 1029\r\n"
    )
    emulate_asi_speed(tiger, 0.00125)
    model = model_for(ASIStage("scope", tiger, configuration()))
    changed = apply(model, read(model), velocity=0.7213)
    assert changed["error"] is None
    assert changed["axes"]["x"]["velocity"]["value"] == 0.72125
    assert tiger.serial.mutations == ["SPEED Z=0.721250"]


def test_asi_uses_encoder_scale_for_rounded_info_and_rechecks_bounds(tiger) -> None:
    tiger.serial.overrides["INFO Z"] = (
        b"Run Speed : 1.28638 [S]mm/s vmax_enc*64 : 7475\r"
        b"Servo Lp Time: 0.50 ms\rEnc Cnts/mm : 181590.40 [C]\r\n"
    )
    emulate_asi_speed(tiger, 0.0001720905950975382)
    device = ASIStage("scope", tiger, configuration())
    model = model_for(device)
    device.stage_configuration["x_velocity_max"] = 1.28636
    before = read(model)
    assert before["axes"]["x"]["velocity"]["minimum"] == 0.000172
    assert apply(model, before, velocity=1.28635, acceleration=20)["error"]
    assert not tiger.serial.mutations
    device.stage_configuration["x_velocity_max"] = 1.5
    assert apply(model, read(model), velocity=1.28635)["error"] is None
    assert tiger.serial.mutations == ["SPEED Z=1.286377"]


@pytest.mark.parametrize(
    "reported,minimum,error",
    [
        (1.285172, 1, None),
        (1.285172, 1.285173, "Minimum"),
        (1.285171, 1, "Controller reported"),
        (1.285861, 1, "Controller reported"),
    ],
)
def test_asi_speed_readback_precision(
    tiger, reported: float, minimum: float, error: str | None
) -> None:
    """The physical Y motor reports 1.285172 at tick 1867 of this scale."""
    tiger.serial.overrides["INFO Z"] = (
        b"Run Speed : 1.28655 [S]mm/s vmax_enc*16 : 1869\r"
        b"Servo Lp Time: 0.50 ms\rEnc Cnts/mm : 181590.40 [C]\r\n"
    )
    device = ASIStage("scope", tiger, configuration())
    device.stage_configuration["x_velocity_min"] = minimum
    model = model_for(device)
    before = read(model)

    def report_speed(command: str) -> None:
        if command.startswith("SPEED Z="):
            tiger.serial.overrides["SPEED Z?"] = f":A Z={reported:.6f}\r\n".encode()

    tiger.serial.on_write = report_speed
    result = apply(model, before, velocity=1.2855)
    assert tiger.serial.mutations == ["SPEED Z=1.285173"]
    assert result["axes"]["x"]["velocity"]["value"] == reported
    if error:
        assert error in result["error"]
    else:
        assert result["error"] is None


def test_asi_speed_readback_must_match_the_encoder_tick(tiger) -> None:
    """Without encoder information, each six-place increment is distinct."""
    tiger.serial.overrides["INFO Z"] = b":N-1\r\n"
    model = model_for(ASIStage("scope", tiger, configuration()))
    before = read(model)
    tiger.serial.overrides["SPEED Z?"] = b":A Z=0.500000\r\n"
    result = apply(model, before, velocity=0.500001)
    assert "Controller reported" in result["error"]


def test_installation_bounds_are_checked_before_any_write_and_after_rounding(tiger):
    device = ASIStage("scope", tiger, configuration())
    device.stage_configuration.update(x_velocity_min=0.25, x_velocity_max=1.0000008)
    model = model_for(device)
    before = read(model)
    field = before["axes"]["x"]["velocity"]
    assert field["minimum"] == 0.25 and field["maximum"] == 1.0000008
    assert not field["warning"]
    for value in (0.249, 1.01, 1.0000007):
        assert apply(model, before, acceleration=60, velocity=value)["error"]
    assert not tiger.serial.mutations
    assert not apply(model, before, velocity=0.25, confirmed=False)["error"]
    device.stage_configuration["x_velocity_max"] = 0.1
    row = read(model)["axes"]["x"]
    assert "error" in row["velocity"]
    assert "value" in row["acceleration"]


def test_velocity_confirmation_checks_acceleration_too(tiger):
    model = model_for(ASIStage("scope", tiger, configuration()))
    before = read(model)

    def change_ramp(command):
        if command.startswith("SPEED Z="):
            tiger.serial.overrides["ACCEL Z?"] = b":Z=85 A\r\n"

    tiger.serial.on_write = change_ramp
    result = apply(model, before, velocity=1)
    assert "also changed acceleration" in result["error"]
    assert result["axes"]["x"]["acceleration"]["value"] == 85


def test_partial_write_error_shows_both_actual_readbacks(tiger):
    model = model_for(ASIStage("scope", tiger, configuration()))
    before = read(model)
    tiger.serial.fail_once["ACCEL Z=60"] = b":N-5\r\n"
    result = apply(model, before, velocity=1, acceleration=60)
    assert result["error"]
    assert result["axes"]["x"]["velocity"]["value"] == 1
    assert result["axes"]["x"]["acceleration"] == before["axes"]["x"]["acceleration"]


def test_failed_confirmation_never_reports_requested_value_as_success(tiger):
    model = model_for(ASIStage("scope", tiger, configuration()))
    tiger.serial.overrides["SPEED Z?"] = b":A Z=0.5\r\n"
    result = apply(model, read(model), velocity=1)
    assert "reported 0.5" in result["error"]
    assert result["axes"]["x"]["velocity"]["value"] == 0.5
    assert tiger.serial.mutations == ["SPEED Z=1.000000"]


def test_idle_required_before_queries_or_writes(tiger):
    model = model_for(ASIStage("scope", tiger, configuration()))
    model.is_acquiring = True
    assert read(model)["error"]
    model.is_acquiring = False
    model.virtual_microscopes = {"other": NS(camera=NS(is_acquiring=True))}
    assert read(model)["error"]
    model.virtual_microscopes.clear()
    model._require_slab_idle.side_effect = RuntimeError("reserved")
    assert read(model)["error"] == "reserved"
    assert not tiger.serial.commands


def test_virtual_values_follow_axes_and_selection_without_real_io():
    stage = SyntheticStage("scope", None, configuration(("x", "theta"), ("X", "T")))
    model = model_for(stage, theta=stage)
    before = read(model)
    assert before["axes"]["theta"]["acceleration"]["unit"] == "°/s²"
    assert not apply(model, before, velocity=1.125)["error"]
    assert not apply(model, before, axis="theta", acceleration=22.5)["error"]
    assert stage.get_speed("x") == 1.125
    assert stage.get_speed("theta") == stage.default_speed
    assert read(model)["axes"]["theta"]["acceleration"]["value"] == 22.5
    assert (
        read(model)["axes"]["x"]["acceleration"] == before["axes"]["x"]["acceleration"]
    )


def test_zaber_converts_to_native_resolution_and_does_not_change_deceleration(
    stage, sdk
):
    settings = sdk.axes[0].settings
    units = stage.controller.units
    units.VELOCITY_MILLIMETRES_PER_SECOND = "v"
    units.ACCELERATION_MILLIMETRES_PER_SECOND_SQUARED = "a"
    live = {"maxspeed": 2.0, "maxspeed.max": 30, "motion.accelonly": 50.0}
    settings.get.side_effect = lambda name, unit=None: live[name]
    settings.set.side_effect = lambda name, v, unit: live.update({name: v})
    settings.has_setting.return_value = True
    settings.convert_to_native_units.side_effect = lambda name, v, unit: v * 10
    settings.convert_from_native_units.side_effect = lambda name, v, unit: v / 10
    stage._servo_profiles.hardware["servo_profile"] = "approved.json"
    model = model_for(stage)
    before = read(model)
    assert "blocks motion" in before["axes"]["x"]["acceleration"]["warning"]
    assert apply(model, before, acceleration=30)["error"]
    assert apply(model, before, velocity=0.001)["error"]
    assert apply(model, before, velocity=3.1)["error"]
    sdk.axes[1].is_busy.return_value = True
    assert apply(model, before, velocity=1)["error"]
    sdk.axes[1].is_busy.return_value = False
    settings.set.assert_not_called()
    assert apply(model, before, confirmed=True, acceleration=30.04)["error"] is None
    settings.set.assert_called_once_with("motion.accelonly", 30, "a")
    assert stage.controller.servo_revision == 1
    assert not apply(model, before, velocity=2.5)["error"]
    settings.set.assert_called_with("maxspeed", 2.5, "v")
    assert stage._servo_profiles.hardware["servo_profile"] == "approved.json"
    stage.controller.slab_owner = object()
    try:
        assert apply(model, before, velocity=1)["error"]
    finally:
        stage.controller.slab_owner = None
    sdk.axes[1].settings.set.assert_not_called()


def test_zaber_older_sdk_rotary_axis_warns_about_combined_ramp(sdk):
    sdk.axes[0].axis_type = 2
    device = test_zaber.start_device(
        "scope", test_zaber.configuration(axes=["theta"], axes_mapping=None), "stage"
    )
    try:
        units = device.controller.units
        units.ANGULAR_VELOCITY_DEGREES_PER_SECOND = "rotary speed"
        units.ANGULAR_ACCELERATION_DEGREES_PER_SECOND_SQUARED = "rotary ramp"
        settings = sdk.axes[0].settings
        del settings.has_setting
        settings.can_convert_native_units.return_value = False
        settings.convert_from_native_units.return_value = 0.001
        settings.get.return_value = 12.5
        row = read(model_for(object(), theta=device))["axes"]["theta"]
        assert row["velocity"]["unit"] == "°/s"
        assert "deceleration" in row["acceleration"]["warning"]
        settings.get.assert_any_call("maxspeed", "rotary speed")
        settings.get.assert_any_call("accel", "rotary ramp")
        settings.set.assert_not_called()
    finally:
        device.close()


def test_zaber_acceleration_edit_keeps_approved_motion_guard_until_restored(servo):
    owner = servo.stage
    settings = servo.sdk.axes[0].settings
    units = owner.controller.units
    units.VELOCITY_MILLIMETRES_PER_SECOND = "v"
    units.ACCELERATION_MILLIMETRES_PER_SECOND_SQUARED = "a"
    original = settings.get.side_effect
    live = {
        "accel": 486769,
        "motion.accelonly": 486769,
        "maxspeed": 10,
        "maxspeed.max": 100,
    }

    def get(name, unit=None):
        return live[name] if name in live else original(name)

    def write(name, value, unit):
        assert name == "motion.accelonly"
        live["accel"] = live[name] = value

    settings.has_setting.return_value = True
    settings.get.side_effect = get
    settings.set.side_effect = write
    settings.convert_to_native_units.side_effect = lambda name, v, unit: v
    settings.convert_from_native_units.side_effect = lambda name, v, unit: v
    test_zaber_servo.approve(servo)
    owner.verify_servo_profile()
    model = model_for(owner)
    changed = apply(model, read(model), confirmed=True, acceleration=450000)
    assert not changed["error"]
    assert owner._servo_profiles.last_verification is None
    with pytest.raises(RuntimeError, match="profile mismatch"):
        owner.verify_servo_profile()
    assert not apply(model, changed, confirmed=True, acceleration=486769)["error"]
    owner.verify_servo_profile()
    assert not servo.writes


def test_pi_uses_supported_gcs_functions_and_physical_mapping():
    device = MagicMock(axes=["4"], funcs=["VEL", "qVEL", "qACC"])
    device.qVEL.side_effect = [{"4": 2}, {"4": 2}, {"4": 1.25}]
    device.IsMoving.return_value = {"4": False}
    model = model_for(
        PIStage(
            "scope",
            dict(pi_tools=Mock(), pi_device=device),
            configuration(mapping=(4,)),
        )
    )
    before = read(model)
    assert list(before["axes"]["x"]) == ["velocity"]
    assert not apply(model, before, velocity=1.25)["error"]
    device.VEL.assert_called_once_with("4", 1.25)
    device.qACC.assert_not_called()


def test_sutter_speed_uses_status_packet_resolution_and_shared_row():
    device = MP285("unused", 9600)
    device.set_absolute_mode = Mock()
    device.set_resolution_and_velocity = Mock(return_value=True)
    device.get_current_position = Mock(return_value=(0, 0, 0))
    device.send_command = Mock(return_value=1)
    device.read_response = Mock(
        side_effect=lambda idx: bytes(28)
        + (0x8000 | device.speed).to_bytes(2, "little")
        + bytes(2)
        + b"\r"
    )
    device.speed = 600
    stage = MP285Stage("scope", device, configuration(("x", "y"), ("x", "y")))
    device.set_resolution_and_velocity.reset_mock()

    def write(value, resolution):
        device.speed = value
        return True

    device.set_resolution_and_velocity.side_effect = write
    model = model_for(stage, y=stage)
    before = read(model)
    assert before["axes"]["y"] == {}
    assert before["axes"]["x"]["velocity"]["value"] == 600
    assert apply(model, before, velocity=2000)["error"]
    assert not apply(model, before, velocity=550)["error"]
    device.set_resolution_and_velocity.assert_called_once_with(550, "high")
    device.send_command.assert_called_with(b"s\r", response_num=33)


def test_sutter_serial_error_releases_next_readback() -> None:
    """A serial exception must not deadlock the final status query."""
    device = MP285("unused", 9600)
    device.serial = Mock(in_waiting=1)
    device.serial.read.side_effect = OSError("Lost acknowledgement")
    with pytest.raises(OSError, match="Lost acknowledgement"):
        device.set_resolution_and_velocity(550, "high")
    assert device.safe_to_write.is_set()
    assert device.top_command_idx == device.last_command_idx

    def status(command: bytes) -> None:
        assert command == b"s\r"
        device.serial.in_waiting = 34

    device.serial.in_waiting = 0
    device.serial.write.side_effect = status
    device.serial.read.side_effect = None
    device.serial.read.return_value = (
        b"\r" + bytes(28) + (0x8000 | 550).to_bytes(2, "little") + bytes(2) + b"\r"
    )
    assert device.get_velocity() == (550, "high")
    assert device.unreceived_bytes == 0


@pytest.mark.parametrize("failure", ["ack", "status", "resolution"])
def test_sutter_partial_write_never_returns_pre_write_speed(failure: str) -> None:
    """The controller may accept a speed even when confirmation fails."""
    device = Mock(is_moving=False, settings_lock=RLock())
    device.get_current_position.return_value = (0, 0, 0)
    stage = MP285Stage("scope", device, configuration(mapping=("x",)))
    device.get_velocity.return_value = (600, "high")
    model = model_for(stage)
    before = read(model)

    def write(speed: int, resolution: str) -> bool:
        assert (speed, resolution) == (550, "high")
        if failure == "status":
            device.get_velocity.side_effect = RuntimeError("Missing status")
        else:
            device.get_velocity.return_value = (
                speed,
                "low" if failure == "resolution" else resolution,
            )
        return failure != "ack"

    device.set_resolution_and_velocity.reset_mock()
    device.set_resolution_and_velocity.side_effect = write
    result = apply(model, before, velocity=550)
    device.set_resolution_and_velocity.assert_called_once_with(550, "high")
    assert result["error"]
    field = result["axes"]["x"]["velocity"]
    if failure == "ack":
        assert "acknowledge" in result["error"]
        assert field["value"] == 550
    else:
        assert "value" not in field
        assert field["error"] == (
            "Missing status" if failure == "status" else "MP-285 resolution changed"
        )


@pytest.mark.parametrize("cls", [KST101Stage, KIM001Stage])
@pytest.mark.parametrize("setting", ["velocity", "acceleration"])
def test_kcube_unverified_cache_cannot_enable_edits(cls: type, setting: str) -> None:
    """Plausible cached values must not enable a write through the DLL."""
    controller = MagicMock()
    controller.KST_GetVelocityParams.return_value = (300, 100)
    controller.KIM_GetDriveOPParameters.return_value = (80, 300, 100)
    stage = cls("scope", controller, configuration(mapping=(1,)))
    model = model_for(stage)
    before = read(model)
    assert before["axes"]["x"] == {}
    result = apply(model, before, **{setting: 125})
    assert "does not support" in result["error"]
    controller.KST_SetVelocityParams.assert_not_called()
    controller.KIM_SetVelocityParams.assert_not_called()


def test_thorlabs_serial_velocity_preserves_acceleration() -> None:
    controller = MagicMock()
    stage = KINESISStage("scope", controller, configuration(mapping=(1,)))
    params = [300, 100]

    def update(**kwargs: int) -> None:
        params[:] = [kwargs["max_velocity"], kwargs["acceleration"]]

    controller.stage.is_moving.return_value = False
    controller.stage.get_velocity_parameters.side_effect = lambda **kw: NS(
        max_velocity=params[0], acceleration=params[1]
    )
    controller.stage.setup_velocity.side_effect = update
    model = model_for(stage)
    before = read(model)
    assert apply(model, before, velocity=2**31)["error"]
    assert not apply(model, before, velocity=125)["error"]
    assert params == [125, 100]
    controller.stage.is_moving.return_value = True
    assert "stop" in apply(model, read(model), acceleration=200)["error"]
    assert params == [125, 100]


def test_conex_rejects_config_state_and_checks_addressed_ack():
    device = MagicMock(comm_lock=RLock())
    config = configuration()
    block = config["configuration"]["microscopes"]["scope"]["stage"]
    block["hardware"] = [block["hardware"]]
    device.CONTROLLER_ADDRESS = 1
    status = "1TS000014"
    model = model_for(ConexStage("scope", device, config))
    state = {"VA": "2.5", "AC": "3"}

    def query(cmd, reply=True):
        if cmd == "TS":
            return status
        if cmd == "TE":
            return "1TE@"
        if reply:
            return "1" + cmd[:2] + state[cmd[:2]]
        state[cmd[:2]] = cmd[2:]

    device.query.side_effect = query
    before = read(model)
    assert apply(model, before, acceleration=5)["error"]
    assert state["AC"] == "3"
    status = "1TS000032"
    assert not apply(model, before, acceleration=5)["error"]
    assert state == {"VA": "2.5", "AC": "5.0"}
