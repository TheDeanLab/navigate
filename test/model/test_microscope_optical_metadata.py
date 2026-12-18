"""Instrument optical defaults are metadata, never device startup requests."""

from navigate.model.microscope import Microscope
from test.controller.sub_controllers.test_continuous_slab import nominal_optics


def test_optical_configuration_does_not_create_a_device(dummy_model, capsys):
    name = dummy_model.active_microscope_name
    microscope_config = dummy_model.configuration["configuration"]["microscopes"][name]
    document = nominal_optics()
    microscope_config["slab_optical_geometry"] = document
    try:
        microscope = Microscope(name, dummy_model.configuration, {}, is_synthetic=True)
        assert (
            "Device slab_optical_geometry could not be loaded"
            not in capsys.readouterr().out
        )
        assert microscope_config["slab_optical_geometry"] == document
        assert microscope.camera is not None and microscope.stages_list
    finally:
        del microscope_config["slab_optical_geometry"]
