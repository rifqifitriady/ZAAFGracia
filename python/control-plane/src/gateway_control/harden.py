"""Process hardening that needs no privilege. These processes hold the key-encryption key and, for the
length of one request or one message, the plaintext of a secret (spec 9.4); the kernel is asked not to
dump their memory on a crash and not to let a debugger of the same user read it. Python cannot wipe
memory, so this and the unit file's `LimitCORE=0` are what keep the plaintext out of a core file."""

from __future__ import annotations

import sys

PR_SET_DUMPABLE = 4


def _prctl(option: int, value: int) -> int:
    import ctypes

    return int(ctypes.CDLL(None, use_errno=True).prctl(option, value, 0, 0, 0))


def clear_dumpable() -> bool:
    """`True` when the flag is cleared, or when this platform has no such call (nothing to do there).
    `False` when the kernel refused or the call could not be made. Never raises."""
    if sys.platform != "linux":
        return True
    try:
        return _prctl(PR_SET_DUMPABLE, 0) == 0
    except Exception:  # noqa: BLE001 - hardening must not stop the process; the caller logs the result
        return False
