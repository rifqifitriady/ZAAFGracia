"""Builds the LD_PRELOAD library of `getenv_hammer.c` (Linux only)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

SOURCE = Path(__file__).with_name("getenv_hammer.c")


def available() -> bool:
    return sys.platform.startswith("linux") and shutil.which("cc") is not None


def build(directory: Path) -> Path:
    """The shared library, compiled into `directory`."""
    library = directory / "getenv_hammer.so"
    subprocess.run(
        ["cc", "-shared", "-fPIC", "-O1", "-o", str(library), str(SOURCE), "-ldl", "-lpthread"],
        check=True,
    )
    return library
