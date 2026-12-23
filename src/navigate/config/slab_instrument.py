# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Versioned instrument bindings, independent of vendor SDKs and Tk.

A profile declares wiring and operating limits, not proof of electrical or
optical qualification. Device adapters must confirm the resolved capabilities.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from typing import Any, Mapping

from navigate.model.devices.daq.encoder_program import (
    EncoderProgram,
    _resource,
    canonical_resource,
)


def plain(value: Any) -> Any:
    """Copy configuration including multiprocessing mapping/list proxies."""
    if hasattr(value, "items"):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)) or type(value).__name__ == "ListProxy":
        return [plain(v) for v in value]
    return value


def _fields(value: Any, expected: set[str], name: str) -> None:
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError(f"{name} requires exactly: {', '.join(sorted(expected))}")


def _positive(value: Any, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be finite and positive")
    return float(value)


def _validate_camera(camera: Any) -> None:
    """Check camera identity and format without initializing the SDK."""
    _fields(
        camera,
        {
            "adapter",
            "serial_number",
            "transport",
            "shape",
            "dtype",
            "trigger_polarity",
            "exposure_output",
            "adapter_settings",
        },
        "camera",
    )
    if any(
        not isinstance(camera[k], str) or not camera[k].strip()
        for k in ("adapter", "serial_number", "transport")
    ):
        raise ValueError("Explicit camera adapter, identity and transport required")
    if (
        camera["dtype"] != "uint16"
        or not isinstance(camera["shape"], list)
        or len(camera["shape"]) != 2
        or any(type(v) is not int or v <= 0 for v in camera["shape"])
    ):
        raise ValueError(
            "Camera shape must contain two positive sizes; uint16 required"
        )
    if camera["trigger_polarity"] not in ("positive", "negative"):
        raise ValueError("Unknown camera trigger polarity")
    if not isinstance(camera["adapter_settings"], dict) or not isinstance(
        camera["exposure_output"], dict
    ):
        raise ValueError("Camera settings and exposure output must be mappings")


def _validate_paths(data: dict[str, Any]) -> None:
    """Check identities and intrinsic timing before choosing a scan rate."""
    from navigate.tools.slab_reconstruction import SweepTiming

    paths = data["paths"]
    _fields(paths, {"path_a", "path_b"}, "paths")
    interleave = data["interleaving"]
    _fields(interleave, {"order", "phase_fraction", "guard_ns"}, "interleaving")
    if interleave["order"] not in (["path_a", "path_b"], ["path_b", "path_a"]):
        raise ValueError("Interleaving order must list each path exactly once")
    if _positive(interleave["phase_fraction"], "phase_fraction") >= 1:
        raise ValueError("phase_fraction must be strictly between zero and one")
    if type(interleave["guard_ns"]) is not int or interleave["guard_ns"] < 0:
        raise ValueError("guard_ns must be a nonnegative integer")
    for name, path in paths.items():
        _fields(
            path,
            {
                "view_id",
                "illumination_arm",
                "detection_arm",
                "camera",
                "timing",
                "trigger",
                "feedback",
            },
            name,
        )
        for key in ("view_id", "illumination_arm", "detection_arm"):
            if not isinstance(path[key], str) or not path[key].strip():
                raise ValueError(f"{name}.{key} must be nonempty text")
        _validate_camera(path["camera"])
        timing = path["timing"]
        _fields(
            timing,
            {
                "trigger_delay_ns",
                "trigger_latency_ns",
                "row_interval_ns",
                "row_group_size",
                "row_direction",
                "row_model",
            },
            f"{name}.timing",
        )
        if timing["row_model"] not in ("global", "linear", "grouped"):
            raise ValueError(
                "Specify the native row timing model, without linearization"
            )
        # Reuse the reconstruction model's row-direction and grouping rules.
        # Inter-path clearance depends on the selected mode and realized period.
        for point in data["timing"]["operating_points"]:
            SweepTiming(exposure_ns=round(point["exposure_ms"] * 1e6), **timing)
        if timing["row_model"] != "global" and timing["row_interval_ns"] == 0:
            raise ValueError("Rolling readout requires a positive row interval")
    if len({p["view_id"].strip().casefold() for p in paths.values()}) != 2:
        raise ValueError("Dual paths require distinct view identities")
    if (
        len({p["camera"]["serial_number"].strip().casefold() for p in paths.values()})
        != 2
    ):
        raise ValueError("Dual paths require distinct camera serial numbers")


#: Explicit opt-in for two isolated timing traces at the Quest operating point.
QUEST_SCOPE_ILLUMINATION = {
    "path_b_counter": "waveform/ctr3",
    "path_b_terminal": "/waveform/PFI5",
    "delay_from_trigger_us": 80,
    "width_us": 900,
}


def _dual_wiring(data: dict[str, Any]) -> list[dict[str, str]]:
    """Validate and render the proposed wiring without building executable tasks."""
    daq = data["daq"]
    devices = {alias.lower(): v for alias, v in daq["devices"].items()}
    native = data["native"]
    occupied: set[str] = set()
    rows: list[dict[str, str]] = []

    def reserve(value: str, kind: str, role: str) -> str:
        # Require canonical channel numbers (ctr00 aliases ctr0 on NI boards).
        pattern = kind if kind == "100kHzTimebase" else kind + r"(?:0|[1-9][0-9]*)"
        alias, suffix = _resource(value, pattern, role).split("/", 1)
        if alias.lower() not in devices:
            raise ValueError(f"Undeclared routing device: {alias}")
        device = devices[alias.lower()]
        terminal = _resource(device["name"] + "/" + suffix, pattern, role)
        key = canonical_resource(terminal)
        # Port 1 and PFI names on the waveform board refer to the same pins.
        if suffix.startswith("port1/line"):
            key = canonical_resource(
                device["name"] + "/PFI" + suffix.removeprefix("port1/line")
            )
        if key in occupied:
            raise ValueError(f"{role} conflicts with an existing route: {terminal}")
        occupied.add(key)
        return terminal

    def board(resource: str) -> str:
        return resource.split("/", 1)[0]

    def monitor(role: str, route: dict[str, str]) -> None:
        fields = {"terminal", "counter"}
        if native is not None:
            fields.add("latched_counter")
        _fields(route, fields, role)
        terminal = reserve(route["terminal"], "PFI", role)
        counters = [reserve(route["counter"], "ctr", role)]
        if native is not None:
            counters.append(reserve(route["latched_counter"], "ctr", role))
            if board(terminal) not in latch_boards:
                raise ValueError(f"{role} has no row clock on its device")
        if any(board(c) != board(terminal) for c in counters):
            raise ValueError(f"{role} input and counters must share a device")
        rows.append({"signal": role, "terminal": f"{terminal} → {', '.join(counters)}"})

    encoder = reserve(daq["encoder_terminal"], "PFI", "Encoder")
    illumination = reserve(daq["illumination_line"], "port0/line", "Illumination")
    inhibit = reserve(daq["inhibit_line"], "port1/line", "Inhibit")
    if board(illumination) != board(encoder) or board(inhibit) != board(encoder):
        raise ValueError(
            "Encoder, illumination and inhibit must share a waveform device"
        )
    rows.extend(
        [
            {"signal": "Encoder waveform input", "terminal": encoder},
            {
                "signal": (
                    "Laser A (scope only)"
                    if "scope_illumination" in daq
                    else "Illumination output (scope only)"
                ),
                "terminal": illumination,
            },
            {
                "signal": "Inhibit request (not an independent qualified gate)",
                "terminal": inhibit,
            },
        ]
    )
    if "scope_illumination" in daq:
        scope = daq["scope_illumination"]
        if scope != QUEST_SCOPE_ILLUMINATION or any(
            type(scope[key]) is not int for key in ("delay_from_trigger_us", "width_us")
        ):
            raise ValueError("Unqualified paired scope illumination routing or timing")
        counter = reserve(scope["path_b_counter"], "ctr", "Laser B")
        pin = reserve(scope["path_b_terminal"], "PFI", "Laser B")
        if board(counter) != board(encoder) or board(pin) != board(encoder):
            raise ValueError("Both scope outputs must share the encoder device")
        rows.append(
            {"signal": "Laser B (scope only)", "terminal": f"{counter} → {pin}"}
        )
        for camera in ("A", "B"):
            rows.append(
                {
                    "signal": f"Camera {camera} global exposure (scope only)",
                    "terminal": "Timing Out 3",
                }
            )
    if native is not None:
        _fields(
            native,
            {
                "sync_input",
                "export_terminal",
                "sample_clock",
                "timestamp_counter",
                "timestamp_terminal",
                "timestamp_hz",
            },
            "native",
        )
        sync = reserve(native["sync_input"], "port0/line", "Native row SYNC")
        export = reserve(native["export_terminal"], "PXI_Trig", "SYNC export")
        clock = reserve(native["sample_clock"], "PXI_Trig", "Row clock")
        stamp = reserve(native["timestamp_counter"], "ctr", "Row timestamp")
        source = reserve(native["timestamp_terminal"], "100kHzTimebase", "Row timebase")
        if (
            board(sync) != board(export)
            or board(sync) == board(encoder)
            or export.split("/")[1] != clock.split("/")[1]
            or not board(clock) == board(stamp) == board(source)
            or type(native["timestamp_hz"]) is not int
            or native["timestamp_hz"] != 100000
        ):
            raise ValueError("Inconsistent native SYNC, row clock or timestamp routing")
        latch_boards = {board(clock), board(sync)}
        rows.extend(
            [
                {"signal": "Native row SYNC", "terminal": sync},
                {"signal": "Row clock", "terminal": f"{export} → {clock}"},
                {"signal": "Row timestamp", "terminal": f"{source} → {stamp}"},
            ]
        )
    monitor("Position", daq["position"])
    for name, path in data["paths"].items():
        trigger = path["trigger"]
        if name == "path_a":
            _fields(trigger, {"type", "line"}, "path_a.trigger")
            output = reserve(trigger["line"], "port0/line", "Trigger A")
            if trigger["type"] != "digital_waveform" or board(output) != board(encoder):
                raise ValueError(
                    "Path A requires a digital waveform on the encoder device"
                )
        else:
            _fields(trigger, {"type", "counter", "terminal"}, "path_b.trigger")
            counter = reserve(trigger["counter"], "ctr", "Trigger B")
            output = reserve(trigger["terminal"], "PFI", "Trigger B")
            if trigger["type"] != "retriggerable_counter" or not board(output) == board(
                counter
            ) == board(encoder):
                raise ValueError(
                    "Path B requires a retriggerable counter on the encoder device"
                )
            output = f"{counter} → {output}"
        rows.append({"signal": f"{name} trigger output", "terminal": output})
        _fields(path["feedback"], {"trigger", "exposure"}, f"{name}.feedback")
        for signal, route in path["feedback"].items():
            monitor(f"{name} {signal} feedback", route)
    return rows


@dataclass(frozen=True)
class SlabInstrument:
    """Immutable validated profile; serialize only explicit, versioned settings."""

    configuration_json: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> SlabInstrument:
        """Validate a complete profile without connecting or changing devices."""
        data = plain(value)
        version = data.get("schema_version") if isinstance(data, dict) else None
        if type(version) is not int or version not in (1, 2):
            raise ValueError("Unsupported instrument schema version")
        _fields(
            data,
            {
                "schema_version",
                "profile_id",
                "illumination_mode",
                "stage",
                "daq",
                "motion",
                "timing",
                "native",
            }
            | ({"camera"} if version == 1 else {"paths", "interleaving"}),
            "continuous_slab",
        )
        if not isinstance(data["profile_id"], str) or not data["profile_id"].strip():
            raise ValueError("Instrument profile needs a name")
        if data["illumination_mode"] != "scope_only":
            raise ValueError(
                "Real illumination requires independent gate qualification"
            )
        stage = data["stage"]
        _fields(
            stage,
            {"adapter", "axes", "encoder_output", "encoder_counts_per_mm"}
            | (
                {"fixed_height_um", "adapter_settings"} & set(stage)
                if isinstance(stage, dict)
                else set()
            ),
            "stage",
        )
        if "fixed_height_um" in stage:
            height = stage["fixed_height_um"]
            if (
                isinstance(height, bool)
                or not isinstance(height, (int, float))
                or not math.isfinite(height)
            ):
                raise ValueError("stage.fixed_height_um must be finite")
        if "adapter_settings" in stage and not isinstance(
            stage["adapter_settings"], dict
        ):
            raise ValueError("stage.adapter_settings must be a mapping")
        _fields(stage["axes"], {"fast", "slow", "height"}, "stage.axes")
        axes = list(stage["axes"].values())
        if (
            any(not isinstance(a, str) or not a.strip() for a in axes)
            or len(set(axes)) != 3
        ):
            raise ValueError("Stage roles require three distinct logical axes")
        for field in ("adapter", "encoder_output"):
            if not isinstance(stage[field], str) or not stage[field].strip():
                raise ValueError(f"stage.{field} is required")
        _positive(stage["encoder_counts_per_mm"], "encoder_counts_per_mm")
        if version == 1:
            _validate_camera(data["camera"])
        motion = data["motion"]
        _fields(
            motion,
            {
                "acceleration_ms",
                "extra_margin_um",
                "return_speed_um_s",
                "row_speed_um_s",
                "height_speed_um_s",
                "max_height_span_um",
                "max_frames",
                "max_native_rows",
                "axis_max_span_um",
            },
            "motion",
        )
        for key, number in motion.items():
            if key != "axis_max_span_um":
                _positive(number, key)
        if not isinstance(motion["axis_max_span_um"], dict):
            raise ValueError("axis_max_span_um must map physical axes to travel spans")
        for axis, limit in motion["axis_max_span_um"].items():
            if not isinstance(axis, str) or not axis.strip():
                raise ValueError(
                    "Physical axis travel policy needs explicit axis names"
                )
            _positive(limit, "physical axis maximum span")
        for key in ("max_frames", "max_native_rows"):
            if type(motion[key]) is not int or motion[key] < 2:
                raise ValueError(f"{key} must be an integer >= 2")
        if motion["max_height_span_um"] > 2000:
            raise ValueError(
                "Current physical qualification limits height travel to 2 mm"
            )
        timing = data["timing"]
        _fields(timing, {"operating_points"}, "timing")
        if (
            not isinstance(timing["operating_points"], list)
            or not timing["operating_points"]
        ):
            raise ValueError("At least one verified operating point is required")
        for index, point in enumerate(timing["operating_points"]):
            fields = {"spacing_um", "nominal_interval_ms", "speed_um_s", "exposure_ms"}
            if version == 2 and isinstance(point, dict):
                fields.update(
                    set(point)
                    & {
                        "phase_fraction",
                        "minimum_period_ns",
                        "path_a_active_ns",
                        "path_b_active_ns",
                    }
                )
            _fields(point, fields, "operating point")
            for key, number in point.items():
                _positive(number, key)
            if (
                point["spacing_um"] / point["speed_um_s"] * 1000
                < point["nominal_interval_ms"] - 1e-6
            ):
                raise ValueError(
                    "Actual interval cannot be shorter than requested interval"
                )
            if point.get("phase_fraction", 0) >= 1:
                raise ValueError("Operating point phase_fraction must be below one")
            for key in ("minimum_period_ns", "path_a_active_ns", "path_b_active_ns"):
                if key in point and type(point[key]) is not int:
                    raise ValueError(f"{key} must be integer nanoseconds")
            if (
                point.get("minimum_period_ns", 0)
                > point["spacing_um"] / point["speed_um_s"] * 1e9
            ):
                raise ValueError("Minimum period cannot exceed the operating period")
            for previous in timing["operating_points"][:index]:
                if (
                    math.isclose(
                        point["spacing_um"], previous["spacing_um"], abs_tol=1e-8
                    )
                    and math.isclose(
                        point["exposure_ms"], previous["exposure_ms"], abs_tol=1e-9
                    )
                    and any(
                        math.isclose(a, b, abs_tol=1e-7)
                        for a in (
                            1000 / point["nominal_interval_ms"],
                            point["speed_um_s"] / point["spacing_um"],
                        )
                        for b in (
                            1000 / previous["nominal_interval_ms"],
                            previous["speed_um_s"] / previous["spacing_um"],
                        )
                    )
                ):
                    raise ValueError("Indistinguishable timing operating points")
        daq = data["daq"]
        daq_fields = {"devices", "program"}
        if version == 2:
            daq_fields = {
                "devices",
                "encoder_terminal",
                "position",
                "illumination_line",
                "inhibit_line",
            }
            if isinstance(daq, dict) and "scope_illumination" in daq:
                daq_fields.add("scope_illumination")
        _fields(daq, daq_fields, "daq")
        if not isinstance(daq["devices"], dict) or not daq["devices"]:
            raise ValueError("NI device identities are required")
        for alias, identity in daq["devices"].items():
            _fields(
                identity,
                {"name", "product_type", "serial_number"},
                f"daq.devices.{alias}",
            )
            if any(
                not isinstance(identity[k], str) or not identity[k]
                for k in ("name", "product_type")
            ):
                raise ValueError("NI device name and model required")
            if (
                type(identity["serial_number"]) is not int
                or identity["serial_number"] <= 0
            ):
                raise ValueError("NI serial_number must be a positive integer")
        if len({v["serial_number"] for v in daq["devices"].values()}) != len(
            daq["devices"]
        ):
            raise ValueError("Duplicate NI physical device identity")
        if len({v["name"].lower() for v in daq["devices"].values()}) != len(
            daq["devices"]
        ):
            raise ValueError("NI device names must be distinct")
        if len({k.lower() for k in daq["devices"]}) != len(daq["devices"]):
            raise ValueError("NI aliases must be distinct ignoring case")
        if version == 2:
            _validate_paths(data)
            _dual_wiring(data)
            return cls(
                json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
            )
        # Program paths use logical device aliases; the resolver substitutes names.
        program = EncoderProgram.from_dict(daq["program"])
        if {v.role for v in program.counters} != {
            "position",
            "frame_launch",
            "camera_exposure",
        }:
            raise ValueError(
                "Physical acquisition requires all three independent monitors"
            )
        for point in timing["operating_points"]:
            if point["nominal_interval_ms"] * 1e6 < max(
                program.minimum_trigger_interval_ns, program.camera_min_interval_ns
            ):
                raise ValueError(
                    "Operating point violates declared DAQ/camera minimum interval"
                )
        for resource in program.resources:
            if resource.split("/")[0] not in {a.lower() for a in daq["devices"]}:
                raise ValueError(f"Undeclared DAQ device in {resource}")
        if any(
            any(v != 0 for v in ao.samples) or ao.safe_voltage != 0
            for ao in program.ao_channels
        ):
            raise ValueError("Scope-only profiles require flat, unwired zero-volt AO")
        if data["native"] is not None:
            from navigate.model.devices.daq.ni_native_raster import (
                NativeReceiverRouting,
            )

            NativeReceiverRouting.from_dict(data["native"])
        result = cls(
            json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
        )
        # Also detect native/ordinary resource conflicts offline.
        result.program(2, native=data["native"] is not None)
        return result

    def to_dict(self) -> dict[str, Any]:
        """Return an independent editable copy."""
        return json.loads(self.configuration_json)

    def paths_for(self, mode: str) -> tuple[dict[str, Any], ...]:
        """Return detached camera paths in their configured trigger order."""
        data = self.to_dict()
        if data["schema_version"] != 2:
            raise ValueError(
                "Named camera paths require an instrument schema v2 profile"
            )
        if mode == "interleaved":
            names = data["interleaving"]["order"]
        elif mode in ("path_a", "path_b"):
            names = [mode]
        else:
            raise ValueError("Select path_a, path_b or interleaved")
        return tuple(data["paths"][key] for key in names)

    @classmethod
    def from_pair_dict(cls, data: dict[str, Any]) -> SlabInstrument:
        """Validate a dedicated pair profile offline, including its schema."""
        profile = cls.from_dict(data)
        profile.paths_for("interleaved")
        return profile

    def require_quest_pair(self) -> None:
        """Restrict physical pairing to the commissioned wiring and timing."""
        from importlib.resources import files
        import yaml

        source = files("navigate.config").joinpath("slab_instrument_quest_pair.yml")
        template = yaml.safe_load(source.read_text(encoding="utf-8"))
        data = self.to_dict()
        if "scope_illumination" in data["daq"]:
            template["daq"]["scope_illumination"] = QUEST_SCOPE_ILLUMINATION
        # Names are installation-specific. Serial/model matching is mandatory
        # in resolved(), and all routing and identity fields remain pinned.
        for alias, identity in template["daq"]["devices"].items():
            if alias in data["daq"]["devices"]:
                identity["name"] = data["daq"]["devices"][alias]["name"]
        # Travel budgets are installation policy. Keep the Z guard mandatory
        # even when an installation permits multiple specimen heights.
        motion = data["motion"]
        # Allow smaller installation-specific budgets, including legacy
        # 600-pair profiles. The Tiger count is per row, not per batch.
        from navigate.model.slab_device_interfaces import stage_line_limit

        line_limit = stage_line_limit(template["stage"])
        if motion["max_frames"] >= 2 and (
            line_limit is None
            or motion["max_frames"]
            <= line_limit * template["motion"]["max_native_rows"]
        ):
            template["motion"]["max_frames"] = motion["max_frames"]
        height = motion["max_height_span_um"]
        if 1 < height <= 2000 and motion["axis_max_span_um"] == {"Z": height}:
            template["motion"].update(
                max_height_span_um=height, axis_max_span_um={"Z": height}
            )
        if data != template:
            raise ValueError(
                "Other dual-path profiles are synthetic only. Install the qualified Quest pair profile."
            )

    def require_physical(self) -> None:
        """Keep synthetic-only wiring out of the physical execution pipeline."""
        if self.to_dict()["schema_version"] != 1:
            raise ValueError(
                "Dual-path profiles are synthetic only. Physical acquisition "
                "requires separate qualification"
            )

    @property
    def fingerprint(self) -> str:
        """Return the exact profile identity for preview and metadata."""
        return hashlib.sha256(self.configuration_json.encode()).hexdigest()

    def operating_point(
        self, rate_hz: float, exposure_ms: float, *, spacing_um: float
    ) -> dict[str, float]:
        """Select an explicit commissioned timing point.

        Parameters
        ----------
        rate_hz : float
            Requested nominal rate or a previously normalized achievable rate.
        exposure_ms : float
            Common exposure used by the selected camera.
        spacing_um : float
            Mechanical spacing after calibration and encoder-grid rounding.
        """
        _positive(rate_hz, "frame rate")
        _positive(spacing_um, "mechanical encoder spacing")
        matches = [
            p
            for p in self.to_dict()["timing"]["operating_points"]
            if math.isclose(spacing_um, p["spacing_um"], abs_tol=1e-8)
            and math.isclose(exposure_ms, p["exposure_ms"], abs_tol=1e-9)
            and any(
                math.isclose(rate_hz, rate, abs_tol=1e-7)
                for rate in (
                    1000 / p["nominal_interval_ms"],
                    p["speed_um_s"] / p["spacing_um"],
                )
            )
        ]
        if len(matches) != 1:
            raise ValueError(
                "Select one configured operating point (spacing, interval and exposure); unqualified timing is blocked"
            )
        return matches[0]

    def resolved(self, inventory: list[dict[str, Any]]) -> SlabInstrument:
        """Resolve NI names by serial/model, rejecting simulated or ambiguous matches."""
        data = self.to_dict()
        if data["schema_version"] == 2:
            self.require_quest_pair()
        else:
            self.require_physical()
        for identity in data["daq"]["devices"].values():
            matches = [
                d
                for d in inventory
                if d["serial_number"] == identity["serial_number"]
                and d["product_type"] == identity["product_type"]
                and d.get("is_simulated") is False
            ]
            if len(matches) != 1:
                raise ValueError(
                    f"NI identity missing or ambiguous: {identity['product_type']} serial {identity['serial_number']}"
                )
            identity["name"] = matches[0]["name"]
        return self.from_dict(data)

    def program(self, frames: int, *, native: bool = False) -> EncoderProgram:
        """Compile declared aliases to physical NI terminals for one capture epoch."""
        self.require_physical()
        data = self.to_dict()
        names = {
            alias.lower(): item["name"]
            for alias, item in data["daq"]["devices"].items()
        }

        def substitute(value: Any) -> Any:
            if isinstance(value, dict):
                return {k: substitute(v) for k, v in value.items()}
            if isinstance(value, list):
                return [substitute(v) for v in value]
            if isinstance(value, str) and "/" in value:
                prefix, _, suffix = value.lstrip("/").partition("/")
                if prefix.lower() not in names:
                    raise ValueError(f"Undeclared routing device: {prefix}")
                return (
                    ("/" if value.startswith("/") else "")
                    + names[prefix.lower()]
                    + "/"
                    + suffix
                )
            return value

        program = substitute(data["daq"]["program"])
        program["expected_frames"] = frames
        if native:
            if data["native"] is None:
                raise ValueError("This instrument has no native row-boundary receiver")
            from navigate.model.devices.daq.ni_native_raster import NativeEncoderProgram

            program["native_line_receiver"] = substitute(data["native"])
            return NativeEncoderProgram.from_dict(program)
        return EncoderProgram.from_dict(program)

    def wiring(self) -> list[dict[str, str]]:
        """Render signal roles from the same routing used for task creation."""
        data = self.to_dict()
        if data["schema_version"] == 2:
            return _dual_wiring(data)
        p = self.program(2)
        rows = [
            {"signal": "Encoder waveform input", "terminal": p.encoder_terminal},
            {
                "signal": "Inhibit request (not an independent qualified gate)",
                "terminal": p.inhibit_line,
            },
        ]
        rows.extend(
            {"signal": v.role + " output", "terminal": v.line} for v in p.pulses
        )
        rows.extend(
            {"signal": v.role + " monitor", "terminal": f"{v.terminal} → {v.counter}"}
            for v in p.counters
        )
        if data["native"] is not None:
            rows.append(
                {
                    "signal": "Native row SYNC",
                    "terminal": self.program(2, native=True).receiver.sync_input,
                }
            )
        return rows
