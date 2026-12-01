"""Observe device positions across real stack and channel-preparation methods."""

from __future__ import annotations

from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from navigate.model.features.common_features import (
    ASIZStackAcquisition,
    ZStackAcquisition,
)
from navigate.model.autofocus_reference import AutofocusStageReference
from navigate.model.microscope import Microscope
from navigate.model.model import Model
from navigate.model.stack_acquisition import freeze_relative_stack


class RecordingStage:
    """Complete deterministic moves and retain positions independently of caches."""

    def __init__(self, positions: dict[str, float], events: list) -> None:
        self.actual_positions = dict(positions)
        self.events = events
        self.read_count = 0
        self.reject_next_move = False

    def move_absolute(self, targets: dict, wait_until_done: bool = False) -> bool:
        """Record a completed device operation, optionally rejecting the command."""
        self.events.append(("move", dict(targets), wait_until_done))
        if self.reject_next_move:
            self.reject_next_move = False
            self.events.append(("rejected", dict(targets)))
            return False
        for key, value in targets.items():
            self.actual_positions[key.removesuffix("_abs")] = value
        self.events.append(("settled", dict(self.actual_positions)))
        return True

    def move_axis_absolute(
        self, axis: str, value: float, wait_until_done: bool = False
    ) -> bool:
        """Use the same backend for one-axis and combined moves."""
        return self.move_absolute({f"{axis}_abs": value}, wait_until_done)

    def report_position(self) -> dict:
        """Return backend positions, counting application device readbacks."""
        self.read_count += 1
        return {f"{axis}_pos": value for axis, value in self.actual_positions.items()}

    def stop(self) -> None:
        """Record the existing stop behavior without introducing a return move."""
        self.events.append(("stop",))


class AcquisitionModel(SimpleNamespace):
    """Use production model movement and readback routing with local devices."""

    move_stage = Model.move_stage
    get_stage_position = Model.get_stage_position


def make_acquisition(
    *,
    cycling: str = "per_z",
    offsets: tuple[float, ...] = (0.0, 1.0),
    selected: tuple[int, ...] | None = None,
    focus_start: float = -3.0,
    focus_end: float = 1.0,
    reverse: bool = False,
    alternate_axes: bool = False,
    multiposition: bool = False,
    timepoints: int = 1,
    progress: bool = False,
) -> tuple:
    """Build fresh configuration and real acquisition objects without SDK access."""
    events = []
    z_axis, f_axis = ("theta", "x") if alternate_axes else ("z", "f")
    initial = {"x": 11.0, "y": 12.0, "z": 13.0, "theta": 14.0, "f": 15.0}
    initial["z2"] = initial[z_axis] + 0.25
    stage = RecordingStage(initial, events)
    if selected is None:
        selected = tuple(range(1, len(offsets) + 1))
    channels = {
        f"channel_{i}": {
            "is_selected": i in selected,
            "defocus": value,
            "laser_index": 0,
            "laser_power": 10 + i,
            "camera_exposure_time": 10 + i,
            "filter_wheel_0": i,
        }
        for i, value in enumerate(offsets, 1)
    }
    state = {
        "microscope_name": "scope",
        "image_mode": "z-stack",
        "start_position": 4.0 if reverse else -4.0,
        "end_position": -4.0 if reverse else 4.0,
        "step_size": -2.0 if reverse else 2.0,
        "number_z_steps": 4,
        "start_focus": focus_start,
        "end_focus": focus_end,
        "stack_z_origin": 100.0,
        "stack_focus_origin": 0.0,
        "primary_z_axis": z_axis,
        "primary_f_axis": f_axis,
        "secondary_stack_settings": {"z2": 0.25},
        "timepoints": timepoints,
        "stack_cycling_mode": cycling,
        "is_multiposition": multiposition,
        "channels": channels,
    }
    headers = ["F", "Z", "X", "THETA", "Y", "Z2"]
    rows = [
        [20.0, 200.0, 30.0, 40.0, 50.0, 200.25],
        [23.0, 210.0, 32.0, 44.0, 55.0, 210.25],
    ]
    configuration = {
        "experiment": {
            "MicroscopeState": state,
            "CameraParameters": {"scope": {"sensor_mode": "Normal"}},
            "StageParameters": {"limits": False},
        },
        "configuration": {"microscopes": {"scope": {"stage": {}, "galvo": []}}},
        "multi_positions": [headers, *rows],
    }
    microscope = Microscope("scope", configuration, {}, is_virtual=True)
    microscope.stages = dict.fromkeys(initial, stage)
    microscope.stages_list = [(stage, list(initial))]
    microscope.current_channel = 0
    microscope.camera = SimpleNamespace(
        is_acquiring=False,
        set_exposure_time=Mock(
            side_effect=lambda value: events.append(("exposure_setting", value))
        ),
    )
    microscope.filter_wheel = {
        "filter_wheel_0": SimpleNamespace(
            set_filter=Mock(side_effect=lambda value: events.append(("filter", value)))
        )
    }
    microscope.laser_wavelength = [488]
    microscope.laser = {
        "488": SimpleNamespace(
            device_config={},
            turn_off=Mock(),
            set_power=Mock(side_effect=lambda value: events.append(("power", value))),
        )
    }
    microscope.daq = SimpleNamespace(
        stop_acquisition=Mock(),
        prepare_acquisition=Mock(
            side_effect=lambda key: events.append(("channel", key))
        ),
    )
    microscope.shutter = SimpleNamespace(close_shutter=Mock())
    microscope.get_available_channels()
    microscope.set_stage_position_cache_policy("z-stack")
    model = AcquisitionModel(
        active_microscope=microscope,
        active_microscope_name="scope",
        configuration=configuration,
        virtual_microscopes={},
        logger=Mock(),
        event_queue=Queue(),
        stop_acquisition=False,
        is_data_thread_on=True,
        frame_id=0,
        image_writer=None,
        imaging_mode="z-stack",
        pause_data_thread=Mock(),
        resume_data_thread=Mock(),
        mark_saving_flags=Mock(),
        stack_progress_queue=Queue(1) if progress else None,
        _stack_progress_token=(1, "scope"),
    )
    model.stop_stage = microscope.stop_stage
    return model, state, stage, events


