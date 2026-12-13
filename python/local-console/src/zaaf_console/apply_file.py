"""The live gateway file: deterministic serialisation, guarded atomic replace, applied state and history.

The console writes the file gatewayd serves (`--config`). Every write goes through `LiveFile.replace`:
it re-reads the current bytes through a directory fd, refuses when they are not the bytes the caller
expects (an outside edit), writes a temp file with O_EXCL next to the target, copies the target's mode
and group, renames it over the target and fsyncs the directory. gatewayd reads the file only when a
reload is requested, and rename means it never sees a partial file.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import stat
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from zaaf_console.files import ensure_private_dir, parse_json, write_json_private

MAX_CONFIG_BYTES = 4 * 1024 * 1024  # gatewayd's own cap
HISTORY_KEEP = 20
HISTORY_MIN = 5
APPLIED_FILE = "applied.json"
HISTORY_DIR = "history"
_HISTORY_ID = re.compile(r"^[0-9]{13}-[0-9a-f]{12}$")


class ApplyFileError(Exception):
    """A live-file or history operation failed. `code` is stable; `str()` never holds paths or contents."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def serialise(document: dict[str, Any]) -> bytes:
    """The exact bytes that are validated, shown (as sha256), written and confirmed by the runtime."""
    data = json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"
    if len(data) > MAX_CONFIG_BYTES:
        raise ApplyFileError("config_too_large", f"The configuration is larger than {MAX_CONFIG_BYTES} bytes.")
    return data


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LiveFile:
    """The file gatewayd serves. `path` is resolved once at startup (realpath of --config)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _open_dir(self) -> int:
        return os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)

    def _read_at(self, dir_fd: int) -> tuple[bytes, os.stat_result]:
        try:
            fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except OSError as error:
            raise ApplyFileError("live_file_unreadable", "The live configuration file cannot be read.") from error
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ApplyFileError("live_file_not_regular", "The live configuration is not a regular file.")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(MAX_CONFIG_BYTES + 1)
        finally:
            os.close(fd)
        if len(data) > MAX_CONFIG_BYTES:
            raise ApplyFileError("config_too_large", f"The live configuration is larger than {MAX_CONFIG_BYTES} bytes.")
        return data, info

    def read(self) -> bytes:
        dir_fd = self._open_dir()
        try:
            return self._read_at(dir_fd)[0]
        finally:
            os.close(dir_fd)

    def replace(self, data: bytes, *, expected_sha256: str) -> None:
        """Atomically replaces the file with `data` if its current sha256 is `expected_sha256`."""
        if len(data) > MAX_CONFIG_BYTES:
            raise ApplyFileError("config_too_large", f"The configuration is larger than {MAX_CONFIG_BYTES} bytes.")
        with self._lock:
            dir_fd = self._open_dir()
            try:
                current, info = self._read_at(dir_fd)
                if sha256_hex(current) != expected_sha256:
                    raise ApplyFileError("live_config_drift", "The live configuration was changed outside the console.")
                temp = f".{self.path.name}.{secrets.token_hex(8)}.tmp"
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
                try:
                    try:
                        view = memoryview(data)
                        while view:
                            view = view[os.write(fd, view) :]
                        os.fsync(fd)
                        os.fchmod(fd, stat.S_IMODE(info.st_mode))
                        if os.fstat(fd).st_gid != info.st_gid:
                            os.fchown(fd, -1, info.st_gid)
                    finally:
                        os.close(fd)
                    os.replace(temp, self.path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                except BaseException as error:
                    try:
                        os.unlink(temp, dir_fd=dir_fd)
                    except FileNotFoundError:
                        pass
                    if isinstance(error, OSError) and error.errno == errno.EBUSY:
                        raise ApplyFileError(
                            "live_file_bind_mounted",
                            "The live file is a single-file bind mount; mount its directory instead.",
                        ) from error
                    if isinstance(error, OSError):
                        raise ApplyFileError("file_write_failed", "The live configuration could not be written.") from error
                    raise
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


@dataclass(frozen=True)
class Applied:
    """STATE_DIR/applied.json: what the console last wrote to the live file."""

    seq: int
    sha256: str
    history_id: str
    generation_seen: int | None
    applied_at_ms: int
    status: str  # "ok" | "restart_pending" | "inconsistent"


def read_applied(state_dir: Path) -> Applied | None:
    path = state_dir / APPLIED_FILE
    if not path.exists():
        return None
    try:
        record = parse_json(path.read_bytes())
        applied = Applied(**record)
    except (OSError, ValueError, TypeError) as error:
        raise ApplyFileError("applied_state_invalid", "STATE_DIR/applied.json cannot be trusted.") from error
    if type(applied.seq) is not int or applied.seq < 0 or applied.status not in ("ok", "restart_pending", "inconsistent"):
        raise ApplyFileError("applied_state_invalid", "STATE_DIR/applied.json cannot be trusted.")
    return applied


def write_applied(state_dir: Path, applied: Applied) -> None:
    write_json_private(state_dir / APPLIED_FILE, asdict(applied))


@dataclass(frozen=True)
class HistoryEntry:
    history_id: str
    sha256: str
    saved_at_ms: int


class History:
    """STATE_DIR/history/<ms>-<sha12>.json: every revision the live file held, newest kept (20)."""

    def __init__(self, state_dir: Path, keep: int = HISTORY_KEEP) -> None:
        self._dir = ensure_private_dir(state_dir / HISTORY_DIR)
        self._keep = max(keep, HISTORY_MIN)

    def save(self, data: bytes, now_ms: int) -> str:
        """Stores `data` (idempotent for identical bytes) and returns its history id."""
        sha = sha256_hex(data)
        for entry in self.list():
            if entry.sha256 == sha:
                return entry.history_id
        history_id = f"{now_ms:013d}-{sha[:12]}"
        fd = os.open(self._dir / f"{history_id}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        self._prune()
        return history_id

    def load(self, history_id: str) -> bytes:
        if not _HISTORY_ID.match(history_id):
            raise ApplyFileError("history_not_found", "No such revision.")
        try:
            fd = os.open(self._dir / f"{history_id}.json", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise ApplyFileError("history_not_found", "No such revision.") from None
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES or not sha256_hex(data).startswith(history_id[14:]):
            raise ApplyFileError("history_corrupt", "The stored revision does not match its id.")
        return data

    def list(self) -> list[HistoryEntry]:
        entries = []
        for path in self._dir.glob("*.json"):
            history_id = path.stem
            if not _HISTORY_ID.match(history_id):
                continue
            data = path.read_bytes()
            entries.append(HistoryEntry(history_id, sha256_hex(data), int(history_id[:13])))
        return sorted(entries, key=lambda e: e.history_id, reverse=True)

    def _prune(self) -> None:
        for entry in self.list()[self._keep :]:
            (self._dir / f"{entry.history_id}.json").unlink(missing_ok=True)
