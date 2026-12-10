# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Finite quadrature frame events owned by the existing NI sweep executor.

No stage commands, host-timed pulses, device resets, or external PFI outputs.
All tasks live in the parent's task registry and retain its lease on clear
failure. The finite counter drives only the explicitly reserved PXI bus line.
"""

from __future__ import annotations

from typing import Any
import time

from navigate.model.devices.daq.encoder_program import canonical_resource


def _counter_output(counter: str) -> str:
    """Return a counter's internal route without changing its device name."""
    device, channel = counter.rsplit("/", 1)
    return f"/{device}/Ctr{channel[3:]}InternalOutput"


class NIQuadratureSource:
    """Configure hardware position division and retain per-event X4 evidence."""

    roles = ("quad_position", "quad_pulses", "quad_divider")

    def __init__(self, owner: Any) -> None:
        self.owner = owner
        self.spec = owner.program.quadrature_source
        self.positions: list[int] = []
        self.done = False

    def discover(self) -> None:
        """Validate the physical source and all declared input resources."""
        o, s = self.owner, self.spec
        device = o._system.devices[s.device]
        o._record_device(s.device, device)
        if device.product_type != "PXIe-6612" or device.is_simulated:
            raise ValueError(
                "Quadrature frame generation requires a physical PXIe-6612"
            )
        for counter in (
            s.encoder_counter,
            s.position_counter,
            s.pulse_counter,
            s.pulse_counter_partner,
        ):
            if not o._has(counter, device.ci_physical_chans.channel_names):
                raise ValueError(f"Unavailable quadrature counter: {counter}")
        for terminal in (s.a_terminal, s.b_terminal, s.output_terminal):
            if not o._has(terminal, device.terminals):
                raise ValueError(f"Unavailable quadrature terminal: {terminal}")

    def prepare(self) -> None:
        """Commit a fixed-phase X1 reload and a finite spatial divider."""
        o, s = self.owner, self.spec
        c = o.driver.constants
        initial = s.initial_cycles  # Unbound profiles cannot arm hardware.
        terminals = (s.a_terminal, s.b_terminal)
        if s.direction < 0:
            terminals = terminals[::-1]
        divider = o._new_task("quad_divider")
        # With the qualified filtered PFI path, terminal count occurs at MAX,
        # before rollover: loading -N gives only N-1 subsequent cycles. The
        # actual T8 bench caught this; an internal PXI stimulus did not have
        # the same reload timing. Keep the independent X4 spacing guard.
        channel = divider.ci_channels.add_ci_lin_encoder_chan(
            s.encoder_counter,
            decoding_type=c.EncoderType.X_1,
            zidx_enable=True,
            zidx_val=2**32 - s.cycles_per_tick - 1,
            zidx_phase=c.EncoderZIndexPhase.AHIGH_BLOW,
            units=c.LengthUnits.METERS,
            dist_per_pulse=1.0,
            initial_pos=2**32 - initial,
        )
        channel.ci_encoder_z_input_term = _counter_output(s.encoder_counter)
        divider.export_signals.ctr_out_event_output_behavior = c.ExportAction.PULSE
        divider.export_signals.ctr_out_event_output_term = ""

        position = o._new_task("quad_position")
        observed = position.ci_channels.add_ci_lin_encoder_chan(
            s.position_counter,
            decoding_type=c.EncoderType.X_4,
            units=c.LengthUnits.METERS,
            dist_per_pulse=4.0,
        )
        for ch in (channel, observed):
            ch.ci_encoder_a_input_term, ch.ci_encoder_b_input_term = terminals
            for part in ("a", "b"):
                setattr(
                    ch,
                    f"ci_encoder_{part}_input_dig_fltr_min_pulse_width",
                    s.input_filter_ns / 1e9,
                )
                setattr(ch, f"ci_encoder_{part}_input_dig_fltr_enable", True)
        pulse_output = _counter_output(s.pulse_counter)
        position.timing.cfg_samp_clk_timing(
            100.0,
            source=pulse_output,
            active_edge=c.Edge.RISING,
            sample_mode=c.AcquisitionType.CONTINUOUS,
            samps_per_chan=max(1024, o.program.expected_frames + 16),
        )
        pulse = o._new_task("quad_pulses")
        out = pulse.co_channels.add_co_pulse_chan_ticks(
            s.pulse_counter,
            source_terminal=_counter_output(s.encoder_counter),
            low_ticks=2,
            high_ticks=s.pulse_divisor - 2,
            initial_delay=2,
        )
        out.co_pulse_term = s.output_terminal
        pulse.timing.cfg_implicit_timing(
            sample_mode=c.AcquisitionType.FINITE,
            samps_per_chan=o.program.expected_frames,
        )

    def verify(self) -> None:
        """Reject driver coercion of spatial divider, direction, and filtering."""
        o, s = self.owner, self.spec
        c = o.driver.constants
        divider = o._tasks["quad_divider"]
        ch = divider.ci_channels.all
        if (
            ch.ci_encoder_decoding_type != c.EncoderType.X_1
            or not ch.ci_encoder_z_index_enable
        ):
            raise ValueError("NI did not retain X1 decoding and Z reload")
        if ch.ci_encoder_z_index_phase != c.EncoderZIndexPhase.AHIGH_BLOW:
            raise ValueError("NI coerced the terminal-count reload phase")
        if divider.export_signals.ctr_out_event_output_behavior != c.ExportAction.PULSE:
            raise ValueError("NI terminal-count output is not a pulse")
        if divider.export_signals.ctr_out_event_output_term:
            raise ValueError(
                "The quadrature divider must not drive an external terminal"
            )
        if int(ch.ci_encoder_z_index_val) % 2**32 != 2**32 - s.cycles_per_tick - 1:
            raise ValueError("NI coerced the quadrature reload count")
        if int(ch.ci_lin_encoder_initial_pos) % 2**32 != 2**32 - s.initial_cycles:
            raise ValueError("NI coerced the first quadrature count")
        if canonical_resource(ch.ci_encoder_z_input_term) != canonical_resource(
            _counter_output(s.encoder_counter)
        ):
            raise ValueError("NI quadrature reload route differs from the program")
        terminals = (s.a_terminal, s.b_terminal)
        if s.direction < 0:
            terminals = terminals[::-1]
        for role in ("quad_divider", "quad_position"):
            ch = o._tasks[role].ci_channels.all
            actual = (ch.ci_encoder_a_input_term, ch.ci_encoder_b_input_term)
            if tuple(map(canonical_resource, actual)) != tuple(
                map(canonical_resource, terminals)
            ):
                raise ValueError(
                    "NI quadrature input direction differs from the program"
                )
            expected_scale = 1.0 if role == "quad_divider" else 4.0
            if ch.ci_lin_encoder_dist_per_pulse != expected_scale:
                raise ValueError("NI coerced the quadrature count scale")
            for part in ("a", "b"):
                enabled = getattr(ch, f"ci_encoder_{part}_input_dig_fltr_enable")
                width = getattr(ch, f"ci_encoder_{part}_input_dig_fltr_min_pulse_width")
                if not enabled or abs(width - s.input_filter_ns / 1e9) > 1e-12:
                    raise ValueError("NI coerced the quadrature input filter")
        ch = o._tasks["quad_pulses"].co_channels.all
        if canonical_resource(ch.co_ctr_timebase_src) != canonical_resource(
            _counter_output(s.encoder_counter)
        ):
            raise ValueError("NI spatial divider clock differs from the program")
        if (
            ch.co_pulse_low_ticks != 2
            or ch.co_pulse_high_ticks != s.pulse_divisor - 2
            or ch.co_pulse_ticks_initial_delay != 2
        ):
            raise ValueError("NI coerced the finite spatial divider")
        if canonical_resource(ch.co_pulse_term) != canonical_resource(
            s.output_terminal
        ):
            raise ValueError(
                "NI finite output route differs from the declared PXI line"
            )
        timing = o._tasks["quad_pulses"].timing
        if (
            timing.samp_quant_samp_mode != c.AcquisitionType.FINITE
            or timing.samp_quant_samp_per_chan != o.program.expected_frames
        ):
            raise ValueError("NI finite source budget differs from the program")
        position = o._tasks["quad_position"]
        ch = position.ci_channels.all
        if (
            ch.ci_encoder_decoding_type != c.EncoderType.X_4
            or ch.ci_encoder_z_index_enable
            or ch.ci_lin_encoder_initial_pos != 0
        ):
            raise ValueError(
                "NI independent position counter is not a zeroed X4 receiver"
            )
        if (
            canonical_resource(position.timing.samp_clk_src)
            != canonical_resource(_counter_output(s.pulse_counter))
            or position.timing.samp_clk_active_edge != c.Edge.RISING
            or position.timing.samp_quant_samp_mode != c.AcquisitionType.CONTINUOUS
        ):
            raise ValueError(
                "NI independent position latch clock differs from the program"
            )

    def poll(self) -> None:
        """Validate each hardware-latched position without inferring events."""
        o, s = self.owner, self.spec
        position = o._tasks.get("quad_position")
        if position is None:
            return
        available = position.in_stream.avail_samp_per_chan
        if available:
            values = position.read(
                number_of_samples_per_channel=available, timeout=0.010
            )
            for value in values:
                if (
                    not isinstance(value, (float, int))
                    or not 0 < value < 2**31
                    or value != int(value)
                ):
                    raise ValueError("Invalid quadrature position latch")
                count = int(value)
                if self.positions:
                    expected = round(4 * s.spacing_um / s.cycle_um)
                    if count - self.positions[-1] != expected:
                        raise ValueError(
                            "Frame event did not advance by the programmed encoder spacing: "
                            f"observed={count - self.positions[-1]} X4 counts, "
                            f"expected={expected}"
                        )
                else:
                    error = abs(count * s.cycle_um / 4 - s.first_distance_um)
                    if error > s.cycle_um + 1e-9:
                        raise ValueError(
                            "First frame exceeded the encoder anchor tolerance: "
                            f"observed={count} X4 counts, "
                            f"expected_distance={s.first_distance_um:.9g} um, "
                            f"error={error:.9g} um"
                        )
                self.positions.append(count)
                if len(self.positions) > o.program.expected_frames:
                    raise ValueError(
                        "Quadrature source exceeded its finite frame budget"
                    )
        pulse = o._tasks.get("quad_pulses")
        if pulse is not None:
            task_done = pulse.is_task_done()
            if not isinstance(task_done, bool):
                raise ValueError("Invalid finite source task-done readback")
            # DAQmx also reports a manually stopped task as done. Completion
            # additionally requires the entire observed finite event budget.
            self.done = task_done and len(self.positions) == o.program.expected_frames

    def finish(self) -> None:
        """Require finite completion and one valid position latch per frame."""
        self.poll()
        if not self.done or len(self.positions) != self.owner.program.expected_frames:
            raise ValueError(
                "Finite quadrature events or latched positions are incomplete"
            )

    def drain(self, observed_events: int | None) -> None:
        """Drain stopped-source latches against the independent event counter.

        Allow a bounded DMA delivery tail after stopping the pulse source;
        never infer the final count from its programmed budget on an abort.
        """
        if (
            type(observed_events) is not int
            or not 0 <= observed_events <= self.owner.program.expected_frames
        ):
            raise ValueError("No valid independent count for stopped quadrature events")
        deadline = time.monotonic() + 0.1
        while True:
            self.poll()
            if len(self.positions) == observed_events:
                return
            if len(self.positions) > observed_events or time.monotonic() >= deadline:
                raise ValueError(
                    "Stopped quadrature latches disagree with observed events"
                )
            time.sleep(0.001)

    def evidence(self) -> dict[str, Any]:
        """Return measured event positions in the direction-normalized NI frame."""
        return {
            "latched_x4_counts": list(self.positions),
            "cycle_um": self.spec.cycle_um,
            "finite_done": self.done,
            "first_distance_um": self.spec.first_distance_um,
            "anchor_tolerance_um": self.spec.anchor_tolerance_um,
        }
