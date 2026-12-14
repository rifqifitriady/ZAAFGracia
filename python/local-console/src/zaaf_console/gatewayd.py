"""Runs `gatewayd check` / `gatewayd explain` as a bounded child process.

The draft is written to a private temp dir (0700) as a 0600 file. gatewayd gets an argv list (no
shell), every value as `--name=value` so a value starting with `-` is never read as a flag. The
process is killed after the timeout or when an output stream passes the cap; the temp dir is
always removed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

TIMEOUT_SECONDS = 5.0
OUTPUT_CAP_BYTES = 1024 * 1024

FailureKind = Literal["timeout", "output_too_large", "failed", "unavailable"]


class GatewaydError(Exception):
    """gatewayd did not produce a usable result. `str(error)` is safe to show."""

    def __init__(self, kind: FailureKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class _OutputTooLarge(Exception):
    pass


@dataclass(frozen=True)
class GatewaydResult:
    """Exit 0 (valid / explained), 1 (invalid configuration) or 2 (bad explain input), with the JSON."""

    exit_code: int
    payload: dict[str, Any]


@dataclass(frozen=True)
class ExplainInput:
    host: str
    method: str
    path: str
    headers: list[tuple[str, str]]
    listener: str | None = None

    def argv(self) -> list[str]:
        args = [f"--host={self.host}", f"--method={self.method}", f"--path={self.path}"]
        args += [f"--header={name}: {value}" for name, value in self.headers]
        if self.listener is not None:
            args.append(f"--listener={self.listener}")
        return args


class GatewaydRunner:
    def __init__(
        self,
        binary: Path,
        *,
        timeout: float = TIMEOUT_SECONDS,
        output_cap: int = OUTPUT_CAP_BYTES,
    ) -> None:
        self._binary = binary
        self._timeout = timeout
        self._output_cap = output_cap

    async def check(self, document: dict[str, Any]) -> GatewaydResult:
        return await self._run("check", document, [])

    async def explain(self, document: dict[str, Any], request: ExplainInput) -> GatewaydResult:
        return await self._run("explain", document, request.argv())

    async def check_bytes(self, data: bytes) -> GatewaydResult:
        """`gatewayd check` on exactly these bytes (Apply validates the bytes it will write)."""
        return await self._run_bytes("check", data, [])

    async def _run(self, subcommand: str, document: dict[str, Any], extra: list[str]) -> GatewaydResult:
        # Compact and unescaped: escaping could push a draft under the 4 MiB cap past gatewayd's own limit.
        text = json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return await self._run_bytes(subcommand, text.encode("utf-8"), extra)

    async def _run_bytes(self, subcommand: str, data: bytes, extra: list[str]) -> GatewaydResult:
        workdir = Path(tempfile.mkdtemp(prefix="zaaf-console-"))  # mkdtemp creates the dir as 0700
        try:
            config = workdir / "config.json"
            fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            argv = [str(self._binary), subcommand, f"--config={config}", "--output=json", *extra]
            stdout, exit_code = await self._execute(argv)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        return _interpret(stdout, exit_code)

    async def _execute(self, argv: list[str]) -> tuple[bytes, int]:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"},
            )
        except OSError as error:
            raise GatewaydError("unavailable", "gatewayd could not be started") from error
        finished = False
        try:
            result = await asyncio.wait_for(self._collect(process), self._timeout)
            finished = True
            return result
        except TimeoutError as error:
            raise GatewaydError("timeout", f"gatewayd did not finish within {self._timeout:g} s") from error
        except _OutputTooLarge as error:
            raise GatewaydError("output_too_large", "gatewayd produced more output than allowed") from error
        finally:
            if not finished:
                await _kill_and_reap(process)

    async def _collect(self, process: asyncio.subprocess.Process) -> tuple[bytes, int]:
        assert process.stdout is not None and process.stderr is not None
        stdout = asyncio.ensure_future(_read_capped(process.stdout, self._output_cap))
        stderr = asyncio.ensure_future(_read_capped(process.stderr, self._output_cap))
        try:
            out, _ = await asyncio.gather(stdout, stderr)
        except BaseException:
            # Let both readers finish cancelling before anyone else reads these streams.
            stdout.cancel()
            stderr.cancel()
            await asyncio.wait([stdout, stderr])
            raise
        return out, await process.wait()


async def _kill_and_reap(process: asyncio.subprocess.Process) -> None:
    """Kills the child, drains its pipes to EOF (Python 3.12 waits for them) and reaps it."""
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            while await stream.read(64 * 1024):
                pass
    await process.wait()


async def _read_capped(stream: asyncio.StreamReader, cap: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await stream.read(64 * 1024):
        total += len(chunk)
        if total > cap:
            raise _OutputTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def _interpret(stdout: bytes, exit_code: int) -> GatewaydResult:
    if exit_code not in (0, 1, 2):
        raise GatewaydError("failed", f"gatewayd failed (exit status {exit_code})")
    try:
        payload = json.loads(stdout)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GatewaydError("failed", "gatewayd output was not JSON") from error
    if not isinstance(payload, dict):
        raise GatewaydError("failed", "gatewayd output was not a JSON object")
    return GatewaydResult(exit_code, payload)