def capture_stack(
    model: AcquisitionModel, *, get_origin: bool = False
) -> tuple[list, ZStackAcquisition]:
    """Record backend positions at the exposure boundary of every frame."""
    feature = ZStackAcquisition(model, get_origin=get_origin)
    state = model.configuration["experiment"]["MicroscopeState"]
    count = sum(c["is_selected"] for c in state["channels"].values())
    positions = (
        len(model.configuration["multi_positions"]) - 1
        if state["is_multiposition"]
        else 1
    )
    frames = state["number_z_steps"] * count * positions
    observations = []
    stage = model.active_microscope.stages[state["primary_f_axis"]]
    for timepoint in range(state["timepoints"]):
        feature.pre_signal_func()
        feature.pre_data_func()
        for frame in range(frames):
            assert feature.signal_func()
            sample = (
                timepoint,
                model.active_microscope.current_channel,
                dict(stage.actual_positions),
            )
            stage.events.append(("exposure", *sample))
            observations.append(sample)
            feature.in_data_func([model.frame_id])
            model.frame_id += 1
            assert feature.signal_end() is (frame == frames - 1)
        assert feature.end_data_func()
    return observations, feature


@pytest.mark.parametrize("cycling", ["per_z", "per_stack"])
def test_channel_focus_at_exposure_matches_hardware_reproducer(cycling: str) -> None:
    """The second channel must physically move by one micron before exposure."""
    model, _, _, _ = make_acquisition(cycling=cycling)
    observations, _ = capture_stack(model)
    expected = (
        [-3, -2, -2, -1, -1, 0, 0, 1]
        if cycling == "per_z"
        else [-3, -2, -1, 0, -2, -1, 0, 1]
    )
    assert [positions["f"] for _, _, positions in observations] == expected


