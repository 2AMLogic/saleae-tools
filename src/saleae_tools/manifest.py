"""Offline check results appended to a completed run's ``run.json``.

``session.run_session`` writes the manifest and says whether acquisition and
export completed. This module only ever adds to its ``checks`` list, so a
copied run directory also says which offline assertions its exports passed or
failed. Stdlib-only, like the checks themselves.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from saleae_tools import __version__

MANIFEST = "run.json"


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


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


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


@dataclass(frozen=True)
class Recorder:
    """One check result waiting to be appended to a completed run's manifest."""

    run: Path
    verb: str
    profile: str | None
    inputs: list[dict[str, str]]

    @property
    def path(self) -> Path:
        return self.run / MANIFEST

    @classmethod
    def open(cls, verb: str, inputs: dict[str, Path], profile: str | None = None) -> Recorder:
        """Accept ``inputs`` (role -> export file) as the artifacts of one completed run.

        Raises ValueError unless they sit in one directory whose ``run.json`` is
        a completed version-1 manifest that hashed each of them as it is now, so
        a recorded result always describes the bytes listed under ``artifacts``.
        Nothing is written here.
        """
        directories = {path.parent.resolve() for path in inputs.values()}
        if len(directories) != 1:
            raise ValueError("--record needs every input in one run directory")
        run = next(iter(inputs.values())).parent
        manifest = load_completed(run)
        artifacts = manifest.get("artifacts")
        hashed = {
            a["file"]: a.get("sha256")
            for a in (artifacts if isinstance(artifacts, list) else [])
            if isinstance(a, dict) and isinstance(a.get("file"), str)
        }
        entries = []
        for role, path in inputs.items():
            if path.name not in hashed:
                raise ValueError(f"{path.name} is not an artifact listed in {run / MANIFEST}")
            try:
                digest = _sha256(path)
            except OSError as e:
                raise ValueError(f"cannot read {path}: {e}") from e
            if digest != hashed[path.name]:
                raise ValueError(
                    f"{path} no longer matches its sha256 in {run / MANIFEST}; "
                    "the export changed after the run"
                )
            entries.append({"role": role, "file": path.name, "sha256": digest})
        return cls(run, verb, profile, entries)

    def append(self, passed: bool, settings: dict[str, object]) -> None:
        """Add this check's verdict to the manifest, keeping every earlier field and entry.

        The manifest is read again here, then replaced in one rename. Raises
        ValueError or OSError, leaving the file as it was, when that cannot be
        done. Appends from concurrent processes are not serialized.
        """
        manifest = load_completed(self.run)
        record = {
            "verb": self.verb,
            "passed": passed,
            "recorded_at": datetime.now(UTC).isoformat(),
            "saleae_tools_version": __version__,
            "profile": self.profile,
            "inputs": self.inputs,
            "settings": settings,
        }
        manifest["checks"] = [*manifest.get("checks", []), record]
        # allow_nan=False: a setting that is not a finite number is refused
        # (ValueError) rather than written as a NaN no other JSON reader accepts.
        _replace(self.path, json.dumps(manifest, indent=2, allow_nan=False) + "\n")
