"""Offline check results appended to a completed run's ``run.json``.

``session.run_session`` writes the manifest and says whether acquisition and
export completed. This module only ever adds to its ``checks`` list, so a
copied run directory also says which offline assertions its exports passed or
failed. Stdlib-only, like the checks themselves.

Two guarantees, both about what a recorded verdict means:

* It describes the bytes that were decoded. ``Recorder.read_bytes`` reads
  each export once and what is decoded is that same hashed read, so the digest kept
  with a verdict cannot belong to a different file than the one checked.
* No acknowledged result is lost. Each append reads, extends and replaces
  ``run.json`` while holding a lock that every process recording into that run
  takes, so concurrent checks add their entries one after another.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from saleae_tools import __version__
from saleae_tools.binexport import DigitalExport, parse_digital

if sys.platform == "win32":  # pragma: no cover
    import msvcrt
else:
    import fcntl

MANIFEST = "run.json"
# How long an append waits for another process that is recording into the same
# run. The lock is held for one read, one small write and one rename.
LOCK_WAIT_S = 10.0


def load_completed(run: Path) -> dict[str, Any]:
    """The manifest of a completed run; ValueError says why it cannot take a result."""
    path = run / MANIFEST
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"{path} does not exist; --record needs a run directory") from None
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read {path}: {e}") from e
    if not isinstance(manifest, dict):
        raise ValueError(f"{path} is not a run manifest")
    if manifest.get("schema_version") != 1:
        raise ValueError(f"{path}: unsupported schema_version {manifest.get('schema_version')!r}")
    if manifest.get("status") != "complete":
        raise ValueError(
            f"{path}: run status is {manifest.get('status')!r}, not 'complete'; "
            "only a completed run takes a check result"
        )
    if not isinstance(manifest.get("checks", []), list):
        raise ValueError(f"{path}: checks is not a list")
    return manifest


def _artifact_hashes(manifest: dict[str, Any]) -> dict[str, object]:
    """File name -> the SHA-256 the manifest lists for that artifact."""
    artifacts = manifest.get("artifacts")
    return {
        a["file"]: a.get("sha256")
        for a in (artifacts if isinstance(artifacts, list) else [])
        if isinstance(a, dict) and isinstance(a.get("file"), str)
    }


def _try_lock(fd: int) -> bool:
    """Take the exclusive lock on ``fd`` unless another process holds it (then False)."""
    try:
        if sys.platform == "win32":  # pragma: no cover
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    """Hold the lock that serializes every process updating ``path``.

    The lock is on a ``.<name>.lock`` file beside ``path``, because replacing
    ``path`` would move the lock off the file others are waiting on. The file is
    left in place: removing it while a waiter holds it open would let a third
    process lock a different file of the same name. The operating system drops
    the lock when its holder exits, so a killed check never blocks the next one.
    Raises TimeoutError (an OSError) when another process holds it for
    ``LOCK_WAIT_S``.
    """
    fd = os.open(path.with_name(f".{path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o666)
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"another process has held the lock on {path} for {LOCK_WAIT_S:g}s"
                )
            time.sleep(0.01)
        try:
            yield
        finally:
            if sys.platform == "win32":  # pragma: no cover - not dropped at once by close()
                with suppress(OSError):
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)  # on POSIX this releases the flock


def _replace(path: Path, text: str) -> None:
    """Write ``text`` beside ``path`` and rename it into place.

    A write that fails part way leaves the previous file whole. A read-only
    ``path`` is refused first, because its mode would not stop the rename.
    """
    if not os.access(path, os.W_OK):
        raise PermissionError(errno.EACCES, "file is read-only", str(path))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


@dataclass
class Recorder:
    """One check result waiting to be appended to a completed run's manifest.

    ``paths`` maps each role to the export the check reads for it; ``listed`` is
    what the manifest hashed. ``read_digital`` fills ``digests`` from the bytes
    it decodes, and ``append`` records those digests.
    """

    run: Path
    verb: str
    profile: str | None
    paths: dict[str, Path]
    listed: dict[str, object]
    digests: dict[str, str] = field(default_factory=dict)

    @property
    def path(self) -> Path:
        return self.run / MANIFEST

    @classmethod
    def open(cls, verb: str, inputs: dict[str, Path], profile: str | None = None) -> Recorder:
        """Accept ``inputs`` (role -> export file) as artifacts of one completed run.

        Raises ValueError unless they sit in one directory whose ``run.json`` is
        a completed version-1 manifest that lists each of them. Nothing is read
        from the exports or written here.
        """
        directories = {path.parent.resolve() for path in inputs.values()}
        if len(directories) != 1:
            raise ValueError("--record needs every input in one run directory")
        run = next(iter(inputs.values())).parent
        listed = _artifact_hashes(load_completed(run))
        for path in inputs.values():
            if path.name not in listed:
                raise ValueError(f"{path.name} is not an artifact listed in {run / MANIFEST}")
        return cls(run, verb, profile, dict(inputs), listed)

    def read_digital(self, role: str) -> DigitalExport:
        """Decode the export for ``role``, keeping the digest of the bytes decoded."""
        return parse_digital(self.read_bytes(role), self.paths[role])

    def read_bytes(self, role: str) -> bytes:
        """The bytes of the export for ``role``, keeping their digest.

        The file is read once: the SHA-256 and whatever the caller decodes both
        come from that read, so a file replaced while the check runs cannot be
        hashed as one export and decoded as another. Raises ValueError, before
        anything is decoded, unless the bytes are the ones the manifest hashed.
        """
        path = self.paths[role]
        try:
            data = path.read_bytes()
        except OSError as e:
            raise ValueError(f"cannot read {path}: {e}") from e
        digest = hashlib.sha256(data).hexdigest()
        if digest != self.listed[path.name]:
            raise ValueError(
                f"{path} no longer matches its sha256 in {self.path}; "
                "the export changed after the run"
            )
        self.digests[role] = digest
        return data

    def append(self, passed: bool, settings: dict[str, object]) -> None:
        """Add this check's verdict to the manifest, keeping every earlier field and entry.

        Under the run's lock, the manifest is read again, must still list the
        digests that were decoded, and is replaced in one rename. Raises
        ValueError or OSError, leaving the file as it was, when that cannot be
        done, including when another process holds the lock too long.
        """
        with _exclusive(self.path):
            manifest = load_completed(self.run)
            listed = _artifact_hashes(manifest)
            inputs = []
            for role, path in self.paths.items():
                digest = self.digests.get(role)
                if digest is None:
                    raise ValueError(f"the {role} export was not read; nothing to record")
                if listed.get(path.name) != digest:
                    raise ValueError(
                        f"{path.name} as decoded does not match its sha256 in {self.path} now; "
                        "the manifest changed during the check"
                    )
                inputs.append({"role": role, "file": path.name, "sha256": digest})
            record = {
                "verb": self.verb,
                "passed": passed,
                "recorded_at": datetime.now(UTC).isoformat(),
                "saleae_tools_version": __version__,
                "profile": self.profile,
                "inputs": inputs,
                "settings": settings,
            }
            manifest["checks"] = [*manifest.get("checks", []), record]
            # allow_nan=False: a setting that is not a finite number is refused
            # (ValueError) rather than written as a NaN no other JSON reader accepts.
            _replace(self.path, json.dumps(manifest, indent=2, allow_nan=False) + "\n")
