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
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from zaaf_console.files import ensure_private_dir, parse_json, write_json_private

_log = logging.getLogger(__name__)

MAX_CONFIG_BYTES = 4 * 1024 * 1024  # gatewayd's own cap
HISTORY_KEEP = 20
HISTORY_MIN = 5
STALE_TEMP_SECONDS = 600  # a save takes milliseconds; an older temp file is left by a crash
APPLIED_FILE = "applied.json"
HISTORY_DIR = "history"
_HISTORY_ID = re.compile(r"[0-9]{13}-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_STATUSES = ("ok", "restart_pending", "inconsistent")
# errno values that mean "the managed directory cannot be used" rather than "this one write failed".
_DIR_UNAVAILABLE = frozenset({errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOENT, errno.ENOTDIR})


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
    """The file gatewayd serves. `path` is resolved once at startup (realpath of --config).

    Error codes: `live_dir_unavailable` (the managed directory is missing, unreadable or not writable),
    `live_file_unreadable`, `live_file_not_regular`, `live_config_drift`, `live_file_bind_mounted`,
    `config_too_large` and `file_write_failed`.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _open_dir(self) -> int:
        try:
            return os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as error:
            raise ApplyFileError("live_dir_unavailable", "The directory of the live configuration is not usable.") from error

    def _read_at(self, dir_fd: int) -> tuple[bytes, os.stat_result]:
        try:
            # O_NONBLOCK: a FIFO swapped in at the path must not block while the lock is held.
            fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except OSError as error:
            raise ApplyFileError("live_file_unreadable", "The live configuration file cannot be read.") from error
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ApplyFileError("live_file_not_regular", "The live configuration is not a regular file.")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(MAX_CONFIG_BYTES + 1)
        except OSError as error:
            raise ApplyFileError("live_file_unreadable", "The live configuration file cannot be read.") from error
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

    def replace(self, data: bytes, *, expected_sha256: str) -> bool:
        """Atomically replaces the file with `data` if its current sha256 is `expected_sha256`.

        Once this returns the live file holds `data`; any ApplyFileError means it still holds the old bytes.
        The final directory fsync is the one step after the rename. Its failure cannot undo the write, so it
        is not an error: it is logged and `False` is returned (the rename is not guaranteed to survive a
        power loss). `True` means the write is durable.
        """
        if len(data) > MAX_CONFIG_BYTES:
            raise ApplyFileError("config_too_large", f"The configuration is larger than {MAX_CONFIG_BYTES} bytes.")
        with self._lock:
            dir_fd = self._open_dir()
            try:
                current, info = self._read_at(dir_fd)
                if sha256_hex(current) != expected_sha256:
                    raise ApplyFileError("live_config_drift", "The live configuration was changed outside the console.")
                temp = f".{self.path.name}.{secrets.token_hex(8)}.tmp"
                try:
                    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
                except OSError as error:
                    if error.errno in _DIR_UNAVAILABLE:
                        raise ApplyFileError(
                            "live_dir_unavailable", "The directory of the live configuration is not usable."
                        ) from error
                    raise ApplyFileError("file_write_failed", "The live configuration could not be written.") from error
                try:
                    try:
                        view = memoryview(data)
                        while view:
                            view = view[os.write(fd, view) :]
                        # Metadata first, then one fsync that covers data and metadata.
                        os.fchmod(fd, stat.S_IMODE(info.st_mode))
                        if os.fstat(fd).st_gid != info.st_gid:
                            os.fchown(fd, -1, info.st_gid)
                        os.fsync(fd)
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
                try:
                    os.fsync(dir_fd)
                except OSError as error:
                    _log.warning(
                        "The live configuration was replaced but the directory fsync failed (errno %s); "
                        "durability across a power loss is not guaranteed.",
                        error.errno,
                    )
                    return False
                return True
            finally:
                os.close(dir_fd)


@dataclass(frozen=True)
class Applied:
    """STATE_DIR/applied.json: what the console last wrote to the live file."""

    seq: int
    sha256: str
    history_id: str | None
    generation_seen: int | None
    applied_at_ms: int
    status: str  # "ok" | "restart_pending" | "inconsistent"


def _is_int(value: object) -> bool:
    return type(value) is int  # bool is a subclass of int and is not a number here


def _applied_valid(applied: Applied) -> bool:
    return (
        _is_int(applied.seq)
        and applied.seq >= 0
        and isinstance(applied.sha256, str)
        and _SHA256.fullmatch(applied.sha256) is not None
        and (applied.history_id is None or (isinstance(applied.history_id, str) and _HISTORY_ID.fullmatch(applied.history_id) is not None))
        and (applied.generation_seen is None or (_is_int(applied.generation_seen) and applied.generation_seen >= 0))
        and _is_int(applied.applied_at_ms)
        and applied.applied_at_ms >= 0
        and applied.status in _STATUSES
    )


def read_applied(state_dir: Path) -> Applied | None:
    """The recorded state, None when there is none yet. Anything unreadable or malformed fails closed."""
    path = state_dir / APPLIED_FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:  # includes a symlink (ELOOP), also a dangling one
        raise ApplyFileError("applied_state_invalid", "STATE_DIR/applied.json cannot be trusted.") from error
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ApplyFileError("applied_state_invalid", "STATE_DIR/applied.json cannot be trusted.")
            applied = Applied(**parse_json(handle.read(MAX_CONFIG_BYTES + 1)))
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise ApplyFileError("applied_state_invalid", "STATE_DIR/applied.json cannot be trusted.") from error
    if not _applied_valid(applied):
        raise ApplyFileError("applied_state_invalid", "STATE_DIR/applied.json cannot be trusted.")
    return applied


def write_applied(state_dir: Path, applied: Applied) -> None:
    """Writes the state atomically. Refuses a record `read_applied` would reject (that would block every apply)."""
    if not _applied_valid(applied):
        raise ApplyFileError("applied_state_invalid", "The applied state to write is not valid.")
    try:
        write_json_private(state_dir / APPLIED_FILE, asdict(applied))
    except OSError as error:  # ENOSPC, EACCES, EROFS, EDQUOT: coded, and the path is never in str()
        raise ApplyFileError("file_write_failed", "The applied state could not be saved.") from error


@dataclass(frozen=True)
class HistoryEntry:
    history_id: str
    sha256: str
    saved_at_ms: int


class History:
    """STATE_DIR/history/<ms>-<sha12>.json: every revision the live file held, newest kept (20).

    Files are written to a temp name, fsynced, renamed and the directory is fsynced, so a listed revision is
    always complete; `list` also ignores any file whose bytes do not hash to its name. The `<ms>` part is
    `now_ms`, raised if needed to sort after every stored revision, so the newest id is always the newest save.
    """

    def __init__(self, state_dir: Path, keep: int = HISTORY_KEEP) -> None:
        self._state_dir = state_dir
        self._dir = ensure_private_dir(state_dir / HISTORY_DIR)
        self._keep = max(keep, HISTORY_MIN)
        # Temp files left by a crash. Only old ones: another History on this dir may be saving right now.
        cutoff = time.time() - STALE_TEMP_SECONDS
        for stale in self._dir.glob(".*.tmp"):
            try:
                if stale.lstat().st_mtime < cutoff:
                    stale.unlink(missing_ok=True)
            except OSError:
                continue

    def save(self, data: bytes, now_ms: int, *, protect: Iterable[str | None] = ()) -> str:
        """Stores `data` (idempotent for identical bytes) and returns its history id.

        The prune that follows never deletes the new revision, the one `applied.json` names, or any in `protect`
        (for example the revision an `inconsistent` result tells the operator to restore)."""
        sha = sha256_hex(data)
        entries = self.list()
        for entry in entries:
            if entry.sha256 == sha:
                return entry.history_id
        if entries:
            now_ms = max(now_ms, entries[0].saved_at_ms + 1)  # survive a clock that stepped backwards
        history_id = f"{now_ms:013d}-{sha[:12]}"
        temp = self._dir / f".{history_id}.{secrets.token_hex(8)}.tmp"
        try:
            try:
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, self._dir / f"{history_id}.json")
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
            dir_fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as error:
            raise ApplyFileError("file_write_failed", "The history revision could not be written.") from error
        self._prune(history_id, protect)
        return history_id

    def load(self, history_id: str) -> bytes:
        if not _HISTORY_ID.fullmatch(history_id):
            raise ApplyFileError("history_not_found", "No such revision.")
        try:
            # O_NONBLOCK: a FIFO named like a revision must not block (the live file and applied.json do the same).
            fd = os.open(self._dir / f"{history_id}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            raise ApplyFileError("history_not_found", "No such revision.") from None
        except OSError as error:
            raise ApplyFileError("history_corrupt", "The stored revision does not match its id.") from error
        try:
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ApplyFileError("history_corrupt", "The stored revision does not match its id.")
                data = handle.read(MAX_CONFIG_BYTES + 1)
        except OSError as error:
            raise ApplyFileError("history_corrupt", "The stored revision does not match its id.") from error
        if len(data) > MAX_CONFIG_BYTES or not sha256_hex(data).startswith(history_id[14:]):
            raise ApplyFileError("history_corrupt", "The stored revision does not match its id.")
        return data

    def list(self) -> list[HistoryEntry]:
        """Complete revisions, newest first. A file that is unreadable, not regular or does not hash to its name is skipped."""
        entries = []
        for path in self._dir.glob("*.json"):
            history_id = path.stem
            if not _HISTORY_ID.fullmatch(history_id):
                continue
            try:
                data = self.load(history_id)
            except ApplyFileError:
                continue
            entries.append(HistoryEntry(history_id, sha256_hex(data), int(history_id[:13])))
        return sorted(entries, key=lambda e: e.history_id, reverse=True)

    def _prune(self, keep_id: str, protect: Iterable[str | None] = ()) -> None:
        """Deletes the oldest revisions beyond the retention count. Never deleted: `keep_id` (just saved), the
        revision `applied.json` names and those in `protect`. They count towards the retention."""
        protected = {keep_id, *(p for p in protect if p is not None)}
        try:
            applied = read_applied(self._state_dir)
        except ApplyFileError:
            applied = None  # untrusted: the applier refuses every operation until it is fixed
        if applied is not None and applied.history_id is not None:
            protected.add(applied.history_id)
        entries = self.list()  # newest first
        kept = sum(1 for e in entries if e.history_id in protected)
        others = [e for e in entries if e.history_id not in protected]
        for entry in others[max(0, self._keep - kept) :]:
            (self._dir / f"{entry.history_id}.json").unlink(missing_ok=True)
