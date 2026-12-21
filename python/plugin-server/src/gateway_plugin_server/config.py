"""The plugin server's own configuration file (`/etc/gateway-plugin/server.json`)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

MAX_CONFIG_BYTES = 65536

# The bounds are the gateway's `plugin_servers[]` bounds (C4 spec section 6.1), so a
# value the gateway accepts is a value this server accepts.
MAX_IN_FLIGHT = (1, 1024)
MAX_REQUEST_BYTES = (1024, 1048576)
MAX_RESPONSE_BYTES = (256, 1048576)
MAX_SOCKET_PATH_BYTES = 100
MAX_KEY_ECHO_CHARS = 64


class ConfigError(Exception):
    """The server configuration is unusable. The message names the field, never a value."""


@dataclass(frozen=True, slots=True)
class ServerConfig:
    socket_path: str
    plugin_dir: str
    max_in_flight: int = 64
    max_request_bytes: int = 32768
    max_response_bytes: int = 16384


def _absolute_path(raw: dict[str, object], key: str, max_bytes: int | None = None) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.startswith("/") or "\0" in value:
        raise ConfigError(f"{key} must be an absolute path")
    try:
        encoded = value.encode()
    except UnicodeEncodeError:
        raise ConfigError(f"{key} must be an absolute path") from None
    if max_bytes is not None and len(encoded) > max_bytes:
        raise ConfigError(f"{key} is at most {max_bytes} bytes")
    return value


def _bounded(raw: dict[str, object], key: str, default: int, bounds: tuple[int, int]) -> int:
    value = raw.get(key, default)
    low, high = bounds
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{key} must be an integer from {low} to {high}")
    return value


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def parse_config(raw: object) -> ServerConfig:
    """Checks a decoded JSON document; unknown keys are refused."""
    if not isinstance(raw, dict):
        raise ConfigError("the configuration must be a JSON object")
    known = {"socket_path", "plugin_dir", "max_in_flight", "max_request_bytes", "max_response_bytes"}
    unknown = sorted(set(raw) - known)
    if unknown:
        key = unknown[0]
        if len(key) > MAX_KEY_ECHO_CHARS:
            key = key[:MAX_KEY_ECHO_CHARS] + "..."
        raise ConfigError(f"unknown configuration key {key!r}")
    return ServerConfig(
        socket_path=_absolute_path(raw, "socket_path", MAX_SOCKET_PATH_BYTES),
        plugin_dir=_absolute_path(raw, "plugin_dir"),
        max_in_flight=_bounded(raw, "max_in_flight", 64, MAX_IN_FLIGHT),
        max_request_bytes=_bounded(raw, "max_request_bytes", 32768, MAX_REQUEST_BYTES),
        max_response_bytes=_bounded(raw, "max_response_bytes", 16384, MAX_RESPONSE_BYTES),
    )


def load_config(path: str | Path) -> ServerConfig:
    """Reads and checks the file. A duplicate key anywhere in it is refused, as the
    gateway's own parser does; a path that cannot be opened (a NUL, an unencodable
    character) is reported as unreadable."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as error:
        raise ConfigError(f"cannot read the configuration file: {error.strerror}") from error
    except ValueError:
        raise ConfigError("cannot read the configuration file: the path is not valid") from None
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError(f"the configuration file is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        raw = json.loads(data, object_pairs_hook=_no_duplicate_keys)
    except ValueError as error:
        if str(error) == "duplicate key":
            raise ConfigError("the configuration file has a duplicate key") from None
        raise ConfigError("the configuration file is not valid JSON") from error
    return parse_config(raw)