@pytest.mark.parametrize("cycling", ["per_z", "per_stack"])
@pytest.mark.parametrize(
    "settings",
    [
        {"focus_start": 2.0, "focus_end": 2.0},
        {"focus_start": 2.0, "focus_end": -2.0, "reverse": True},
        {"offsets": (99.0, 3.0, -1.5), "selected": (2, 3)},
        {"offsets": (3.0, 3.0, -1.5)},
        {"offsets": (7.0,)},
        {"alternate_axes": True, "offsets": (3.0, -1.5)},
        {"multiposition": True, "timepoints": 2},
        {"alternate_axes": True, "multiposition": True, "timepoints": 2},
    ],
    ids=[
        "constant",
        "reverse-ramp",
        "selected-2-3",
        "three-channels",
        "single",
        "alternate-axis",
        "tiles-timepoints",
        "alternate-tiles-timepoints",
    ],
)
def test_device_positions_and_move_order_follow_channel_geometry(
    cycling: str, settings: dict
) -> None:
    """Validate backend exposure positions and every stack-controlled move."""
    model, state, stage, events = make_acquisition(cycling=cycling, **settings)
    initial = dict(stage.actual_positions)
    observations, _ = capture_stack(model)
    z_axis, f_axis = state["primary_z_axis"], state["primary_f_axis"]
    selected = [
        (int(key.removeprefix("channel_")), channel["defocus"])
        for key, channel in state["channels"].items()
        if channel["is_selected"]
    ]
    if state["is_multiposition"]:
        headers, *rows = model.configuration["multi_positions"]
        references = [
            (row[headers.index(z_axis.upper())], row[headers.index(f_axis.upper())])
            for row in rows
        ]
    else:
        references = [(state["stack_z_origin"], state["stack_focus_origin"])]
    expected = []
    expected_moves = []
    n = state["number_z_steps"]
    for timepoint in range(state["timepoints"]):
        for z_origin, f_origin in references:
            order = (
                [(c, plane) for c in range(len(selected)) for plane in range(n)]
                if cycling == "per_stack"
                else [(c, plane) for plane in range(n) for c in range(len(selected))]
            )
            for c, plane in order:
                channel, defocus = selected[c]
                z = z_origin + state["start_position"] + plane * state["step_size"]
                f = (
                    f_origin
                    + state["start_focus"]
                    + plane * (state["end_focus"] - state["start_focus"]) / n
                    + defocus
                    - selected[0][1]
                )
                expected.append((timepoint, channel, z, f, z + 0.25))
                target = {f"{f_axis}_abs": f}
                if cycling == "per_stack" or c == 0:
                    target.update({f"{z_axis}_abs": z, "z2_abs": z + 0.25})
                expected_moves.append((target, True))
        expected_moves.append(
            (
                {
                    f"{z_axis}_abs": initial[z_axis],
                    f"{f_axis}_abs": initial[f_axis],
                    "z2_abs": initial[z_axis] + 0.25,
                },
                False,
            )
        )
    actual = [
        (timepoint, channel, pos[z_axis], pos[f_axis], pos["z2"])
        for timepoint, channel, pos in observations
    ]
    assert actual == expected
    moves = [
        (event[1], event[2])
        for event in events
        if event[0] == "move" and f"{f_axis}_abs" in event[1]
    ]
    assert moves == expected_moves
    for index, event in enumerate(events):
        if event[0] == "exposure":
            # No channel-preparation operation can intervene after the final
            # blocking move and before the exposure at that backend position.
            assert events[index - 1][0] == "settled"
            assert events[index - 2][0] == "move"
            assert events[index - 2][2] is True
    if f_axis != "f":
        assert not any(e[0] == "move" and set(e[1]) == {"f_abs"} for e in events)


@pytest.mark.parametrize("cycling", ["per_z", "per_stack"])
def test_completion_restores_origin_without_late_channel_reference_move(
    cycling: str,
) -> None:
    """Microscope cleanup must not overwrite the feature's restored focus."""
    model, state, stage, events = make_acquisition(cycling=cycling)
    initial = dict(stage.actual_positions)
    capture_stack(model)
    before = [event for event in events if event[0] == "move"]
    model.active_microscope.end_acquisition()
    assert [event for event in events if event[0] == "move"] == before
    for axis in (state["primary_z_axis"], state["primary_f_axis"]):
        assert stage.actual_positions[axis] == initial[axis]


def test_stop_then_restart_keeps_channel_focus_and_default_preparation() -> None:
    """A stopped stack must neither trigger another frame nor leak a focus mode."""
    model, _, stage, events = make_acquisition()
    feature = ZStackAcquisition(model)
    feature.pre_signal_func()
    assert feature.signal_func()
    feature.signal_end()
    model.stop_acquisition = True
    before = list(events)
    assert feature.signal_func() is False
    assert feature.signal_end() is True
    assert events == before
    model.stop_acquisition = False
    observations, _ = capture_stack(model)
    assert [pos["f"] for _, _, pos in observations] == [-3, -2, -2, -1, -1, 0, 0, 1]
    microscope = model.active_microscope
    microscope.current_channel = 0
    microscope.prepare_next_channel()
    focus = stage.actual_positions["f"]
    microscope.prepare_next_channel()
    assert stage.actual_positions["f"] == focus + 1.0


