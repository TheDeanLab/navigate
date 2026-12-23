# Copyright (c) 2021-2026  The University of Texas Southwestern Medical Center.
# All rights reserved.
# Redistribution and use in source and binary forms, with or without
# modification, are permitted for academic and research use only (subject to the
# limitations in the disclaimer below) provided that the following conditions are met:

#      * Redistributions of source code must retain the above copyright notice,
#      this list of conditions and the following disclaimer.

#      * Redistributions in binary form must reproduce the above copyright
#      notice, this list of conditions and the following disclaimer in the
#      documentation and/or other materials provided with the distribution.

#      * Neither the name of the copyright holders nor the names of its
#      contributors may be used to endorse or promote products derived from this
#      software without specific prior written permission.

# NO EXPRESS OR IMPLIED LICENSES TO ANY PARTY'S PATENT RIGHTS ARE GRANTED BY
# THIS LICENSE. THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND
# CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A
# PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR
# CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL,
# EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
# PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR
# BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER
# IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.


# Standard Imports
import math
import re
import logging
from collections.abc import Iterator
from functools import wraps
from multiprocessing.managers import ListProxy
from threading import Lock, RLock
import traceback
import time
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Optional,
    TypeVar,
    cast,
)
import gc
import weakref

# Third Party Imports
import nidaqmx
import nidaqmx.constants
import nidaqmx.task
from nidaqmx.system import System
import numpy as np

# Local Imports
from navigate.model.devices.daq.base import DAQBase
from navigate.config.configuration_schema import SettingSpec
from navigate.tools.waveform_template_funcs import get_waveform_template_parameters
from navigate.tools.decorators import log_initialization

if TYPE_CHECKING:
    from navigate.model.devices.daq.ni_native_raster import (
        NativeEncoderProgram,
        NINativeRasterExecutor,
    )
    from navigate.model.devices.daq.cyclic_program import CyclicProgram
    from navigate.model.devices.daq.encoder_program import EncoderProgram
    from navigate.model.devices.daq.ni_cyclic import NICyclicExecutor
    from navigate.model.devices.daq.ni_encoder import NIEncoderExecutor
    from navigate.model.devices.daq.ni_pair import PairProgram, NIPairExecutor

# Logger Setup
p = __name__.split(".")[1]
logger = logging.getLogger(p)

_static_ownership_lock = RLock()
_legacy_global_calls = 0
_legacy_release_uncertain = False
_encoder_reservations: "dict[object, NIDAQ]" = {}
_daq_instances: "weakref.WeakSet[NIDAQ]" = weakref.WeakSet()
_LegacyCallable = TypeVar("_LegacyCallable", bound=Callable[..., Any])
_SweepExecutor = TypeVar(
    "_SweepExecutor", bound="NIEncoderExecutor | NICyclicExecutor | NIPairExecutor"
)


def _legacy_static_operation(
    operation: _LegacyCallable,
) -> _LegacyCallable:
    """Keep class-call-compatible legacy helpers outside owned sweep sessions."""

    @wraps(operation)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        global _legacy_global_calls, _legacy_release_uncertain
        with _static_ownership_lock:
            if _encoder_reservations:
                raise RuntimeError(
                    "An encoder sweep or cyclic sweep owns the NI DAQ resources"
                )
            _legacy_global_calls += 1
        try:
            return operation(*args, **kwargs)
        except BaseException:
            if operation.__name__ == "wait_for_external_trigger":
                with _static_ownership_lock:
                    _legacy_release_uncertain = True
            raise
        finally:
            with _static_ownership_lock:
                _legacy_global_calls -= 1

    return cast(_LegacyCallable, guarded)


def _legacy_operation(operation: _LegacyCallable) -> _LegacyCallable:
    """Reserve an existing legacy operation without serializing normal callers."""

    @wraps(operation)
    def guarded(self: "NIDAQ", *args: Any, **kwargs: Any) -> Any:
        global _legacy_global_calls
        with self._encoder_ownership_lock:
            if self._encoder_owner is not None:
                raise RuntimeError(
                    "An encoder sweep or cyclic sweep owns this shared NI DAQ"
                )
            self._track_legacy_tasks()
            with _static_ownership_lock:
                if _encoder_reservations:
                    raise RuntimeError(
                        "An encoder sweep or cyclic sweep owns the NI DAQ resources"
                    )
                _legacy_global_calls += 1
            self._legacy_operations += 1
        try:
            return operation(self, *args, **kwargs)
        finally:
            with self._encoder_ownership_lock:
                try:
                    self._track_legacy_tasks()
                finally:
                    self._legacy_operations -= 1
                    with _static_ownership_lock:
                        _legacy_global_calls -= 1

    return cast(_LegacyCallable, guarded)


