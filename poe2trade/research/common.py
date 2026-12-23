"""Small deterministic manifest and filesystem primitives."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import uuid4


def fs_path(path, platform=None):
    """Return a path the OS can open even past the Windows MAX_PATH limit.

    Bundle paths (64-char build dir + descriptive artifact names) can exceed
    260 chars under deep roots; Win32 then reports the file as missing. The
    ``\\\\?\\`` prefix lifts the limit for stdlib IO. No-op off Windows, and
    only applied at IO points so path identities stay in normal form.
    """
    path = Path(path)
    if (platform or sys.platform) != "win32":
        return path
    text = str(path)
    if text.startswith("\\\\?\\") or not PureWindowsPath(text).is_absolute():
        return path
    return Path("\\\\?\\" + text.replace("/", "\\"))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def sha256(path):
    result = hashlib.sha256()
    with fs_path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise ValueError(f"Invalid dataset/category identifier: {value!r}")
    return value


def under(root, relative):
    """Reject traversal, Windows paths and symlinks outside the trusted root."""
    if not isinstance(relative, str) or "\\" in relative or ":" in relative:
        raise ValueError("Invalid artifact path")
    path = PurePosixPath(relative)
    if path.is_absolute() or not path.parts or any(p in {"..", "."} for p in path.parts):
        raise ValueError("Invalid artifact path")
    root = Path(root).resolve()
    target = root.joinpath(*path.parts).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("Artifact path escapes its root")
    return target


def read_json(path):
    return json.loads(fs_path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-" + uuid4().hex[:8])
    try:
        temporary.write_bytes(canonical(value) + b"\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
