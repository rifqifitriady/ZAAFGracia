"""Draft validation with `gatewayd check` (spec §6).

`GatewaydRunner` is a copy of the U2 runner in `python/local-console/src/zaaf_console/gatewayd.py`
(check only, plus `--version`), not an import: the two services ship separately (spec §1). The draft
bytes go to a private temp dir (0700) as a 0600 file; gatewayd gets an argv list (no shell, stdin
closed, environment only PATH and LC_ALL=C); it is killed after the timeout or when an output stream
passes the cap; the temp dir is always removed. Its stdout and stderr are never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request

from gateway_control.audit import audited, write
from gateway_control.logs import log
from gateway_control.problems import Problem, if_match_of, is_clean_text, parse_if_match, storable_text
from gateway_control.publish import validation_json
from gateway_control.rbac import SetAccess, set_access
from gateway_control.services import get_services
from gateway_control.store import drafts as drafts_store
from gateway_control.store import validations as validations_store
from gateway_control.store.drafts import sha256_hex

TIMEOUT_SECONDS = 5.0
OUTPUT_CAP_BYTES = 1024 * 1024
MAX_CONCURRENT_CHECKS = 4
SLOT_WAIT_SECONDS = 2.0
MAX_ERRORS = 200
MAX_MESSAGE_CHARS = 512
MAX_CODE_CHARS = 512
MAX_POINTER_CHARS = 512

FailureKind = Literal["timeout", "output_too_large", "failed", "unavailable"]


class GatewaydError(Exception):
    """gatewayd did not produce a usable result."""

    def __init__(self, kind: FailureKind, message: str, exit_status: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.exit_status = exit_status


class _OutputTooLarge(Exception):
    pass


@dataclass(frozen=True)
class GatewaydResult:
    """Exit 0 (valid) or 1 (invalid configuration), with the JSON object gatewayd printed."""

    exit_code: int
    payload: dict[str, Any]


class GatewaydRunner:
    def __init__(self, binary: Path, *, timeout: float = TIMEOUT_SECONDS, output_cap: int = OUTPUT_CAP_BYTES) -> None:
        self._binary = binary
        self._timeout = timeout
        self._output_cap = output_cap

    async def version(self) -> str:
        """`gatewayd --version`, e.g. "gatewayd 0.1.0"."""
        stdout, exit_code = await self._execute([str(self._binary), "--version"])
        text = stdout.decode("utf-8", errors="replace").strip()
        # Stored in validations.gatewayd_version (text): a NUL could not be stored at all.
        if exit_code != 0 or not text or len(text) > 200 or not is_clean_text(text):
            raise GatewaydError("failed", "gatewayd --version failed", exit_code)
        return text

    async def check_bytes(self, data: bytes) -> GatewaydResult:
        """`gatewayd check` on exactly these bytes."""
        workdir = Path(tempfile.mkdtemp(prefix="gateway-control-"))  # mkdtemp creates the dir as 0700
        try:
            config = workdir / "config.json"
            fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            argv = [str(self._binary), "check", f"--config={config}", "--output=json"]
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
    if exit_code not in (0, 1):
        raise GatewaydError("failed", f"gatewayd failed (exit status {exit_code})", exit_code)
    try:
        payload = json.loads(stdout)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GatewaydError("failed", "gatewayd output was not JSON", exit_code) from error
    if not isinstance(payload, dict):
        raise GatewaydError("failed", "gatewayd output was not a JSON object", exit_code)
    return GatewaydResult(exit_code, payload)


def result_errors(result: GatewaydResult) -> list[dict[str, str]]:
    """The `errors[]` of an exit-1 result: at most 200 `{code, pointer, message}`, each field cut at
    512 characters. gatewayd echoes object keys of the draft in `pointer` and `message`, and a key may
    hold any character; every one PostgreSQL cannot store in jsonb (NUL, the other C0 controls, DEL,
    a lone surrogate) is replaced by U+FFFD, so an invalid draft always gets its stored result."""
    if result.exit_code == 0:
        return []
    raw = result.payload.get("errors")
    if not isinstance(raw, list) or not raw:
        raise GatewaydError("failed", "gatewayd reported invalid without errors", result.exit_code)
    errors: list[dict[str, str]] = []
    for item in raw[:MAX_ERRORS]:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("code", "pointer", "message")):
            raise GatewaydError("failed", "gatewayd errors were malformed", result.exit_code)
        errors.append({
            "code": storable_text(item["code"][:MAX_CODE_CHARS]),
            "pointer": storable_text(item["pointer"][:MAX_POINTER_CHARS]),
            "message": storable_text(item["message"][:MAX_MESSAGE_CHARS]),
        })
    return errors


class ValidatorBusy(Exception):
    """No check slot became free within the wait."""


class Validator:
    """At most 4 checks at once per process; a request waits at most 2 s for a slot (spec §6)."""

    def __init__(self, runner: GatewaydRunner, *, max_concurrent: int = MAX_CONCURRENT_CHECKS, slot_wait: float = SLOT_WAIT_SECONDS) -> None:
        self.runner = runner
        self._slots = asyncio.Semaphore(max_concurrent)
        self._slot_wait = slot_wait

    async def check(self, data: bytes) -> GatewaydResult:
        try:
            await asyncio.wait_for(self._slots.acquire(), self._slot_wait)
        except TimeoutError:
            raise ValidatorBusy() from None
        try:
            return await self.runner.check_bytes(data)
        finally:
            self._slots.release()


RUNNER_PROBLEMS: dict[str, tuple[int, str, str]] = {
    "timeout": (504, "gatewayd_timeout", "gatewayd did not finish in time."),
    "output_too_large": (502, "gatewayd_output_too_large", "gatewayd produced too much output."),
    "failed": (502, "gatewayd_failed", "gatewayd failed."),
    "unavailable": (502, "gatewayd_failed", "gatewayd failed."),
}


router = APIRouter(prefix="/api/v1")


@router.post("/deployment-sets/{set_id}/draft/validate")
async def validate_draft(request: Request, access: SetAccess = Depends(set_access("editor", "draft.validate"))) -> dict[str, Any]:
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, "draft.validate")
    async with audited(services.db, entry):
        # Optional here (unlike PUT and publish).
        if_match = if_match_of(request)
        expected = parse_if_match(if_match) if if_match is not None else None
        async with services.db.connection() as conn, conn.transaction():
            draft = await drafts_store.get(conn, set_id)
        entry.details["draft_version"] = draft.version
        if expected is not None and expected != draft.version:
            raise Problem(412, "version_conflict", "The draft changed.", headers={"ETag": f'"{draft.version}"'})
        if draft.document is None:
            raise Problem(409, "draft_empty", "The draft has no document yet.")
        sha = sha256_hex(draft.document)
        entry.details["content_sha256"] = sha
        try:
            result = await services.validator.check(draft.document)
            errors = result_errors(result)
        except ValidatorBusy:
            raise Problem(503, "validator_busy", "Too many validations are running.", headers={"Retry-After": "2"}) from None
        except GatewaydError as error:
            log("gatewayd_failed", level="warn", request_id=entry.request_id, reason=error.kind, exit_status=error.exit_status)
            status, code, title = RUNNER_PROBLEMS[error.kind]
            raise Problem(status, code, title) from None
        valid = result.exit_code == 0
        async with services.db.connection() as conn, conn.transaction():
            validation = await validations_store.upsert(conn, set_id, bytes.fromhex(sha), services.gatewayd_version, valid, errors)
            # The verdict goes only on the row committed with the stored result; if that transaction
            # fails, the `error` row written by `audited` does not claim a result that was not kept.
            verdict = {"valid": valid, "error_count": len(errors), "error_codes": [e["code"] for e in errors]}
            await write(conn, replace(entry, details={**entry.details, **verdict}), "ok" if valid else "invalid")
    return {"draft_version": draft.version, "content_sha256": sha, **validation_json(validation)}