def test_progress_preserves_backend_motion_and_read_count() -> None:
    """Optional progress reports the exposure target without adding hardware I/O."""
    runs = []
    for progress in (False, True):
        model, _, stage, events = make_acquisition(
            multiposition=True, timepoints=2, progress=progress
        )
        observations, _ = capture_stack(model)
        if progress:
            snapshot = model.stack_progress_queue.get_nowait()
            assert snapshot.completed == snapshot.total == len(observations)
            assert snapshot.focus == observations[-1][2]["f"]
            assert snapshot.z == observations[-1][2]["z"]
        runs.append(
            (observations, [e for e in events if e[0] == "move"], stage.read_count)
        )
    assert runs[0] == runs[1]


def test_rejected_channel_focus_move_fails_before_exposure() -> None:
    """A device rejection cannot silently capture the preceding channel focus."""
    from navigate.model.utils.exceptions import UserVisibleException

    model, _, stage, _ = make_acquisition()
    feature = ZStackAcquisition(model)
    feature.pre_signal_func()
    assert feature.signal_func()
    feature.signal_end()
    stage.reject_next_move = True
    with pytest.raises(UserVisibleException, match="(?i)move|focus|stage"):
        feature.signal_func()
    assert stage.actual_positions["f"] == -3


@pytest.mark.parametrize("cycling", ["per_z", "per_stack"])
@pytest.mark.parametrize(
    "ramp,multiposition", [(False, False), (True, False), (True, True)]
)
def test_relative_stack_applies_offsets_at_each_position_and_timepoint(
    cycling: str, ramp: bool, multiposition: bool
) -> None:
    """Frozen relative references reach the backend through real channel switches."""
    model, state, stage, _ = make_acquisition(
        cycling=cycling, offsets=(3.0, -1.5), multiposition=multiposition, timepoints=2
    )
    state.update(
        stack_position_mode="relative",
        relative_stack_range=8.0,
        relative_focus_ramp=ramp,
        relative_start_focus=-2.0,
        relative_end_focus=2.0,
    )
    references = [(200.0, 20.0), (210.0, 23.0)] if multiposition else [(13.0, 15.0)]
    model._relative_stack_plan = freeze_relative_stack(model)
    # A frozen acquisition must not take new references from edited table rows.
    if multiposition:
        model.configuration["multi_positions"][1][0] = 700.0
    observations, _ = capture_stack(model)
    expected = []
    for timepoint in range(2):
        for z_origin, f_origin in references:
            order = (
                [(channel, plane) for channel in range(2) for plane in range(4)]
                if cycling == "per_stack"
                else [(channel, plane) for plane in range(4) for channel in range(2)]
            )
            for channel, plane in order:
                expected.append(
                    (
                        timepoint,
                        channel + 1,
                        z_origin - 4 + 2 * plane,
                        f_origin + (-2 + plane if ramp else 0) + (0, -4.5)[channel],
                    )
                )
    assert [(t, c, pos["z"], pos["f"]) for t, c, pos in observations] == expected
    assert stage.actual_positions["f"] == 15.0


def test_asi_scan_feature_retains_automatic_channel_focus_preparation() -> None:
    """The generic feature's opt-out must not silently change ASI scan ownership."""
    model, _, stage, _ = make_acquisition(cycling="per_stack")
    feature = ASIZStackAcquisition(model)
    feature.pre_signal_func()
    initial_focus = stage.actual_positions["f"]
    assert model.active_microscope.zero_defocus_focus == initial_focus
    feature.update_channel()
    assert stage.actual_positions["f"] == initial_focus + 1.0


