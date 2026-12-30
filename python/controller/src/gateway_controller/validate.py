"""The `gatewayd check` run that vets each document before it is sent (K1 design 4.4, 13 and 17).

A copy of the control plane's runner, narrowed to what the controller needs (a copy per service by
project convention, not an import): the bytes go to a private temp dir (0700) as a 0600 file, the
program gets an argv list (no shell, stdin closed, environment `PATH` and `LC_ALL=C`) with
`--context kubernetes`, it is killed after the timeout or when an output stream passes the cap, and the
temp dir is always removed. The program's output is never logged; only the codes and pointers of its
errors are kept, and a pointer is cut at 256 characters.

A document that fails the check is a defect of the adapter, not user input, so the controller keeps the
previous generation and says so (`Invalid`); a runner that cannot run makes the source unhealthy.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

TIMEOUT_SECONDS = 5.0
OUTPUT_CAP_BYTES = 1024 * 1024
MAX_CONCURRENT_CHECKS = 4
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024  # the node's document cap (K1 design 13); a larger input is not run
DRAIN_SECONDS = 2.0  # how long a killed child's pipes are drained
SLOT_WAIT_SECONDS = 2.0
HARD_FAILURES = 3  # timeouts or oversized outputs in a row (of checks, or of `--version`) after which the program counts as not runnable
MAX_ERRORS = 8
MAX_FIELD_CHARS = 256
CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
VERSION_RE = re.compile(r"^gatewayd [0-9A-Za-z.+-]{1,64}$")

FailureKind = Literal["timeout", "output_too_large", "failed", "unavailable", "busy"]


class CheckFailure(Exception):
    """The program did not produce a usable result. `kind` is a closed set."""

    def __init__(self, kind: FailureKind, exit_status: int | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.exit_status = exit_status


class _OutputTooLarge(Exception):
    pass


@dataclass(frozen=True)
class Finding:
    code: str
    pointer: str


@dataclass(frozen=True)
class Verdict:
    valid: bool
    findings: tuple[Finding, ...] = ()

    def first(self) -> str:
        """`CODE at /pointer` for the first finding, the text of a status message."""
        if not self.findings:
            return ""
        item = self.findings[0]
        return f"{item.code} at {item.pointer}"


class Validator:
    """Runs `<binary> check --context kubernetes` on a document; at most 4 checks at once, and a caller
    waits at most 2 s for a slot (else `CheckFailure("busy")`)."""

    def __init__(
        self,
        binary: str,
        *,
        timeout: float = TIMEOUT_SECONDS,
        output_cap: int = OUTPUT_CAP_BYTES,
        max_concurrent: int = MAX_CONCURRENT_CHECKS,
        slot_wait: float = SLOT_WAIT_SECONDS,
    ) -> None:
        self._binary = binary
        self._timeout = timeout
        self._output_cap = output_cap
        self._slots = asyncio.Semaphore(max_concurrent)
        self._slot_wait = slot_wait
        self.last_failure: FailureKind | None = None  # the last failure, for reports; not what `runnable` reads
        self._broken_by: Literal["check", "version"] | None = None  # who found the program unusable
        self._hard_failures = 0  # checks in a row that timed out or wrote too much
        self._slow_versions = 0  # `--version` runs in a row that timed out or wrote too much

    @property
    def runnable(self) -> bool:
        """False once a run could not start the program or got an answer that is not a verdict, or the
        self-check found a bad version line, or after `HARD_FAILURES` checks in a row (or `HARD_FAILURES`
        `--version` runs in a row) that timed out or wrote too much. Only a good verdict makes it true
        again (a good `version()` restores only what `version()` itself found), so a later timeout cannot
        hide an earlier failure."""
        return self._broken_by is None and self._hard_failures < HARD_FAILURES and self._slow_versions < HARD_FAILURES

    def _note(self, kind: FailureKind, source: Literal["check", "version"], *, broken: bool, hard: bool = False) -> None:
        self.last_failure = kind
        if broken and self._broken_by != "check":
            self._broken_by = source
        if hard and source == "check":
            self._hard_failures += 1
        elif hard:
            self._slow_versions += 1

    async def version(self) -> str:
        """`gatewayd --version`, e.g. "gatewayd 0.2.0"; also the start-up self-check."""
        stdout, status = await self._execute([self._binary, "--version"], "version")
        text = stdout.decode("utf-8", errors="replace").strip()
        if status != 0 or not VERSION_RE.fullmatch(text):
            self._note("failed", "version", broken=True)
            raise CheckFailure("failed", status)
        restored = self._broken_by == "version" or self._slow_versions > 0
        self._slow_versions = 0
        if self._broken_by == "version":
            self._broken_by = None
        if restored and self.runnable:
            self.last_failure = None
        return text

    async def check(self, document: bytes) -> Verdict:
        if len(document) > MAX_DOCUMENT_BYTES:
            raise CheckFailure("failed")  # refused before a file is written; says nothing about the program
        try:
            await asyncio.wait_for(self._slots.acquire(), self._slot_wait)
        except TimeoutError:
            raise CheckFailure("busy") from None
        try:
            return await self._run(document)
        finally:
            self._slots.release()

    async def _run(self, document: bytes) -> Verdict:
        try:
            workdir = Path(tempfile.mkdtemp(prefix="gateway-controller-"))  # created as 0700
        except OSError as error:
            self._note("unavailable", "check", broken=True)
            raise CheckFailure("unavailable") from error
        try:
            config = workdir / "config.json"
            try:
                fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(document)
            except OSError as error:
                self._note("unavailable", "check", broken=True)
                raise CheckFailure("unavailable") from error
            argv = [self._binary, "check", f"--config={config}", "--context=kubernetes", "--output=json"]
            stdout, status = await self._execute(argv, "check")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        try:
            verdict = _interpret(stdout, status)
        except CheckFailure as failure:
            self._note(failure.kind, "check", broken=True)
            raise
        self.last_failure = None
        self._broken_by = None
        self._hard_failures = 0
        self._slow_versions = 0
        return verdict

    async def _execute(self, argv: list[str], source: Literal["check", "version"]) -> tuple[bytes, int]:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"},
                start_new_session=True,  # its own process group, so a timeout can kill what it started
            )
        except OSError as error:
            self._note("unavailable", source, broken=True)
            raise CheckFailure("unavailable") from error
        finished = False
        try:
            result = await asyncio.wait_for(self._collect(process), self._timeout)
            finished = True
            return result
        except TimeoutError as error:
            self._note("timeout", source, broken=False, hard=True)  # counted: one slow answer is not a broken program
            raise CheckFailure("timeout") from error
        except _OutputTooLarge as error:
            self._note("output_too_large", source, broken=False, hard=True)
            raise CheckFailure("output_too_large") from error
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
            # Both readers finish cancelling before anyone else reads these streams.
            stdout.cancel()
            stderr.cancel()
            await asyncio.wait([stdout, stderr])
            raise
        return out, await process.wait()


async def _kill_and_reap(process: asyncio.subprocess.Process) -> None:
    """Kills the child and everything in its process group, drains its pipes (for a short time: a
    process that escaped the group may hold them) and reaps it."""
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            process.kill()

    async def drain() -> None:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                while await stream.read(64 * 1024):
                    pass

    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(drain(), DRAIN_SECONDS)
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


def _interpret(stdout: bytes, status: int) -> Verdict:
    """Exit 0 is valid and exit 1 is an invalid document with `errors[]`; anything else is a failure."""
    if status not in (0, 1):
        raise CheckFailure("failed", status)
    try:
        payload: Any = json.loads(stdout)
    except (ValueError, RecursionError) as error:  # not JSON, not UTF-8, or nested too deeply
        raise CheckFailure("failed", status) from error
    if not isinstance(payload, dict):
        raise CheckFailure("failed", status)
    if status == 0:
        if payload.get("valid") is not True:
            raise CheckFailure("failed", status)
        return Verdict(True)
    raw = payload.get("errors")
    if payload.get("valid") is not False or not isinstance(raw, list) or not raw:
        raise CheckFailure("failed", status)
    findings: list[Finding] = []
    for item in raw[:MAX_ERRORS]:
        if not isinstance(item, dict) or not isinstance(item.get("code"), str) or not isinstance(item.get("pointer"), str):
            raise CheckFailure("failed", status)
        code = item["code"] if CODE_RE.fullmatch(item["code"]) else "UNKNOWN"
        pointer = "".join(ch if ch.isprintable() and ch != "\ufffd" else "?" for ch in item["pointer"][:MAX_FIELD_CHARS])
        findings.append(Finding(code, pointer))
    return Verdict(False, tuple(findings))
