"""Private state files: directories 0700, files 0600, replaced atomically."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

DIR_MODE = 0o700
FILE_MODE = 0o600


def ensure_private_dir(path: Path) -> Path:
    """Creates `path` (and parents) if needed and sets it to 0700."""
    path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    os.chmod(path, DIR_MODE)
    return path


def write_private_atomic(path: Path, data: bytes) -> None:
    """Writes `data` to a 0600 temp file next to `path`, fsyncs it, then renames it over `path`."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, FILE_MODE)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def write_json_private(path: Path, value: Any) -> None:
    text = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False)
    write_private_atomic(path, text.encode("utf-8") + b"\n")


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not allowed in JSON")


def parse_json(data: bytes) -> Any:
    """Parses JSON, refusing NaN, Infinity and -Infinity. Raises ValueError (or a subclass) on bad input."""
    return json.loads(data, parse_constant=_reject_constant)


def read_json(path: Path) -> Any:
    return parse_json(path.read_bytes())
