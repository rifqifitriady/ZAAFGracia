"""The control plane and the distributor ask the kernel not to dump their memory (E2 spec 9.4)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from gateway_control import harden


@pytest.mark.skipif(sys.platform != "linux", reason="prctl exists on Linux only")
def test_the_flag_is_cleared_in_the_process_that_calls_it() -> None:
    # In a child process: the flag is process-wide and the test run keeps its own.
    code = (
        "import ctypes\n"
        "from gateway_control import harden\n"
        "assert harden.clear_dumpable() is True\n"
        "assert ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) == 0\n"  # PR_GET_DUMPABLE
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_another_platform_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert harden.clear_dumpable() is True


def test_a_refused_call_is_reported_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(harden, "_prctl", lambda option, value: -1)
    assert harden.clear_dumpable() is False

    def broken(option: int, value: int) -> int:
        raise OSError("no libc")

    monkeypatch.setattr(harden, "_prctl", broken)
    assert harden.clear_dumpable() is False