@pytest.mark.parametrize("shared_stage", [False, True])
def test_virtual_channel_preparation_preserves_final_active_stack_target(
    shared_stage: bool,
) -> None:
    """Independent virtual focus remains active; shared stages finish at the target."""
    model, _, stage, _ = make_acquisition()
    virtual_model, _, virtual_stage, _ = make_acquisition()
    virtual = virtual_model.active_microscope
    if shared_stage:
        virtual.stages = model.active_microscope.stages
        virtual.stages_list = model.active_microscope.stages_list
    model.virtual_microscopes["virtual"] = virtual
    feature = ZStackAcquisition(model)
    feature.pre_signal_func()
    assert feature.signal_func()
    assert stage.actual_positions["f"] == -3.0
    assert feature.signal_end() is False
    assert feature.signal_func()
    assert model.active_microscope.current_channel == virtual.current_channel == 2
    assert stage.actual_positions["f"] == -2.0
    if not shared_stage:
        assert virtual_stage.actual_positions["f"] == 16.0


@pytest.mark.parametrize("cycling", ["per_z", "per_stack"])
@pytest.mark.parametrize("origin", ["autofocus", "relative", "saved", "table"])
def test_autofocus_origin_channel_is_normalized_only_for_current_references(
    cycling: str, origin: str
) -> None:
    """CH2 autofocus at 103 must anchor CH1 at 100, without rewriting saved origins."""
    model, state, stage, _ = make_acquisition(
        cycling=cycling,
        offsets=(0.0, 3.0),
        focus_start=-1.0,
        focus_end=3.0,
        multiposition=origin == "table",
        timepoints=2 if origin == "relative" else 1,
    )
    stage.actual_positions["f"] = 103.0
    model.active_microscope.autofocus_stage_reference = AutofocusStageReference(
        "scope", "f", "channel_2", 103.0
    )
    if origin == "relative":
        state.update(
            stack_position_mode="relative",
            relative_stack_range=8.0,
            relative_focus_ramp=True,
            relative_start_focus=-1.0,
            relative_end_focus=3.0,
        )
        model._relative_stack_plan = freeze_relative_stack(model)
        assert model._relative_stack_plan.reference.focus == 100.0
    observations, _ = capture_stack(model, get_origin=origin == "autofocus")
    baselines = (
        [20.0, 23.0] if origin == "table" else [0.0 if origin == "saved" else 100.0]
    )
    expected = []
    for timepoint in range(state["timepoints"]):
        for baseline in baselines:
            order = (
                [(channel, plane) for channel in range(2) for plane in range(4)]
                if cycling == "per_stack"
                else [(channel, plane) for plane in range(4) for channel in range(2)]
            )
            for channel, plane in order:
                expected.append(
                    (timepoint, channel + 1, baseline - 1.0 + plane + 3.0 * channel)
                )
    assert [(t, c, pos["f"]) for t, c, pos in observations] == expected
    assert stage.actual_positions["f"] == 103.0


def test_autofocus_origin_can_come_from_a_deselected_channel() -> None:
    """Calibrated origin provenance remains meaningful after acquisition selection."""
    model, _, stage, _ = make_acquisition(
        offsets=(0.0, 3.0), selected=(1,), focus_start=0.0, focus_end=0.0
    )
    stage.actual_positions["f"] = 103.0
    model.active_microscope.autofocus_stage_reference = AutofocusStageReference(
        "scope", "f", "channel_2", 103.0
    )
    observations, _ = capture_stack(model, get_origin=True)
    assert [(channel, position["f"]) for _, channel, position in observations] == [
        (1, 100.0)
    ] * 4


def test_repeated_relative_acquisitions_preserve_restored_autofocus_origin() -> None:
    """A fresh relative plan after normal return must retain the autofocus channel."""
    model, state, stage, _ = make_acquisition(
        offsets=(0.0, 3.0), focus_start=0.0, focus_end=0.0
    )
    stage.actual_positions["f"] = 103.0
    reference = AutofocusStageReference("scope", "f", "channel_2", 103.0)
    model.active_microscope.autofocus_stage_reference = reference
    state.update(
        stack_position_mode="relative",
        relative_stack_range=8.0,
        relative_focus_ramp=False,
    )
    for _ in range(3):
        model._relative_stack_plan = freeze_relative_stack(model)
        assert model._relative_stack_plan.reference.focus == 100.0
        observations, _ = capture_stack(model)
        assert [position["f"] for _, _, position in observations] == [100.0, 103.0] * 4
        model.active_microscope.end_acquisition()
        assert stage.actual_positions["f"] == 103.0
        assert model.active_microscope.autofocus_stage_reference == reference