@log_initialization
class NIDAQ(DAQBase):
    """NIDAQ class for Control of NI Data Acquisition Cards."""

    configuration_schema = {
        "trigger_source": SettingSpec(
            str,
            default="/PXI6259/PFI0",
            label="Trigger Source",
            help_text="DAQ input line used as the external trigger source.",
            required=True,
        ),
        "master_trigger_out_line": SettingSpec(
            str,
            default="PXI6259/port0/line1",
            label="Master Trigger Out",
            help_text="Digital output line used for the master trigger.",
            required=True,
        ),
        "camera_trigger_out_line": SettingSpec(
            str,
            default="/PXI6259/ctr0",
            label="Camera Trigger Out",
            help_text="Counter or digital output line used to trigger the camera.",
            required=True,
        ),
        "laser_port_switcher": SettingSpec(
            str,
            default="",
            label="Laser Port Switcher",
            help_text="Digital output line used to switch laser ports.",
            required=False,
        ),
        "laser_switch_state": SettingSpec(
            bool,
            default=False,
            label="Laser Switch State",
            help_text="Default state of the digital laser switch output.",
            required=False,
        ),
        "trigger_reset_count": SettingSpec(
            int,
            default=0,
            label="Trigger Reset Count",
            help_text=(
                "Number of triggers before resetting an unstable DAQ system. "
                "Set to 0 to disable automatic resets."
            ),
            minimum=0,
            maximum=1000000,
            step=1,
            required=False,
        ),
    }

    def __init__(self, configuration: dict[str, Any]) -> None:
        """Initialize NIDAQ class.

        Parameters
        ----------
        configuration : Dict[str, Any]
            Configuration dictionary.
        """
        super().__init__(configuration)

        #: dict: Configuration dictionary.
        self.configuration = configuration

        #: obj: NI DAQmx task for camera trigger
        self.camera_trigger_task = None
        #: str or None: Digital camera line requiring an explicit low on release.
        self._digital_camera_line: str | None = None
        #: float: Bounded completion timeout for a finite digital camera waveform.
        self._digital_camera_timeout = 5.0

        #: obj: NI DAQmx task for master trigger
        self.master_trigger_task = None

        #: obj: NI DAQmx task for laser switching
        self.laser_switching_task = None

        #: str: Trigger mode. Self-trigger or external-trigger.
        self.trigger_mode = "self-trigger"  # self-trigger, external-trigger

        #: str: NI DAQmx port for laser switching
        self.external_trigger = None

        # keep track of analog outputs and their waveforms
        #: dict: Analog outputs.
        self.analog_outputs = {}

        #: dict: NI DAQmx tasks for analog output.
        self.analog_output_tasks = {}

        #: float: Number of samples.
        self.n_sample = None

        #: str: Current channel key.
        self.current_channel_key = ""

        #: bool: Flag for updating analog task.
        self.is_updating_analog_task = False

        #: bool: Flag for waiting to run.
        self.wait_to_run_lock = Lock()

        #: int: trigger count
        self.trigger_count = 0

        #: int: trigger reset count
        self.trigger_reset_count = self._get_trigger_reset_count(self.microscope_name)

        #: RLock: Short ownership bookkeeping only; never held during legacy I/O.
        # All instance and process ownership bookkeeping shares one short gate.
        # Legacy I/O runs outside it; cross-instance sweeps cannot invert locks.
        self._encoder_ownership_lock = _static_ownership_lock
        #: object or None: Exclusive opt-in executor reservation shared by microscopes.
        self._encoder_owner = None
        #: NIEncoderExecutor or NICyclicExecutor or None: Retained until safe cleanup.
        self._sweep_executor: (
            "NIEncoderExecutor | NICyclicExecutor | NIPairExecutor | None"
        ) = None  # noqa: UP037
        self._sweep_mode: Optional[str] = None
        self._legacy_operations = 0
        self._legacy_task_refs: dict[int, weakref.ReferenceType[Any]] = {}
        self._legacy_closed_refs: dict[int, weakref.ReferenceType[Any]] = {}
        self._legacy_uncertain = False
        with _static_ownership_lock:
            _daq_instances.add(self)

    def _mark_legacy_release_uncertain(self) -> None:
        """Permanently withhold release proof after a failed or unobserved clear."""
        global _legacy_release_uncertain
        self._legacy_uncertain = True
        with _static_ownership_lock:
            _legacy_release_uncertain = True

    def _track_legacy_tasks(self) -> None:
        """Remember uncertain task lifetime without extending native task ownership."""
        for identity, reference in tuple(self._legacy_closed_refs.items()):
            if reference() is None:
                del self._legacy_closed_refs[identity]
        for identity, reference in tuple(self._legacy_task_refs.items()):
            if reference() is None:
                self._mark_legacy_release_uncertain()
                del self._legacy_task_refs[identity]
        tasks = [
            getattr(self, "camera_trigger_task", None),
            getattr(self, "master_trigger_task", None),
            *getattr(self, "analog_output_tasks", {}).values(),
        ]
        for task in tasks:
            if task is None:
                continue
            identity = id(task)
            known = self._legacy_closed_refs.get(identity)
            if known is not None and known() is task:
                continue
            try:
                self._legacy_task_refs[identity] = weakref.ref(task)
            except TypeError:
                # Unknown third-party task wrappers cannot establish release.
                self._mark_legacy_release_uncertain()

    def _close_legacy_task(self, task: Any) -> None:
        """Record successful clears, permanently latching any failed close.

        NI clears the Python task handle even when native clear raises. A later
        close can therefore return successfully without retrying native release.
        Such a no-op can never restore the sweep factories' ownership proof.
        """
        try:
            task.close()
        except BaseException:
            self._mark_legacy_release_uncertain()
            raise
        if not hasattr(self, "_encoder_ownership_lock"):
            return
        with self._encoder_ownership_lock:
            identity = id(task)
            self._legacy_task_refs.pop(identity, None)
            try:
                # Prune dead closed refs lazily; GC callbacks must not take locks.
                self._legacy_closed_refs[identity] = weakref.ref(task)
            except TypeError:
                self._mark_legacy_release_uncertain()

    def _configured_ni_outputs(self) -> Iterator[tuple[str, str]]:
        """Yield independent configured output owners across every microscope."""

        def walk(node: Any, location: str) -> Iterator[tuple[str, str]]:
            if hasattr(node, "items"):
                kind = str(node.get("type", "")).lower()
                if kind == "ni" or kind.startswith("ni."):
                    for key in ("channel", "channels", "axes_channels", "axes_mapping"):
                        value = node.get(key)
                        if isinstance(value, str):
                            yield value, f"{location}.{key}"
                        elif value is not None:
                            channels = (
                                value.values() if hasattr(value, "values") else value
                            )
                            for channel in channels:
                                if isinstance(channel, str):
                                    yield channel, f"{location}.{key}"
                for key, value in node.items():
                    yield from walk(value, f"{location}.{key}")
            elif isinstance(node, (list, tuple, ListProxy)):
                for index, value in enumerate(node):
                    yield from walk(value, f"{location}[{index}]")

        for name, microscope in self.configuration["configuration"][
            "microscopes"
        ].items():
            for category, definition in microscope.items():
                if category != "daq":
                    yield from walk(definition, f"{name}.{category}")
            switch = microscope.get("daq", {}).get("laser_port_switcher")
            if isinstance(switch, str) and switch.strip():
                yield switch, f"{name}.daq.laser_port_switcher"

    def _check_sweep_resources(
        self, program: "EncoderProgram | CyclicProgram | PairProgram"
    ) -> None:
        """Require dedicated devices for every declared sweep resource.

        A line name can alias a PFI terminal, and separate channels can share a
        timing engine. This inert factory therefore excludes an entire device
        when any independent configured NI output owns it. Device-model-specific
        terminal checks occur later in the executor's explicit discovery.
        """
        from navigate.model.devices.daq.encoder_program import canonical_resource

        requested_devices = {
            canonical_resource(resource).partition("/")[0]
            for resource in program.resources
        }
        for specification, owner in self._configured_ni_outputs():
            for resource in specification.split(","):
                if not resource.strip():
                    continue
                device = canonical_resource(resource.strip()).partition("/")[0]
                if device in requested_devices:
                    raise RuntimeError(
                        f"Sweep resource conflicts with independent NI output "
                        f"{owner}: {resource.strip()}. Device handoff is not qualified."
                    )

    def create_pair_sweep(self, program: "PairProgram") -> "NIPairExecutor":
        """Reserve all three NI boards using the ordinary exclusive slab lease."""
        from navigate.model.devices.daq.ni_pair import NIPairExecutor, PairProgram

        if not isinstance(program, PairProgram):
            raise TypeError("Expected a commissioned camera pair program")
        return self._create_owned_sweep(
            program, NIPairExecutor, driver=None, mode="pair"
        )

    def preflight_slab_program(self, program: "EncoderProgram | PairProgram") -> dict:
        """Check resource conflicts and device capabilities without claiming tasks."""
        from navigate.model.devices.daq.ni_encoder import NIEncoderExecutor
        from navigate.model.devices.daq.ni_native_raster import (
            NativeEncoderProgram,
            NINativeRasterExecutor,
        )

        with _static_ownership_lock:
            if (
                _encoder_reservations
                or _legacy_global_calls
                or _legacy_release_uncertain
            ):
                raise RuntimeError("NI resources are active or require recovery")
            for daq in (*tuple(_daq_instances), self):
                daq._track_legacy_tasks()
                if (
                    daq._legacy_uncertain
                    or daq._legacy_task_refs
                    or daq.is_updating_analog_task
                ):
                    raise RuntimeError("Legacy NI task release has not been confirmed")
                daq._check_sweep_resources(program)
            from navigate.model.devices.daq.ni_pair import PairProgram

            if isinstance(program, PairProgram):
                return {"pair_resources": program.resources}
            kind = (
                NINativeRasterExecutor
                if isinstance(program, NativeEncoderProgram)
                else NIEncoderExecutor
            )
            return kind(program).validate_hardware()

    def get_slab_device_inventory(self) -> list[dict[str, Any]]:
        """Read NI identities without creating tasks or resetting devices."""
        return [
            {
                "name": d.name,
                "product_type": d.product_type,
                "serial_number": d.serial_num,
                "is_simulated": d.is_simulated,
            }
            for d in System.local().devices
        ]

    def create_encoder_sweep(
        self, program: "EncoderProgram", *, driver: Any = None
    ) -> "NIEncoderExecutor":
        """Reserve an opt-in executor without creating or reconfiguring NI tasks.

        Parameters
        ----------
        program : EncoderProgram
            Frozen dedicated-resource waveform program. Independent configured
            laser, shutter, galvo, focus, and stage outputs cannot share any
            waveform, counter, or inhibit device, even on different channels.
            Their production handoff is not yet qualified.
        driver : object, optional
            Explicit driver injection for emulation or a qualified NI adapter.

        Returns
        -------
        NIEncoderExecutor
            Inert executor owning this shared DAQ until fully safe cleanup. Failed
            cleanup retains the reservation for a retry. Existing legacy task
            references and microscope-specific settings remain untouched. Use
            :attr:`active_encoder_sweep` to retrieve a pending cleanup session.
        """
        from navigate.model.devices.daq.encoder_program import EncoderProgram
        from navigate.model.devices.daq.ni_encoder import NIEncoderExecutor

        if not isinstance(program, EncoderProgram):
            raise TypeError("program must be an EncoderProgram")
        return self._create_owned_sweep(
            program, NIEncoderExecutor, driver=driver, mode="encoder"
        )

    def create_native_encoder_sweep(
        self, program: "NativeEncoderProgram", *, driver: Any = None
    ) -> "NINativeRasterExecutor":
        """Reserve the waveform and hardware row receiver as one shared owner."""
        from navigate.model.devices.daq.ni_native_raster import (
            NativeEncoderProgram,
            NINativeRasterExecutor,
        )

        if not isinstance(program, NativeEncoderProgram):
            raise TypeError("Native acquisition requires declared receiver resources")
        return self._create_owned_sweep(
            program, NINativeRasterExecutor, driver=driver, mode="encoder"
        )

    def create_cyclic_sweep(
        self, program: "CyclicProgram", *, driver: Any = None
    ) -> "NICyclicExecutor":
        """Reserve an inert cyclic executor using the shared NI ownership gate.

        Parameters
        ----------
        program : CyclicProgram
            Validated finite cyclic program. Every device named by its resources,
            including monitor, timebase, arm, and inhibit terminals, must have no
            independently configured NI output owner.
        driver : object, optional
            Explicit driver injection for emulation or a qualified NI adapter.

        Returns
        -------
        NICyclicExecutor
            Retained executor sharing the encoder factory's exclusive process
            reservation and sticky failed-clear checks. Retrieve unresolved
            cleanup through :attr:`active_sweep` or :attr:`active_cyclic_sweep`.
        """
        from navigate.model.devices.daq.cyclic_program import CyclicProgram
        from navigate.model.devices.daq.ni_cyclic import NICyclicExecutor

        if not isinstance(program, CyclicProgram):
            raise TypeError("program must be a CyclicProgram")
        return self._create_owned_sweep(
            program, NICyclicExecutor, driver=driver, mode="cyclic"
        )

    def _create_owned_sweep(
        self,
        program: "EncoderProgram | CyclicProgram | PairProgram",
        executor_factory: Callable[..., _SweepExecutor],
        *,
        driver: Any,
        mode: str,
    ) -> _SweepExecutor:
        """Reserve once for either inert executor; release only on its confirmation."""
        with self._encoder_ownership_lock:
            if self._encoder_owner is not None or self._legacy_operations:
                raise RuntimeError("The shared NI DAQ already has an active owner")
            self._track_legacy_tasks()
            if (
                self._legacy_uncertain
                or self._legacy_task_refs
                or self.is_updating_analog_task
            ):
                raise RuntimeError("Legacy NI task release has not been confirmed")
            self._check_sweep_resources(program)
            token = object()
            with _static_ownership_lock:
                if _encoder_reservations:
                    raise RuntimeError("The NI DAQ process already has an active owner")
                if _legacy_global_calls or _legacy_release_uncertain:
                    raise RuntimeError(
                        "A legacy NI operation is active or its release is unconfirmed"
                    )
                # No legacy operation can begin while this gate is held. Check
                # manually constructed instances too: reset() is device-wide,
                # and completed legacy operations can leave open tasks behind.
                for daq in tuple(_daq_instances):
                    daq._track_legacy_tasks()
                    if (
                        daq._legacy_uncertain
                        or daq._legacy_task_refs
                        or daq.is_updating_analog_task
                    ):
                        raise RuntimeError(
                            "Legacy NI task release has not been confirmed"
                        )
                    daq._check_sweep_resources(program)
                _encoder_reservations[token] = self
            self._encoder_owner = token
            self._sweep_mode = mode

        def release_owner() -> None:
            with self._encoder_ownership_lock:
                if self._encoder_owner is token:
                    self._encoder_owner = None
                    self._sweep_executor = None
                    self._sweep_mode = None
                    with _static_ownership_lock:
                        _encoder_reservations.pop(token, None)

        try:
            executor = executor_factory(
                program, driver=driver, release_owner=release_owner
            )
            with self._encoder_ownership_lock:
                if self._encoder_owner is token:
                    self._sweep_executor = executor
            return executor
        except BaseException:
            release_owner()
            raise

    @property
    def active_sweep(
        self,
    ) -> "NIEncoderExecutor | NICyclicExecutor | NIPairExecutor | None":
        """Return either retained executor, including unresolved cleanup sessions."""
        with self._encoder_ownership_lock:
            return self._sweep_executor

    @property
    def active_encoder_sweep(self) -> "NIEncoderExecutor | None":
        """Return the owned encoder executor, or None when cyclic owns the DAQ."""
        with self._encoder_ownership_lock:
            return (
                cast("NIEncoderExecutor", self._sweep_executor)
                if self._sweep_mode == "encoder"
                else None
            )

    @property
    def active_cyclic_sweep(self) -> "NICyclicExecutor | None":
        """Return the owned cyclic executor, or None when encoder owns the DAQ."""
        with self._encoder_ownership_lock:
            return (
                cast("NICyclicExecutor", self._sweep_executor)
                if self._sweep_mode == "cyclic"
                else None
            )

    def __str__(self) -> str:
        """String representation of the class."""
        return "NIDAQ"

    @_legacy_operation
    def calculate_all_waveforms(
        self,
        microscope_name: str,
        exposure_times: dict[str, float],
        sweep_times: dict[str, float],
    ) -> dict[str, Any]:
        """Preserve legacy waveform generation outside an owned sweep."""
        return super().calculate_all_waveforms(
            microscope_name, exposure_times, sweep_times
        )

    @staticmethod
    def _normalize_trigger_reset_count(value: Any) -> Optional[int]:
        """Return a positive DAQ reset count, or None when disabled."""
        if isinstance(value, bool):
            return None

        if isinstance(value, int):
            trigger_reset_count = value
        elif isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                return None
            trigger_reset_count = int(value)
        elif isinstance(value, str):
            try:
                trigger_reset_count = int(value.strip())
            except ValueError:
                return None
        else:
            return None

        if trigger_reset_count <= 0:
            return None
        return trigger_reset_count

    def _get_trigger_reset_count(self, microscope_name: str) -> Optional[int]:
        """Return the DAQ reset count for the microscope."""
        value = self.configuration["configuration"]["microscopes"][microscope_name][
            "daq"
        ].get("trigger_reset_count", None)
        return self._normalize_trigger_reset_count(value)

    def __del__(self) -> None:
        """Destructor."""
        if getattr(self, "_digital_camera_line", None) is not None:
            try:
                self._stop_digital_acquisition()
            except Exception:
                logger.exception("Error releasing digital camera output")
        tasks = [
            getattr(self, "camera_trigger_task", None),
            getattr(self, "master_trigger_task", None),
            getattr(self, "laser_switching_task", None),
            *getattr(self, "analog_output_tasks", {}).values(),
        ]
        for task in tasks:
            if not task:
                continue
            known = getattr(self, "_legacy_closed_refs", {}).get(id(task))
            if known is not None and known() is task:
                continue
            try:
                task.stop()
                self._close_legacy_task(task)
            except Exception:
                self._mark_legacy_release_uncertain()
                logger.exception(f"Error stopping task: {traceback.format_exc()}")

    @_legacy_operation
    def set_external_trigger(self, external_trigger=None) -> None:
        """Set trigger mode.

        Parameters
        ----------
        external_trigger : nidaqmx.Task
            Task for external triggering
        """
        self.trigger_mode = (
            "self-trigger" if external_trigger is None else "external-trigger"
        )
        self.external_trigger = external_trigger

        # change trigger mode during acquisition in a feature
        if self.trigger_mode == "self-trigger":
            self.create_master_trigger_task()
            trigger_source = self.configuration["configuration"]["microscopes"][
                self.microscope_name
            ]["daq"]["trigger_source"]

            # set camera task trigger source
            try:
                self.camera_trigger_task.stop()
            except Exception:
                logger.debug(
                    f"Error switching the camera trigger source: "
                    f"{traceback.format_exc()}"
                )
            self.camera_trigger_task.triggers.start_trigger.cfg_dig_edge_start_trig(
                trigger_source
            )
            self.camera_trigger_task.triggers.start_trigger.retriggerable = False
            # set analog task trigger source
            for board_name in self.analog_output_tasks.keys():
                try:
                    self.analog_output_tasks[board_name].stop()
                except Exception:
                    logger.debug(
                        f"Error stopping analog output tasks: {traceback.format_exc()}"
                    )
                self.analog_output_tasks[
                    board_name
                ].triggers.start_trigger.cfg_dig_edge_start_trig(trigger_source)
                try:
                    self.analog_output_tasks[board_name].register_done_event(None)
                except Exception:
                    logger.debug(
                        f"Error Registering Done Event: {traceback.format_exc()}"
                    )
        else:
            # close master trigger task
            if self.master_trigger_task:
                try:
                    self.master_trigger_task.stop()
                    self._close_legacy_task(self.master_trigger_task)
                except Exception:
                    logger.debug(
                        f"Error stopping master trigger task: {traceback.format_exc()}"
                    )
            self.master_trigger_task = None
            # camera task trigger source
            self.camera_trigger_task.triggers.start_trigger.cfg_dig_edge_start_trig(
                self.external_trigger
            )

            # change camera task to so that it can be triggered again.
            self.camera_trigger_task.triggers.start_trigger.retriggerable = False

            # add callback function to analog tasks
            for board_name in self.analog_output_tasks.keys():
                task = self.analog_output_tasks[board_name]
                task.triggers.start_trigger.cfg_dig_edge_start_trig(
                    self.external_trigger
                )
                task.register_done_event(None)
                task.register_done_event(self.restart_analog_task_callback_func(task))

    @staticmethod
    @_legacy_static_operation
    def wait_for_external_trigger(
        trigger_channel: str, wait_internal=0.001, timeout=-1
    ) -> bool:
        """Wait for a digital external trigger.

        Parameters
        ----------
        trigger_channel : str
            The name of the DAQ PFI digital input.
        wait_internal : float
            The internal waiting time to check the trigger
        timeout : float
            Continue on anyway if timeout is reached. timeout < 0 will
            run forever.

        Returns
        -------
            result : bool
                True for the trigger, False for no trigger.
        """
        if not trigger_channel:
            logger.info(
                "No external trigger channel is specified! Return from waiting!"
            )
            return False
        # Create a digital input task and wait until either a trigger is detected,
        # or the timeout is exceeded. If timeout < 0, wait forever...
        external_trigger_task = nidaqmx.Task()
        external_trigger_task.di_channels.add_di_chan(trigger_channel)

        total_wait_time = 0.0
        result = True

        while not external_trigger_task.read():
            time.sleep(wait_internal)
            total_wait_time += wait_internal

            if 0 < timeout <= total_wait_time:
                result = False
                break

        # Close the task
        external_trigger_task.stop()
        external_trigger_task.close()
        return result

    @staticmethod
    def restart_analog_task_callback_func(task: nidaqmx.Task) -> callable:
        """Restart analog task callback function.

        Parameters
        ----------
        task : nidaqmx.Task
            Analog output task.

        Returns
        -------
        callback_func : function
            Callback function
        """

        def callback_func(task_handle, status, callback_data):
            try:

                @_legacy_static_operation
                def restart():
                    logger.info("Analog Tasks Restarted")
                    task.stop()
                    task.start()

                restart()
            except Exception:
                logger.debug(f"Analog task restart failed {traceback.format_exc()}")
            return status

        return callback_func

    @_legacy_operation
    def create_camera_task(self, channel_key: str) -> None:
        """Set up the camera trigger task.

        Counter channels retain their existing pulse timing. Single digital
        lines use a finite, internally clocked waveform with a 4 ms high pulse
        per sweep, the configured camera delay, and low initial/final samples.

        Parameters
        ----------
        channel_key : str
            Channel key for current channel.
        """
        camera_trigger_out_line = self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["daq"]["camera_trigger_out_line"]

        if re.fullmatch(r"/?[^/]+/port\d+/line\d+", camera_trigger_out_line):
            self._create_digital_camera_task(channel_key, camera_trigger_out_line)
            return
        if not re.fullmatch(r"/?[^/]+/ctr\d+", camera_trigger_out_line):
            raise ValueError("Camera trigger must be one counter or one digital line")
        self.camera_trigger_task = nidaqmx.Task()

        # apply waveform templates
        camera_waveform_repeat_num = self.waveform_repeat_num * self.waveform_expand_num

        if self.analog_outputs:
            camera_high_time = 0.004
            camera_low_time = self.sweep_times[channel_key] - camera_high_time
        elif camera_waveform_repeat_num == 1:
            # if no ao tasks, let the camera task occupy the full sweep time
            camera_high_time = self.sweep_times[channel_key] - self.camera_delay
            camera_low_time = 0.004
        else:
            camera_high_time = self.sweep_times[channel_key] - 0.004
            camera_low_time = 0.004

        self.camera_trigger_task.co_channels.add_co_pulse_chan_time(
            camera_trigger_out_line,
            high_time=camera_high_time,
            low_time=camera_low_time,
            initial_delay=self.camera_delay,
        )

        # apply waveform templates
        camera_waveform_repeat_num = self.waveform_repeat_num * self.waveform_expand_num
        self.camera_trigger_task.timing.cfg_implicit_timing(
            sample_mode=nidaqmx.constants.AcquisitionType.FINITE,
            samps_per_chan=camera_waveform_repeat_num,
        )

    def _create_digital_camera_task(self, channel_key: str, line: str) -> None:
        """Buffer finite, active-high camera pulses using the DO timing engine.

        Parameters
        ----------
        channel_key : str
            Channel whose sweep duration defines the frame period.
        line : str
            Single hardware-timed digital output, for example Dev1/port0/line0.
        """
        from navigate.model.devices.daq.encoder_program import canonical_resource

        settings = self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["daq"]
        camera_resource = canonical_resource(line)
        for name in ("master_trigger_out_line", "laser_port_switcher"):
            if canonical_resource(str(settings.get(name, ""))) == camera_resource:
                raise ValueError(f"Camera trigger conflicts with {name}")
        rate = float(self.sample_rate)
        period = float(self.sweep_times[channel_key])
        delay = float(self.camera_delay)
        if not all(math.isfinite(v) for v in (rate, period, delay)) or (
            rate <= 0 or period <= 0 or delay < 0
        ):
            raise ValueError("Digital camera timing must be finite and positive")
        samples = int(rate * period)
        # Guarantee an initial low and a final low, even for zero camera delay.
        start = max(1, round(rate * delay))
        width = max(1, round(rate * 0.004))
        if start + width >= samples:
            raise ValueError(
                "Digital camera sweep must fit camera_delay, a 4 ms pulse, "
                "and a final low sample"
            )
        repeats = self.waveform_repeat_num * self.waveform_expand_num
        waveform = np.zeros(samples, dtype=np.bool_)
        waveform[start : start + width] = True
        self._digital_camera_timeout = samples * repeats / rate + 5.0
        self._digital_camera_line = line
        self.camera_trigger_task = nidaqmx.Task()
        try:
            self.camera_trigger_task.do_channels.add_do_chan(
                line, line_grouping=nidaqmx.constants.LineGrouping.CHAN_FOR_ALL_LINES
            )
            self.camera_trigger_task.timing.cfg_samp_clk_timing(
                rate=rate,
                sample_mode=nidaqmx.constants.AcquisitionType.FINITE,
                samps_per_chan=samples * repeats,
            )
            self.camera_trigger_task.write(np.tile(waveform, repeats), auto_start=False)
        except BaseException:
            self._stop_digital_acquisition()
            raise

    def _stop_digital_acquisition(self) -> None:
        """Clear every task and drive the camera low before permitting slab use.

        Failed task clears or low writes leave the resource-release latch set;
        a subsequent slab session must not proceed with uncertain output state.
        """
        errors = []
        tasks = [
            getattr(self, "camera_trigger_task", None),
            getattr(self, "master_trigger_task", None),
        ]
        tasks.extend(self.analog_output_tasks.values())
        for task in tasks:
            if task is None:
                continue
            try:
                task.stop()
            except Exception:
                # Clear must still be attempted, including for unstarted tasks.
                logger.debug(
                    "Task stop failed during digital camera cleanup", exc_info=True
                )
            try:
                self._close_legacy_task(task)
            except Exception as error:
                errors.append(error)
        self.camera_trigger_task = None
        self.master_trigger_task = None
        self.analog_output_tasks = {}
        line = self._digital_camera_line
        if line is not None:
            low_task = None
            try:
                low_task = nidaqmx.Task()
                self.camera_trigger_task = low_task
                low_task.do_channels.add_do_chan(
                    line,
                    line_grouping=nidaqmx.constants.LineGrouping.CHAN_FOR_ALL_LINES,
                )
                low_task.write(False, auto_start=True)
            except Exception as error:
                self._mark_legacy_release_uncertain()
                errors.append(error)
            finally:
                if low_task is not None:
                    try:
                        self._close_legacy_task(low_task)
                        self.camera_trigger_task = None
                    except Exception as error:
                        errors.append(error)
        if self.wait_to_run_lock.locked():
            self.wait_to_run_lock.release()
        if errors:
            raise RuntimeError(
                f"Digital camera cleanup failed for {line}; NI recovery required. "
                f"Underlying error: {errors[0]}"
            ) from errors[0]
        self._digital_camera_line = None

    @_legacy_operation
    def create_master_trigger_task(self) -> None:
        """Set up the DO master trigger task."""
        if getattr(self, "master_trigger_task", None) is not None:
            self._close_legacy_task(self.master_trigger_task)
        self.master_trigger_task = nidaqmx.Task()
        master_trigger_out_line = self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["daq"]["master_trigger_out_line"]
        self.master_trigger_task.do_channels.add_do_chan(
            master_trigger_out_line,
            line_grouping=nidaqmx.constants.LineGrouping.CHAN_FOR_ALL_LINES,
        )

    @_legacy_operation
    def create_analog_output_tasks(self, channel_key: str) -> None:
        """Create analog output tasks for each board.

        Create a single analog output task for all channels per board. Most NI DAQ cards
        have only one clock for analog output sample timing, and as such all channels
        must be grouped here.

        Parameters
        ----------
        channel_key : str
            Channel key for analog output.
        """
        self.n_sample = int(self.sample_rate * self.sweep_times[channel_key])
        max_sample = self.n_sample * self.waveform_expand_num
        # TODO: GalvoStage and remote_focus waveform are not calculated based on a
        #  same sweep time. There needs some fix.

        # Create one analog output task per board, grouping the channels
        boards = list(set([x.split("/")[0] for x in self.analog_outputs.keys()]))
        for board in boards:
            channel = ", ".join(
                list(
                    [x for x in self.analog_outputs.keys() if x.split("/")[0] == board]
                )
            )
            self.analog_output_tasks[board] = nidaqmx.Task()
            self.analog_output_tasks[board].ao_channels.add_ao_voltage_chan(channel)

            # apply templates to analog tasks
            self.analog_output_tasks[board].timing.cfg_samp_clk_timing(
                rate=self.sample_rate,
                sample_mode=nidaqmx.constants.AcquisitionType.FINITE,
                samps_per_chan=max_sample * self.waveform_repeat_num,
            )

            # triggers = list(
            #     set([v["trigger_source"] for v in self.analog_outputs.values()])
            # )
            # if len(triggers) > 1:
            #     logger.debug(
            #         "NI DAQ - Different triggers provided for each analog channel."
            #         "Defaulting to the first trigger provided."
            #     )
            # self.analog_output_tasks[board].triggers.start_trigger.cfg_dig_edge_start_trig(
            #     triggers[0]
            # )
            # TODO: may change this later to automatically expand the waveform to the
            #  longest
            for k, v in self.analog_outputs.items():
                if (
                    k.split("/")[0] == board
                    and len(v["waveform"][channel_key]) < max_sample
                ):
                    v["waveform"][channel_key] = np.hstack(
                        [v["waveform"][channel_key]] * self.waveform_expand_num
                    )
            # Write values to board
            waveforms = np.vstack(
                [
                    v["waveform"][channel_key][:max_sample]
                    for k, v in self.analog_outputs.items()
                    if k.split("/")[0] == board
                ]
            ).squeeze()
            self.analog_output_tasks[board].write(waveforms)

    @_legacy_operation
    def prepare_acquisition(self, channel_key: str) -> None:
        """Prepare the acquisition.

        Creates and configures the DAQ tasks.
        Writes the waveforms to each task.

        Parameters
        ----------
        channel_key : str
            Channel key for current channel.
        """
        waveform_template_name = self.configuration["experiment"]["MicroscopeState"][
            "waveform_template"
        ]
        logger.info(f"Waveform Template Name: {waveform_template_name}")
        (
            self.waveform_repeat_num,
            self.waveform_expand_num,
        ) = get_waveform_template_parameters(
            waveform_template_name,
            self.configuration["waveform_templates"],
            self.configuration["experiment"]["MicroscopeState"],
        )

        logger.info(f"Waveform Expand Num = {self.waveform_expand_num}")
        logger.info(f"Waveform Repeat Num = {self.waveform_repeat_num}")

        try:
            self.create_camera_task(channel_key)
            self.create_analog_output_tasks(channel_key)
            self.current_channel_key = channel_key
            self.is_updating_analog_task = False
            if self.wait_to_run_lock.locked():
                self.wait_to_run_lock.release()
            # Specify ports, timing, and triggering
            self.set_external_trigger(self.external_trigger)
        except BaseException:
            if self._digital_camera_line is not None:
                self._stop_digital_acquisition()
            raise

    @_legacy_operation
    def run_acquisition(self, wait_until_done: bool = True) -> None:
        """Run DAQ Acquisition.

        Run the tasks for triggering, analog and counter outputs.
        The master trigger initiates all other tasks via a shared trigger
        For this to work, all analog output and counter tasks have to be started so that
        they are waiting for the trigger signal.
        """
        # wait if writing analog tasks
        if self.is_updating_analog_task:
            self.wait_to_run_lock.acquire()
            self.wait_to_run_lock.release()

        try:
            if self.camera_trigger_task.is_task_done():
                self.camera_trigger_task.start()
                for task in self.analog_output_tasks.values():
                    task.start()

            if self.trigger_mode == "self-trigger":
                self.master_trigger_task.write(
                    [False, True, True, True, False], auto_start=True
                )

            if wait_until_done:
                self.wait_acquisition_done()
        except BaseException:
            if self._digital_camera_line is not None:
                self._stop_digital_acquisition()
            raise

        self.trigger_count += 1

    @_legacy_operation
    def wait_acquisition_done(self) -> None:
        """Wait for acquisition completion using the trigger mode's budget.

        Self-triggered digital waveforms have a known start and duration.
        Externally triggered tasks also need time for the external edge, so
        retain the counter path's 10,000-second allowance in that mode.
        """

        if self._digital_camera_line is not None:
            try:
                timeout = (
                    self._digital_camera_timeout
                    if self.trigger_mode == "self-trigger"
                    else 10000
                )
                self.camera_trigger_task.wait_until_done(timeout=timeout)
                for task in self.analog_output_tasks.values():
                    if self.trigger_mode == "self-trigger":
                        task.wait_until_done(timeout=self._digital_camera_timeout)
                    task.stop()
                self.camera_trigger_task.stop()
                if self.master_trigger_task is not None:
                    self.master_trigger_task.stop()
            except BaseException:
                self._stop_digital_acquisition()
                raise
            if (
                self.trigger_reset_count is not None
                and self.trigger_count >= self.trigger_reset_count
            ):
                self.stop_acquisition()
                self.prepare_acquisition(self.current_channel_key)
            return

        try:
            self.camera_trigger_task.wait_until_done(timeout=10000)
            for task in self.analog_output_tasks.values():
                if self.trigger_mode == "self-trigger":
                    task.wait_until_done()
                task.stop()
        except Exception:
            # when triggered from external triggers, sometimes the camera trigger task
            # is done but not actually done, there will a DAQ WARNING message
            logger.debug(f"Wait until tasks done failed - {traceback.format_exc()}")
            pass
        try:
            self.camera_trigger_task.stop()
            if self.trigger_mode == "self-trigger":
                self.master_trigger_task.stop()
        except nidaqmx.DaqError:
            pass

        if (
            self.trigger_reset_count is not None
            and self.trigger_count >= self.trigger_reset_count
        ):
            self.stop_acquisition()
            self.prepare_acquisition(self.current_channel_key)

    @_legacy_operation
    def stop_acquisition(self) -> None:
        """Stop Acquisition.

        Stop all tasks and close them.
        """
        if self._digital_camera_line is not None:
            self._stop_digital_acquisition()
            if (
                self.trigger_reset_count is not None
                and self.trigger_count >= self.trigger_reset_count
            ):
                self.reset()
                self.trigger_count = 0
            return

        try:
            self.camera_trigger_task.stop()
            self._close_legacy_task(self.camera_trigger_task)

            if self.trigger_mode == "self-trigger":
                self.master_trigger_task.stop()
                self._close_legacy_task(self.master_trigger_task)

            for k, task in self.analog_output_tasks.items():
                task.stop()
                self._close_legacy_task(task)

        except (AttributeError, nidaqmx.errors.DaqError):
            pass

        if self.wait_to_run_lock.locked():
            self.wait_to_run_lock.release()

        self.analog_output_tasks = {}
        if (
            self.trigger_reset_count is not None
            and self.trigger_count >= self.trigger_reset_count
        ):
            self.reset()
            self.trigger_count = 0

    @_legacy_operation
    def enable_microscope(self, microscope_name: str) -> None:
        """Enable microscope.

        Parameters
        ----------
        microscope_name : str
            Name of microscope to enable.
        """
        if microscope_name != self.microscope_name:
            self.microscope_name = microscope_name
            self.analog_outputs = {}
            self.analog_output_tasks = {}

        self.trigger_reset_count = self._get_trigger_reset_count(microscope_name)

        self.camera_delay = (
            float(self.waveform_constants["other_constants"].get("camera_delay", 5))
            / 1000
        )
        self.sample_rate = self.configuration["configuration"]["microscopes"][
            microscope_name
        ]["daq"]["sample_rate"]

        settings = self.configuration["configuration"]["microscopes"][
            self.microscope_name
        ]["daq"]
        switching_port = settings.get("laser_port_switcher")
        if switching_port is not None and not isinstance(switching_port, str):
            raise ValueError("Laser port switcher must be a channel string or unset")
        switching_port = switching_port.strip() if switching_port else ""
        # The optional schema default is an empty string, not a physical NI
        # channel. Retire any previous scope's switch task before returning.
        if self.laser_switching_task is not None:
            self._close_legacy_task(self.laser_switching_task)
            self.laser_switching_task = None
        if not switching_port:
            return
        switching_on_state = settings.get("laser_switch_state", False)
        task = nidaqmx.Task()
        self.laser_switching_task = task
        try:
            task.do_channels.add_do_chan(
                switching_port,
                line_grouping=nidaqmx.constants.LineGrouping.CHAN_FOR_ALL_LINES,
            )
            task.write(switching_on_state, auto_start=True)
        except BaseException:
            # Keep the task reference and uncertain-release latch if native
            # clear fails; a later Python no-op close is not release evidence.
            self._close_legacy_task(task)
            self.laser_switching_task = None
            raise

    @_legacy_operation
    def update_analog_task(self, board_name: str) -> bool:
        """Update analog task.

        Parameters
        ----------
        board_name : str
            Name of board to update.

        Returns
        -------
        bool
            True if task is updated, False otherwise.
        """
        # if there is no such analog task,
        # it means it's not acquiring and nothing needs to do.
        if board_name not in self.analog_output_tasks:
            return False
        # can't update an analog task while updating one.
        if self.is_updating_analog_task:
            return False

        self.wait_to_run_lock.acquire()
        self.is_updating_analog_task = True

        try:
            # this function waits only happens when
            # interacting through GUI in continuous mode,

            # updating an analog task happens after the task
            # is done when running a feature, so it will check and return immediately.
            self.analog_output_tasks[board_name].wait_until_done(timeout=1.0)
            self.analog_output_tasks[board_name].stop()

            # Write values to board
            waveforms = np.vstack(
                [
                    v["waveform"][self.current_channel_key][: self.n_sample]
                    for k, v in self.analog_outputs.items()
                    if k.split("/")[0] == board_name
                ]
            ).squeeze()
            self.analog_output_tasks[board_name].write(waveforms)
        except Exception:
            logger.debug(f"Could not update analog task: {traceback.format_exc()}")
            for board in self.analog_output_tasks.keys():
                try:
                    self.analog_output_tasks[board].stop()
                    self._close_legacy_task(self.analog_output_tasks[board])
                except Exception:
                    logger.debug(
                        f"Could not stop analog tasks: {traceback.format_exc()}"
                    )

            self.create_analog_output_tasks(self.current_channel_key)

        self.is_updating_analog_task = False
        self.wait_to_run_lock.release()
        return True

    @_legacy_operation
    def reset(self, device_name: str = None) -> None:
        """Reset the DAQ device.

        Parameters
        ----------
        device_name : str
            Name of the device to reset. If None, reset all devices.
        """
        for k in list(self.analog_output_tasks.keys()):
            del self.analog_output_tasks[k]

        if hasattr(self, "camera_trigger_task"):
            del self.camera_trigger_task
        if hasattr(self, "master_trigger_task"):
            del self.master_trigger_task
        gc.collect()

        system = System.local()
        for device in system.devices:
            if device_name is None or device.name == device_name:
                try:
                    device.reset_device()
                    logger.info(f"Reset device: {device.name}")
                except Exception:
                    logger.debug(f"Could not reset device: {traceback.format_exc()}")
