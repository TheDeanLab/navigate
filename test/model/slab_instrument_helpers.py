"""Explicit bench fixtures; production acquisition never defaults to this profile."""

from pathlib import Path
import yaml
from navigate.config.slab_instrument import SlabInstrument


def instrument():
    return SlabInstrument.from_dict(
        yaml.safe_load(
            (
                Path(__file__).parents[2]
                / "src/navigate/config/slab_instrument_example.yml"
            ).read_text()
        )
    )


def inventory():
    return [
        {**value, "is_simulated": False}
        for value in instrument().to_dict()["daq"]["devices"].values()
    ]


def instrument_configuration():
    return {"microscope": "test", "profile": instrument().to_dict()}


def configured_service(factory, **kwargs):
    from navigate.model.slab_acquisition import SlabAcquisitionService

    def wrapped(settings):
        backend = factory(settings)
        backend.instrument = instrument()
        context = backend.confirmed_context
        backend.confirmed_context = lambda: {
            **context(),
            "instrument_fingerprint": backend.instrument.fingerprint,
        }
        return backend

    return SlabAcquisitionService(
        physical_backend_factory=wrapped,
        instrument_configuration=instrument_configuration,
        **kwargs,
    )
