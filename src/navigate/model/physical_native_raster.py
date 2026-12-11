# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.

"""Configured scope-only native batches with hardware row identity and disk writers.

One camera epoch and one stage start serve a bounded group of rows. Each row
retains the existing indexed writer schema. A failed batch invalidates every
member, including provisional rows written before the failure was discovered.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, replace
import math
from typing import Any

import numpy as np

from navigate.model.devices.APIs.asi.native_raster import (
    native_execution_groups,
)
from navigate.model.devices.daq.ni_native_raster import NativeEncoderProgram
from navigate.model.frame_pipeline import FrameBatch, FrameReceipt, FrameStream
from navigate.model.physical_sweep import (
    PhysicalEncoderBackend,
    PhysicalEncoderSession,
)
from navigate.model.sweep_contract import (
    CoordinatorOptions,
    SweepCapabilities,
    SweepObservation,
    SweepSpec,
)
from navigate.tools.slab_geometry import SlabPlan


def validate_native_group(
    specs: tuple[SweepSpec, ...],
    capabilities: tuple[SweepCapabilities, ...],
    options: CoordinatorOptions,
) -> None:
    """Check shared camera identity and the actual aggregate allocation budget."""
    if not 2 <= len(specs) <= 8 or len(specs) != len(capabilities):
        raise ValueError("Native batches require 2–8 row specifications")
    first = specs[0]
    for spec, caps in zip(specs, capabilities):
        if (
            caps.simulation
            or not caps.stable_copy
            or not caps.exposure_feedback_required
            or spec.stream.camera_id != first.stream.camera_id
            or caps.camera_id != spec.stream.camera_id
            or spec.stream.acquisition_id != first.stream.acquisition_id
            or spec.stream.attempt_id != first.stream.attempt_id
            or spec.timing_mode != "encoder"
            or spec.period_ns != first.period_ns
            or spec.sweep.view != first.sweep.view
            or spec.sweep.height_um != first.sweep.height_um
            or spec.sweep.channel != first.sweep.channel
            or spec.sweep.frame_count != first.sweep.frame_count
            or spec.sweep.fast_start_um != first.sweep.fast_start_um
            or spec.sweep.fast_end_um != first.sweep.fast_end_um
            or spec.sweep.frame_count < 2
            or np.dtype(caps.dtype).itemsize != spec.sweep.view.bytes_per_pixel
        ):
            raise ValueError("Incompatible physical native batch")
    if len({s.stream for s in specs}) != len(specs):
        raise ValueError("Native rows require distinct immutable streams")
    pixels = math.prod(first.sweep.view.shape) * first.sweep.view.bytes_per_pixel
    if (
        pixels * (options.ring_capacity + options.pool_capacity)
        > options.max_buffer_bytes
    ):
        raise ValueError(
            "Native camera ring and staging pool exceed their shared budget"
        )
    if sum(s.sweep.frame_count for s in specs) >= 2**32:
        raise ValueError("Native batch exceeds its 32-bit event counter budget")


class PhysicalNativeRasterBackend(PhysicalEncoderBackend):
    """Explicit opt-in to hardware row capture; independent-row behavior is unchanged."""

    native_raster = True

    def __init__(self, *, line_sync_confirmed: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.line_sync_confirmed = line_sync_confirmed

    def execution_groups(self, plan: SlabPlan) -> tuple[tuple[int, ...], ...]:
        limits = self.config["motion"]
        return native_execution_groups(
            plan,
            max_rows=limits["max_native_rows"],
            max_frames=limits["max_frames"],
        )

    def preflight(self, plan: SlabPlan) -> None:
        if self.line_sync_confirmed is not True:
            raise ValueError(
                "Native raster requires checked row-SYNC wiring from the instrument profile"
            )
        groups = self.execution_groups(plan)
        limits = self.config["motion"]
        if any(
            len(g) > limits["max_native_rows"]
            or sum(plan.sweeps[i].frame_count for i in g) > limits["max_frames"]
            for g in groups
        ):
            raise ValueError("Native batch exceeds configured row/frame limits")
        if plan.request.overscan_um or plan.request.padding_frames:
            raise ValueError(
                "Native scope commissioning does not accept overscan or padded frames"
            )
        super().preflight(plan)

    def create_group_session(
        self, specs: tuple[SweepSpec, ...], ring_capacity: int
    ) -> PhysicalNativeRasterSession:
        if self.plan is None or any(not s.restored for s in self.sessions):
            raise RuntimeError(
                "Native batch requires preflight and released prior ownership"
            )
        if not 2 <= ring_capacity <= 32 or any(
            s.stream.camera_id != self.config["camera"]["serial_number"] for s in specs
        ):
            raise ValueError("Invalid native camera ring or stream identity")
        indices = tuple(self.plan.sweeps.index(s.sweep) for s in specs)
        if indices not in self.execution_groups(self.plan):
            raise ValueError("Native batch differs from the frozen plan")
        session = PhysicalNativeRasterSession(self, specs, ring_capacity)
        self.sessions.append(session)
        return session

    def confirmed_context(self) -> dict[str, Any]:
        result = super().confirmed_context()
        groups = self.execution_groups(self.plan) if self.plan else ()
        if groups:
            result["ni_program"] = self.program(
                sum(self.plan.sweeps[i].frame_count for i in groups[0])
            ).to_dict()
        route = self.program(2).receiver
        result.update(
            native_raster=True,
            native_raster_groups=[list(g) for g in groups],
            native_sync_input=route.sync_input,
            native_boundary_clock=route.sample_clock,
            native_timestamp_hz=route.timestamp_hz,
            native_batch_policy="all row outcomes commit together; no physical resume",
        )
        return result


class PhysicalNativeRasterSession(PhysicalEncoderSession):
    """Share one physical camera epoch across independently stored row streams."""

    def __init__(
        self,
        backend: PhysicalNativeRasterBackend,
        specs: tuple[SweepSpec, ...],
        ring_capacity: int,
    ) -> None:
        self.specs = specs
        super().__init__(backend, specs[0], ring_capacity)
        self._camera_members: set[FrameStream] = set()
        self._receiver_members: set[FrameStream] = set()
        self._queues: list[deque[FrameReceipt]] = [deque() for _ in specs]
        self._raw_receipts: dict[FrameReceipt, FrameReceipt] = {}
        self._global_observation: SweepObservation | None = None
        self.evidence.update(
            native_raster=True,
            members=[asdict(s.stream) for s in specs],
            global_sequence_offsets=[
                i * specs[0].sweep.frame_count for i in range(len(specs))
            ],
        )

    @property
    def frame_count(self) -> int:
        return sum(s.sweep.frame_count for s in self.specs)

    def _create_ni(self) -> Any:
        program = self.backend.program(self.frame_count)
        ni = self.backend.daq.create_native_encoder_sweep(program)
        ni.configure_rows(len(self.specs), self.specs[0].sweep.frame_count)
        self.evidence["ni_program"] = program.to_dict()
        return ni

    def arm_camera(self, stream: FrameStream | None = None) -> None:
        if stream not in {s.stream for s in self.specs}:
            raise ValueError("Unknown native camera member")
        if not self._camera_members:
            super().arm_camera()
        self._camera_members.add(stream)

    def arm_receiver(self, stream: FrameStream | None = None) -> None:
        if stream not in self._camera_members:
            raise ValueError("Arm the native camera before its row receiver")
        if not self._receiver_members:
            super().arm_receiver()
        self._receiver_members.add(stream)

    def is_ready(self) -> bool:
        return (
            len(self._camera_members) == len(self.specs)
            and self._receiver_members == self._camera_members
            and super().is_ready()
        )

    def start_scan(self) -> None:
        if not self.is_ready():
            raise RuntimeError("Native camera, boundary receiver and DAQ are not armed")
        self.ni.enable_outputs()
        self._started = True
        self._stage_stopped = False
        self.motion.start()
        self.evidence["native_start_sent"] = True

    def collect_status(self, stream: FrameStream, max_frames: int) -> SweepObservation:
        index = next((i for i, s in enumerate(self.specs) if s.stream == stream), None)
        if index is None:
            raise ValueError("Unknown native row stream")
        if not any(self._queues):
            observation = super().collect_status(max_frames)
            self._global_observation = observation
            n = self.specs[0].sweep.frame_count
            for receipt in observation.batch.receipts:
                line, ordinal = divmod(receipt.camera_sequence, n)
                if line >= len(self.specs):
                    raise RuntimeError("Camera exceeded native batch bounds")
                mapped = replace(
                    receipt,
                    stream=self.specs[line].stream,
                    camera_sequence=ordinal,
                    sequence_source="native_batch_camera_counter",
                )
                self._queues[line].append(mapped)
                self._raw_receipts[mapped] = receipt
        observation = self._global_observation
        assert observation is not None
        receipts = []
        if not any(self._queues[:index]):
            while self._queues[index] and len(receipts) < max_frames:
                receipts.append(self._queues[index].popleft())
        boundaries = self.ni.boundaries if self.ni is not None else None
        n = self.specs[0].sweep.frame_count
        if boundaries is not None and index < len(boundaries.completed):
            counts = boundaries.completed[index]
        elif (
            boundaries is not None
            and boundaries.events
            and index == len(boundaries.completed)
        ):
            counts = tuple(
                max(0, (v or 0) - index * n)
                for v in (
                    observation.position_events,
                    observation.frame_launches,
                    observation.exposure_events,
                )
            )
        else:
            counts = (0, 0, 0)
        self.evidence["native_boundaries"] = (
            list(boundaries.samples) if boundaries else []
        )
        camera_count = min(n, max(0, (observation.camera_frames or 0) - index * n))
        return SweepObservation(
            FrameBatch(
                tuple(receipts),
                observation.batch.issues,
                camera_count,
                observation.batch.status,
            ),
            counts[0],
            counts[1],
            camera_count,
            observation.motion_done,
            observation.daq_done,
            observation.camera_done and not any(self._queues),
            exposure_events=counts[2],
        )

    def copy_frame(self, receipt: FrameReceipt, target: np.ndarray) -> None:
        raw = self._raw_receipts.pop(receipt)
        super().copy_frame(raw, target)

    def stop_camera(
        self, stream: FrameStream | None = None, *, retry_failed: bool = False
    ) -> None:
        super().stop_camera(retry_failed=retry_failed)

    def restore_camera(self, stream: FrameStream | None = None) -> None:
        super().restore_camera()
