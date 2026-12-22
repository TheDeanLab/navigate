# Copyright (c) 2021-2026 The University of Texas Southwestern Medical Center.
# All rights reserved. See LICENSE.md for license terms.
"""Copy committed raw strips to a mounted filesystem outside the acquisition process."""

from __future__ import annotations

import argparse
import hashlib
import math
import os
from pathlib import Path
import time
from uuid import uuid4

from navigate.model.slab_manifest import (
    _attempt_path,
    _metadata_hashes,
    _read_json,
    _verify_complete,
    load_slab_manifest,
)
from navigate.model.slab_reader import open_saved_slab


def _hash(path: Path) -> bytes:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.digest()


def _copy(source: Path, target: Path) -> None:
    """Check reused files and read back new ones before publication."""
    if source.is_symlink() or not source.is_file() or target.is_symlink():
        raise ValueError("Transfer requires regular files")
    if target.exists():
        if not target.is_file() or _hash(target) != _hash(source):
            raise ValueError(f"Existing transfer differs at {target}")
        return
    temporary = target.with_name(f".transfer-{uuid4().hex}")
    digest = hashlib.sha256()
    try:
        with source.open("rb") as reader, temporary.open("xb") as writer:
            for block in iter(lambda: reader.read(1024 * 1024), b""):
                writer.write(block)
                digest.update(block)
            writer.flush()
            os.fsync(writer.fileno())
        if _hash(temporary) != digest.digest():
            raise IOError(f"Transfer verification failed at {target}")
        temporary.rename(target)
    finally:
        temporary.unlink(missing_ok=True)


class SlabMirror:
    """Follow immutable attempts without locking the acquisition or copying open frames.

    Parameters
    ----------
    source : pathlib.Path
        Acquisition directory. Its first journal must already exist.
    destination : pathlib.Path
        New run directory under an existing mounted destination. Its sibling
        staging directory must be on the same filesystem for atomic rename.
    """

    def __init__(self, source: Path, destination: Path) -> None:
        self.source = source.resolve(strict=True)
        if destination.is_symlink():
            raise ValueError("Destination cannot be symbolic")
        self.destination = destination.parent.resolve(strict=True) / destination.name
        if (
            not destination.name
            or self.source == self.destination
            or self.source in self.destination.parents
            or self.destination in self.source.parents
        ):
            raise ValueError("Choose a separate destination outside the acquisition")
        self.staging = self.destination.with_name("." + destination.name + ".incoming")
        if self.staging == self.source or self.staging in self.source.parents:
            raise ValueError("Staging must be outside the acquisition")
        self.copied: set[str] = set()
        self.identity = load_slab_manifest(self.source).identity_hash

    def step(self) -> bool:
        """Transfer newly closed attempts. Return true only after final publication."""
        if self.destination.exists() or self.destination.is_symlink():
            raise FileExistsError(self.destination)
        if self.staging.is_symlink():
            raise ValueError("Symbolic staging directory")
        if (
            self.staging.exists()
            and not (self.staging / "slab_manifest.json").is_file()
        ):
            raise ValueError("Staging directory has no matching acquisition manifest")
        # Never displace another worker, even when the previous PID has died.
        lock = self.staging.with_name(self.staging.name + ".lock")
        with lock.open("x") as stream:
            stream.write(str(os.getpid()))
        try:
            self.staging.mkdir(exist_ok=True)
            complete = self._update()
            if complete:
                if self.destination.exists() or self.destination.is_symlink():
                    raise FileExistsError(self.destination)
                self.staging.rename(self.destination)
            return complete
        finally:
            lock.unlink()

    def _update(self) -> bool:
        manifest = load_slab_manifest(self.source)
        if manifest.identity_hash != self.identity:
            raise ValueError("Source identity changed during transfer")
        _copy(self.source / "slab_manifest.json", self.staging / "slab_manifest.json")
        complete = set()
        for attempt in manifest.attempts:
            if attempt.result is None:
                continue
            if attempt.result.cleanup_errors:
                raise ValueError("Unresolved acquisition cleanup")
            if attempt.execution_complete:
                complete.add(attempt.sweep_index)
            relative = attempt.relative_path
            if relative in self.copied:
                continue
            src = _attempt_path(self.source, relative)
            dst = _attempt_path(self.staging, relative)
            if attempt.execution_complete:
                _verify_complete(src, manifest, attempt)
            elif _metadata_hashes(src) != attempt.metadata_hashes:
                raise ValueError("Failed attempt metadata changed")
            dst.mkdir(parents=True, exist_ok=True)
            for path in src.rglob("*"):
                name = path.relative_to(src)
                target = _attempt_path(dst, str(name))
                if path.is_symlink():
                    raise ValueError("Symbolic attempt entry")
                if path.is_dir():
                    target.mkdir(exist_ok=True)
                else:
                    _copy(path, target)
            self.copied.add(relative)
        if (
            manifest.cancelled
            or len(complete) != len(manifest.plan.sweeps)
            or any(a.result is None for a in manifest.attempts)
            or (self.source / ".slab-owner").exists()
        ):
            return False
        result = self.source / "run_result.json"
        if not result.is_file() or _read_json(result).get("complete") is not True:
            return False
        _copy(result, self.staging / result.name)
        # Only transfer immutable session traces. The GUI writes its latest
        # convenience copy after releasing the acquisition lease.
        for evidence in self.source.glob("hardware-evidence-*.json"):
            _copy(evidence, self.staging / evidence.name)
        _copy(self.source / "slab_journal.json", self.staging / "slab_journal.json")
        with open_saved_slab(self.staging) as checked:
            if checked.manifest != manifest or not checked.source_complete:
                raise ValueError("Acquisition changed before publication")
        return True


def main(argv: list[str] | None = None) -> int:
    """Mirror once or wait for new durable attempts on an active acquisition."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--interval", type=float, default=10)
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval < 1:
        parser.error("Use a poll interval of at least one second")
    worker = SlabMirror(args.source, args.destination)
    while not worker.step():
        print(
            f"Staged {len(worker.copied)} closed attempts. Waiting for complete acquisition.",
            flush=True,
        )
        if not args.follow:
            return 1
        time.sleep(args.interval)
    print(f"Published verified raw acquisition at {worker.destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
