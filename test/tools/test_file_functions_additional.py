import os
from pathlib import Path

import pytest
import yaml

from navigate.tools import file_functions


def _base_saving_settings(root_directory):
    return {
        "root_directory": str(root_directory),
        "user": "Test User",
        "tissue": "Brain",
        "celltype": "Neuron",
        "prefix": "Cell_",
    }


def test_create_save_path_with_multichannel_labels(tmp_path):
    saving_settings = _base_saving_settings(tmp_path)
    saving_settings.update(
        {
            "label_561nm": "",
            "label_488nm": "GFP",
        }
    )

    save_directory = file_functions.create_save_path(saving_settings)

    # Empty label values should keep the wavelength token only.
    assert "488nm_gfp_561nm" in save_directory
    assert saving_settings["save_directory"] == save_directory
    assert len(saving_settings["date"]) == 8


def test_save_yaml_file_restores_previous_content_on_failure(tmp_path, monkeypatch):
    target_file = tmp_path / "experiment.yml"
    original_content = '{"existing": true}'
    target_file.write_text(original_content)

    def raise_dumps(*args, **kwargs):
        raise RuntimeError("forced serialization failure")

    monkeypatch.setattr(file_functions.json, "dumps", raise_dumps)

    result = file_functions.save_yaml_file(str(tmp_path), {"new": "value"})

    assert result is False
    assert target_file.read_text() == original_content


def test_write_to_yaml_handles_nested_dicts_and_lists(tmp_path):
    output = tmp_path / "out.yml"
    content = {
        "b": 2,
        "a": {"z": 1, "y": 0},
        "simple_list": [1, 2],
        "complex_list": [{"k": "v"}],
        "": "empty key",
    }

    file_functions.write_to_yaml(content, str(output))
    text = output.read_text()

    assert file_functions.load_yaml_file(str(output)) == content
    assert text.index("a:\n") < text.index("b: 2\n")
    assert text.index("  y: 0\n") < text.index("  z: 1\n")


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-12",
        "",
        None,
        "None",
        "null",
        "true",
        "yes",
        "0123",
        "1.0",
        "text: with # punctuation",
        "two\nlines",
        "µm",
        True,
        False,
        1,
        1.5,
        [],
        {},
        [None, "", {"date": "2026-12-12"}],
        [[1, 2], []],
    ],
)
def test_write_to_yaml_preserves_scalar_and_collection_types(tmp_path, value):
    path = tmp_path / "configuration.yaml"
    original = {"value": value}
    file_functions.write_to_yaml(original, str(path))
    restored = file_functions.load_yaml_file(str(path))
    assert restored == original
    assert type(restored["value"]) is type(value)


def test_write_to_yaml_serialization_failure_preserves_existing_file(tmp_path):
    path = tmp_path / "configuration.yaml"
    previous = b"existing: true\n"
    path.write_bytes(previous)
    with pytest.raises(yaml.representer.RepresenterError):
        file_functions.write_to_yaml({"unsupported": object()}, str(path))
    assert path.read_bytes() == previous


def test_delete_folder_ignores_permission_and_os_errors(monkeypatch):
    calls = []
    root = str(Path("/tmp/fake_locked_root"))

    monkeypatch.setattr(
        file_functions.os,
        "walk",
        lambda top, topdown=False: [(top, ["locked_dir"], ["locked_file"])],
    )

    def fake_remove(path):
        calls.append(("remove", path))
        raise PermissionError("simulated lock")

    def fake_rmdir(path):
        calls.append(("rmdir", path))
        raise OSError("simulated lock")

    monkeypatch.setattr(file_functions.os, "remove", fake_remove)
    monkeypatch.setattr(file_functions.os, "rmdir", fake_rmdir)

    # Should swallow exceptions and finish cleanly.
    file_functions.delete_folder(root)

    assert ("remove", os.path.join(root, "locked_file")) in calls
    assert ("rmdir", os.path.join(root, "locked_dir")) in calls
    assert ("rmdir", root) in calls