def test_multiposition_return_does_not_restore_autofocus_for_old_sample() -> None:
    """Returning Z/F alone cannot transfer autofocus provenance to another XY row."""
    model, _, stage, _ = make_acquisition(multiposition=True)
    stage.actual_positions["f"] = 103.0
    model.active_microscope.autofocus_stage_reference = AutofocusStageReference(
        "scope", "f", "channel_2", 103.0
    )
    capture_stack(model)
    assert stage.actual_positions["f"] == 103.0
    assert stage.actual_positions["x"] == 32.0
    assert model.active_microscope.autofocus_stage_reference is None


def test_large_channel_offset_pauses_at_both_sides_of_plane_wrap() -> None:
    """Long focus moves must pause reads both to channel 2 and back to channel 1."""
    model, _, stage, events = make_acquisition(
        offsets=(0.0, 1500.0), focus_start=0.0, focus_end=0.0
    )
    model.pause_data_thread.side_effect = lambda: events.append(("pause",))
    model.resume_data_thread.side_effect = lambda: events.append(("resume",))
    feature = ZStackAcquisition(model)
    feature.pre_signal_func()
    for expected_focus in (0.0, 1500.0, 0.0):
        events.clear()
        assert feature.signal_func()
        assert stage.actual_positions["f"] == expected_focus
        if feature.current_channel_in_list == 1 or feature.z_position_moved_time > 0:
            assert [event[0] for event in events] == [
                "pause",
                "move",
                "settled",
                "resume",
            ]
        assert feature.signal_end() is False
    assert model.pause_data_thread.call_count == 2
    assert model.resume_data_thread.call_count == 2


@pytest.mark.parametrize("autofocus_origin", [False, True])
def test_failed_final_restore_does_not_complete_or_republish_origin(
    autofocus_origin: bool,
) -> None:
    """A rejected return command must not claim completion or a restored AF origin."""
    from navigate.model.utils.exceptions import UserVisibleException

    model, _, stage, events = make_acquisition(offsets=(0.0, 3.0))
    if autofocus_origin:
        stage.actual_positions["f"] = 103.0
        model.active_microscope.autofocus_stage_reference = AutofocusStageReference(
            "scope", "f", "channel_2", 103.0
        )
    feature = ZStackAcquisition(model, get_origin=autofocus_origin)
    feature.pre_signal_func()
    for frame in range(8):
        assert feature.signal_func()
        if frame < 7:
            assert feature.signal_end() is False
    stage.reject_next_move = True
    with pytest.raises(UserVisibleException, match="(?i)return|restore|stage|focus"):
        feature.signal_end()
    assert model.active_microscope.autofocus_stage_reference is None
    if autofocus_origin:
        assert [event for event in events if event[0] == "move"][-1][2] is True


@pytest.mark.parametrize("stopped_focus", [100.0, 102.75, 103.0])
def test_stop_during_final_restore_does_not_republish_autofocus_origin(
    stopped_focus: float,
) -> None:
    """An idle result after a halt cannot restore the original sample provenance."""
    from navigate.model.autofocus_reference import resolve_autofocus_focus

    model, state, stage, _ = make_acquisition(offsets=(0.0, 3.0))
    stage.actual_positions["f"] = 103.0
    model.active_microscope.autofocus_stage_reference = AutofocusStageReference(
        "scope", "f", "channel_2", 103.0
    )
    feature = ZStackAcquisition(model, get_origin=True)
    feature.pre_signal_func()
    for frame in range(8):
        assert feature.signal_func()
        if frame < 7:
            assert feature.signal_end() is False

    def interrupted_restore(targets: dict, wait_until_done: bool = False) -> bool:
        # ASI's idle wait can return successfully after cleanup halts a move.
        assert wait_until_done
        model.stop_acquisition = True
        stage.actual_positions["f"] = stopped_focus
        return True

    stage.move_absolute = interrupted_restore
    assert feature.signal_end() is True
    assert stage.actual_positions["z"] != feature.restore_z
    assert model.active_microscope.autofocus_stage_reference is None
    assert (
        resolve_autofocus_focus(
            model.active_microscope,
            "f",
            stage.report_position()["f_pos"],
            state["channels"],
        )
        == stopped_focus
    )
