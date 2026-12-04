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

from navigate.model.devices.daq.encoder_program import EncoderProgram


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


@dataclass(frozen=True)
class SlabInstrument:
    """Immutable validated profile; serialize only explicit, versioned settings."""

    configuration_json: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> SlabInstrument:
        """Validate a complete profile without connecting or changing devices."""
        data = plain(value)
        _fields(
            data,
            {
                "schema_version",
                "profile_id",
                "illumination_mode",
                "stage",
                "camera",
                "daq",
                "motion",
                "timing",
                "native",
            },
            "continuous_slab",
        )
        if type(data["schema_version"]) is not int or data["schema_version"] != 1:
            raise ValueError("Unsupported instrument schema version")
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
        camera = data["camera"]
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
            _fields(
                point,
                {"spacing_um", "nominal_interval_ms", "speed_um_s", "exposure_ms"},
                "operating point",
            )
            for key, number in point.items():
                _positive(number, key)
            if (
                point["spacing_um"] / point["speed_um_s"] * 1000
                < point["nominal_interval_ms"] - 1e-6
            ):
                raise ValueError(
                    "Actual interval cannot be shorter than requested interval"
                )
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
        _fields(daq, {"devices", "program"}, "daq")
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
        if self.to_dict()["native"] is not None:
            rows.append(
                {
                    "signal": "Native row SYNC",
                    "terminal": self.program(2, native=True).receiver.sync_input,
                }
            )
        return rows
