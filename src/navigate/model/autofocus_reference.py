"""Channel provenance for a stage position established by autofocus."""

from __future__ import annotations

from dataclasses import dataclass
from math import isclose, isfinite
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from navigate.model.microscope import Microscope


@dataclass(frozen=True)
class AutofocusStageReference:
    """A completed stage-autofocus move and the channel that supplied it.

    The microscope discards this provenance whenever a later stage move is
    attempted. Channel defocus is deliberately resolved at use time, after any
    autofocus calibration results have updated the channel settings.
    """

    microscope_name: str
    axis: str
    channel: str
    position: float


def record_autofocus_calibration(
    microscope: Microscope,
    reference: AutofocusStageReference,
    action: str | None,
    channels: Any,
) -> bool:
    """Apply calibrated offsets before a subsequent feature can snapshot them.

    Parameters
    ----------
    microscope : Microscope
        Microscope whose stage supplied the result.
    reference : AutofocusStageReference
        Successfully completed autofocus result for this channel.
    action : str or None
        ``capture_reference`` or ``populate_defocus`` calibration operation.
    channels : mapping
        Current configured channel settings.

    Returns
    -------
    bool
        Whether calibration offsets were applied on the model worker. Completion
        events use this flag to notify the GUI without applying offsets again.
    """
    if action == "capture_reference":
        offset = float(channels[reference.channel].get("defocus", 0.0))
        offsets = {
            key: float(channel.get("defocus", 0.0)) - offset
            for key, channel in channels.items()
        }
        if not all(map(isfinite, offsets.values())):
            raise ValueError("Autofocus calibration requires finite channel defocus")
        for key, defocus in offsets.items():
            channels[key]["defocus"] = defocus
        microscope._autofocus_calibration_reference = reference
    elif action == "populate_defocus":
        previous = getattr(microscope, "_autofocus_calibration_reference", None)
        if (
            not isinstance(previous, AutofocusStageReference)
            or previous.microscope_name != reference.microscope_name
            or previous.axis != reference.axis
        ):
            raise ValueError(
                "Capture an autofocus reference on this microscope and axis "
                "before populating defocus"
            )
        channels[reference.channel]["defocus"] = (
            0.0
            if reference.channel == previous.channel
            else reference.position - previous.position
        )
    else:
        return False
    return True


def resolve_autofocus_focus(
    microscope: Microscope,
    axis: str,
    current_focus: float,
    channels: Any,
) -> float:
    """Express a current autofocus origin in the first selected channel's frame.

    Parameters
    ----------
    microscope : Microscope
        Active microscope, with any unconsumed stage-autofocus provenance.
    axis : str
        Axis assigned to the focus role of this stack.
    current_focus : float
        Current position supplied by the acquisition's normal stage readback.
    channels : mapping
        Current channel settings, including selection and calibrated defocus.

    Returns
    -------
    float
        Origin for the first selected channel. An origin without matching
        autofocus provenance is returned unchanged.

    Notes
    -----
    Call only for origins explicitly derived from the current stage position;
    saved absolute endpoints and position-table rows already have their own
    coordinate convention. The half-micron comparison permits stage readback
    quantization while rejecting a visibly different physical position. No
    hardware query or motion is performed here.
    """
    reference = getattr(microscope, "autofocus_stage_reference", None)
    if not isinstance(reference, AutofocusStageReference):
        return current_focus
    if (
        reference.microscope_name != microscope.microscope_name
        or reference.axis != axis
        or not isclose(current_focus, reference.position, rel_tol=0, abs_tol=0.5)
    ):
        return current_focus
    first_channel = next(
        (channel for channel in channels.values() if channel["is_selected"]), None
    )
    if first_channel is None:
        return current_focus
    if reference.channel not in channels:
        raise ValueError("The autofocus origin channel is no longer configured")
    first_defocus = float(first_channel.get("defocus", 0.0))
    autofocus_defocus = float(channels[reference.channel].get("defocus", 0.0))
    if not all(map(isfinite, (first_defocus, autofocus_defocus, current_focus))):
        raise ValueError("Autofocus stack references and defocus must be finite")
    return current_focus + first_defocus - autofocus_defocus
