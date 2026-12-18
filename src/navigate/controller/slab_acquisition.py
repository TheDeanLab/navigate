# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Main-thread lifecycle bridge for the separate slab model service."""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)


class SlabCommandBridge:
    """Serialize slab RPCs on the model resource and keep Tk updates on its owner.

    The bridge never opens the image pipe or interprets legacy Z-stack progress.
    Unknown cleanup state retains the acquisition lock until the model explicitly
    confirms that cleanup is safe.
    """

    COMMANDS = frozenset(
        (
            "slab_calibration",
            "slab_reference",
            "slab_preview",
            "slab_acquire",
            "slab_cancel",
            "slab_recover",
            "slab_status",
        )
    )
    TERMINAL = frozenset(("complete", "failed", "cancelled", "recovered"))

    def __init__(self, parent_controller: Any) -> None:
        self.parent = parent_controller
        self.busy = False
        self.recovery_required = False
        self.request_id: str | None = None
        self._sequence = -1
        self._terminal = False
        self._exit_pending = False
        self._menu_states: list[tuple[int, str]] = []
        self.parent.register_event_listener("slab_status", self.handle_status)

    def dispatch(self, command: str, *args: Any) -> Any:
        """Detach command data, then reserve lifecycle state on the Tk thread."""
        if command not in self.COMMANDS:
            raise ValueError("Unknown slab command")
        detached = json.loads(json.dumps(args, allow_nan=False))
        return self.parent._run_on_main_thread(
            self._dispatch, command, detached, wait=True
        )

    def _dispatch(self, command: str, args: list[Any]) -> None:
        if command in (
            "slab_calibration",
            "slab_reference",
            "slab_preview",
            "slab_acquire",
        ):
            if len(args) != 1 or not isinstance(args[0], dict):
                raise ValueError("Slab setup must be a frozen mapping")
            token = args[0].get("request_id")
            if not isinstance(token, str) or not token:
                raise ValueError("Slab setup requires a request ID")
            if self.busy:
                raise RuntimeError("A slab acquisition already owns the model")
            if command in ("slab_acquire", "slab_reference"):
                if self.parent.acquire_bar_controller.is_acquiring:
                    raise RuntimeError(
                        "Stop the current acquisition before preparing a slab"
                    )
                if any(
                    getattr(self.parent, name, 0)
                    for name in (
                        "_camera_settings_pending",
                        "_laser_settings_pending",
                        "_stage_servo_pending",
                        "_stage_home_active",
                    )
                ):
                    raise RuntimeError(
                        "Wait for pending device settings before preparing a slab"
                    )
            if token != self.request_id:
                self._sequence = -1
            self.request_id = token
            self._terminal = False
            if command == "slab_acquire":
                self.busy = True
                self.recovery_required = False
                try:
                    self._set_controls(True)
                    self._image_feedback("start", token)
                except Exception:
                    # No RPC has been queued; a UI error cannot retain ownership.
                    self.busy = False
                    self._set_controls(False)
                    raise
        else:
            if args:
                raise ValueError("Slab cancel and status take no setup arguments")
            token = self.request_id
            if token is None:
                return

        def worker() -> None:
            try:
                result = self.parent.model.run_command(command, *args)
                if not isinstance(result, dict):
                    raise RuntimeError(  # noqa: TRY004 - malformed RPC response
                        "Slab service returned no lifecycle status"
                    )
                self.handle_status(result, response_command=command)
            except Exception as error:  # noqa: BLE001 - preserve unknown RPC outcomes
                self.parent._run_on_main_thread(
                    self._rpc_failed, command, token, str(error) or type(error).__name__
                )

        try:
            self.parent.threads_pool.createThread("model", worker)
        except Exception:
            # No RPC was queued, so acquisition ownership was never transferred.
            if command == "slab_acquire":
                self.busy = False
                self._set_controls(False)
                self._image_feedback(
                    "handle_status",
                    {"request_id": token, "status": "failed", "cleanup_safe": True},
                )
            raise

    def _rpc_failed(self, command: str, token: str | None, error: str) -> None:
        if token != self.request_id or self._terminal:
            return
        safe = not self.busy
        if not safe:
            self.recovery_required = True
        self._forward(
            {
                "request_id": token,
                "operation": command.removeprefix("slab_"),
                "status": "failed",
                "error": error
                + (
                    "; acquisition state is unknown. "
                    "Cancel or check status before continuing."
                    if not safe
                    else ""
                ),
                "cleanup_safe": safe,
                "recovery_required": not safe,
            }
        )

    def handle_status(
        self, payload: dict[str, Any], *, response_command: str | None = None
    ) -> None:
        """Accept model events or RPC returns through the same ordered UI path."""
        detached = json.loads(json.dumps(payload, allow_nan=False))
        self.parent._run_on_main_thread(self._apply_status, detached, response_command)

    def _apply_status(
        self, payload: dict[str, Any], response_command: str | None = None
    ) -> None:
        if payload.get("request_id") != self.request_id or self._terminal:
            return
        sequence = payload.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            self._rpc_failed(
                "slab_status", self.request_id, "Invalid slab event sequence"
            )
            return
        if sequence <= self._sequence:
            return
        if payload.get("status") == "idle":
            if (
                response_command not in ("slab_status", "slab_cancel", "slab_recover")
                or payload.get("cleanup_safe") is not True
                or payload.get("recovery_required") is not False
            ):
                return
            payload = {
                **payload,
                "status": "cancelled",
                "message": "The model confirmed that no slab acquisition is active.",
            }
        if self.busy and payload.get("operation") in (
            "preview",
            "calibration",
            "reference",
        ):
            return
        self._sequence = sequence
        status = payload.get("status")
        if status in self.TERMINAL:
            safe = payload.get("cleanup_safe") is True
            self.recovery_required = not safe
            if safe:
                was_busy = self.busy
                self.busy = False
                self._terminal = True
                if was_busy:
                    self._set_controls(False)
            else:
                self.busy = True
                payload = {
                    **payload,
                    "error": str(payload.get("error") or "Slab stopped")
                    + "; cleanup remains unconfirmed. "
                    "Recovery is required before continuing.",
                }
        elif status in ("cancelling", "recovering"):
            if not self.busy:
                return
        elif status in ("running", "progress"):
            if self.recovery_required:
                return
            if not self.busy:
                # A preview cannot spontaneously become an acquisition owner.
                return
            self.parent.acquire_bar_controller.slab_progress(payload)
        elif status not in ("preview", "calibration"):
            self._rpc_failed(
                "slab_status", self.request_id, "Unknown slab lifecycle status"
            )
            return
        self._forward(payload)
        if self._terminal and self._exit_pending:
            self._exit_pending = False
            self.parent.execute("exit")
        elif self.recovery_required and self._exit_pending:
            self._exit_pending = False
            self._forward(
                {
                    **payload,
                    "error": "Exit was not performed because cleanup remains "
                    "unconfirmed. Resolve the reported recovery condition first.",
                }
            )

    def _forward(self, payload: dict[str, Any]) -> None:
        self._image_feedback("handle_status", payload)
        popup = getattr(self.parent, "continuous_slab_controller", None)
        if popup is not None:
            popup.handle_status(payload)

    def _image_feedback(self, method: str, value: Any) -> None:
        """Optional image observers cannot disrupt acquisition/recovery status."""
        if feedback := getattr(self.parent, "slab_image_feedback", None):
            try:
                getattr(feedback, method)(value)
            except Exception:
                logger.exception("Optional slab image feedback failed")

    def block_legacy(self, command: str) -> bool:
        """Intercept competing actions, and map stop/exit to slab cancellation."""
        if not self.busy:
            return False
        self.parent._run_on_main_thread(self._block_legacy, command, wait=True)
        return True

    def _block_legacy(self, command: str) -> None:
        if command == "exit" and self.recovery_required:
            self._exit_pending = False
            self._forward(
                {
                    "request_id": self.request_id,
                    "status": "failed",
                    "recovery_required": True,
                    "error": "Exit was not performed because cleanup remains unconfirmed. "
                    "Resolve the reported recovery condition first.",
                }
            )
            return
        if command in ("stop_acquire", "stop_stage", "exit"):
            if command == "exit":
                self._exit_pending = True
            self._dispatch("slab_cancel", [])
            return
        self._forward(
            {
                "request_id": self.request_id,
                "status": "progress",
                "message": "A slab acquisition is active. Cancel it before changing "
                "acquisition or hardware settings.",
            }
        )

    def _set_controls(self, active: bool) -> None:
        bar = self.parent.acquire_bar_controller
        if active:
            self._previous_mode = bar.get_mode()
            bar.set_mode("continuous-slab")
            self.parent.set_mode_of_sub("continuous-slab")
            bar.is_acquiring = True
            bar.view.acquire_btn.configure(text="Stop", state="normal")
            bar.view.pull_down.state(["disabled"])
        else:
            self.parent.set_mode_of_sub("stop")
            bar.stop_acquire()
            previous = getattr(self, "_previous_mode", None)
            if previous is not None:
                bar.set_mode(previous)
                self._previous_mode = None
        menubar = getattr(getattr(self.parent, "view", None), "menubar", None)
        if menubar is None:
            return
        if active:
            end = menubar.index("end")
            if not isinstance(end, int):
                return
            self._menu_states = []
            for index in range(end + 1):
                if menubar.type(index) != "cascade":
                    continue
                if menubar.entrycget(index, "label") != "Window":
                    self._menu_states.append((index, menubar.entrycget(index, "state")))
                    menubar.entryconfigure(index, state="disabled")
        else:
            for index, state in self._menu_states:
                menubar.entryconfigure(index, state=state)
            self._menu_states = []
