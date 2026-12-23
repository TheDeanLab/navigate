"""Subprocess death must release only its own mirror and scratch files."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from navigate.tools.slab_mirror import SlabMirror, _transfer_lock
from test.model.test_slab_reader import acquire


@pytest.mark.parametrize("where", ["manifest", "pixels", "validation"])
def test_restart_after_hard_kill(tmp_path: Path, where: str) -> None:
    source, _ = acquire(tmp_path)
    dest = tmp_path / "copy"
    mirror = SlabMirror(source, dest)
    script = """
import os,sys
from pathlib import Path
from navigate.tools import slab_mirror as mod
source,dest,where=sys.argv[1:]
original=mod._hash
def simulate_kill(path):
    pixel = where == 'pixels' and path.parent.name == 'pixels'
    if path.name.startswith('.transfer-') and (where == 'manifest' or pixel):
        os._exit(42)
    return original(path)
mod._hash=simulate_kill
if where == 'validation':
    mod._verify_attempts = lambda *args: os._exit(42)
mod.SlabMirror(Path(source),Path(dest)).step()
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(source), str(dest), where],
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        },
        timeout=60,
    )
    assert proc.returncode == 42
    assert not dest.exists()
    assert not (mirror.staging / ".slab-owner").exists()
    assert bool(list(mirror.staging.rglob(".transfer-*"))) == (where != "validation")
    with _transfer_lock(mirror.staging):
        with pytest.raises(FileExistsError):
            SlabMirror(source, dest).step()
    assert SlabMirror(source, dest).step()
    assert not list(dest.rglob(".transfer-*"))


def test_legacy_owner_and_foreign_files_preserved(tmp_path: Path) -> None:
    src, _ = acquire(tmp_path)
    mirror = SlabMirror(src, tmp_path / "dest")
    lock = tmp_path / ".dest.incoming.lock"
    lock.write_text("1234")
    with pytest.raises(FileExistsError):
        mirror.step()
    assert lock.read_text() == "1234"
    lock.unlink()
    mirror.staging.mkdir()
    marker = mirror.staging / ".transfer-not-ours"
    marker.write_text("keep")
    with pytest.raises(ValueError, match="matching acquisition"):
        mirror.step()
    assert marker.read_text() == "keep"
