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
    if max_bytes is not None and len(value.encode()) > max_bytes:
        raise ConfigError(f"{key} is at most {max_bytes} bytes")
    return value


def _bounded(raw: dict[str, object], key: str, default: int, bounds: tuple[int, int]) -> int:
    value = raw.get(key, default)
    low, high = bounds
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{key} must be an integer from {low} to {high}")
    return value


def parse_config(raw: object) -> ServerConfig:
    """Checks a decoded JSON document; unknown keys are refused."""
    if not isinstance(raw, dict):
        raise ConfigError("the configuration must be a JSON object")
    known = {"socket_path", "plugin_dir", "max_in_flight", "max_request_bytes", "max_response_bytes"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"unknown configuration key {unknown[0]!r}")
    return ServerConfig(
        socket_path=_absolute_path(raw, "socket_path", MAX_SOCKET_PATH_BYTES),
        plugin_dir=_absolute_path(raw, "plugin_dir"),
        max_in_flight=_bounded(raw, "max_in_flight", 64, MAX_IN_FLIGHT),
        max_request_bytes=_bounded(raw, "max_request_bytes", 32768, MAX_REQUEST_BYTES),
        max_response_bytes=_bounded(raw, "max_response_bytes", 16384, MAX_RESPONSE_BYTES),
    )


def load_config(path: str | Path) -> ServerConfig:
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as error:
        raise ConfigError(f"cannot read the configuration file: {error.strerror}") from error
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError(f"the configuration file is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        raw = json.loads(data)
    except ValueError as error:
        raise ConfigError("the configuration file is not valid JSON") from error
    return parse_config(raw)
