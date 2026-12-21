"""The types a plugin author works with (SDK `gateway.python/v1`).

A handler receives one frozen `Request` and returns `Continue` (optionally with
header mutations) or `Reject`. The gateway validates every answer again: a
header the binding does not own, a protected header or an out-of-range reject
is refused there, whatever this module allowed.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

SDK_VERSION = "gateway.python/v1"

# Limits of the wire contract (C4 spec section 8). They are repeated here only
# so a mistake fails in the plugin's own traceback instead of as a bare
# `invalid_reject` at the gateway.
MAX_REJECT_BODY_BYTES = 4096
MAX_REJECT_HEADERS = 8
REJECT_HEADER_NAMES = frozenset({"content-type", "retry-after", "www-authenticate"})
REJECT_CONTENT_TYPES = frozenset(
    {"text/plain; charset=utf-8", "application/json", "application/problem+json"}
)


class Headers(Mapping[str, tuple[str, ...]]):
    """Request headers: a read-only, case-insensitive multi-map.

    `headers["x-user"]` is the tuple of every value in the order received and
    raises `KeyError` when the header is absent; `headers.first("x-user")` is
    the first value or a default. Iteration yields lowercase names. Only the
    headers the binding lists in `input_headers` are ever present.
    """

    __slots__ = ("_items",)

    def __init__(self, items: Iterable[tuple[str, Iterable[str]]] = ()) -> None:
        merged: dict[str, list[str]] = {}
        for name, values in items:
            merged.setdefault(name.lower(), []).extend(values)
        self._items = {name: tuple(values) for name, values in merged.items()}

    def __getitem__(self, name: str) -> tuple[str, ...]:
        return self._items[name.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name.lower() in self._items

    def first(self, name: str, default: str | None = None) -> str | None:
        values = self._items.get(name.lower())
        return values[0] if values else default

    def __repr__(self) -> str:
        # Names only: a value may be personal data and must not reach a log by accident.
        return f"Headers(names={sorted(self._items)!r})"


@dataclass(frozen=True, slots=True)
class Request:
    """What the gateway tells the plugin about one request.

    `path` is the effective path without the query string. `headers` holds only
    the binding's `input_headers`. `config` is the binding's `config`, deeply
    read-only (mappings and tuples). The request body, the query string,
    credentials and the client address are never present.
    """

    method: str
    path: str
    route_id: str
    request_id: str
    headers: Headers
    config: Mapping[str, Any]

    def __repr__(self) -> str:
        return f"Request(method={self.method!r}, route_id={self.route_id!r}, request_id={self.request_id!r})"


def _header_name(name: str) -> str:
    if not isinstance(name, str) or not name or name != name.strip() or any(c.isspace() for c in name):
        raise ValueError("a header name must be a non-empty string without whitespace")
    return name.lower()


@dataclass(frozen=True, slots=True)
class Mutation:
    """One change to a request header. Build it with `set`, `append` or `remove`.

    The gateway accepts only headers the binding lists in `owned_headers`; any
    other name makes the whole answer invalid.
    """

    op: Literal["set", "append", "remove"]
    name: str
    values: tuple[str, ...] = ()

    @classmethod
    def set(cls, name: str, *values: str) -> Mutation:
        """Replaces every value of the header with `values` (at least one)."""
        return cls("set", _header_name(name), _values(values))

    @classmethod
    def append(cls, name: str, *values: str) -> Mutation:
        """Adds `values` (at least one) after the values already present."""
        return cls("append", _header_name(name), _values(values))

    @classmethod
    def remove(cls, name: str) -> Mutation:
        """Removes the header."""
        return cls("remove", _header_name(name), ())


def _values(values: tuple[str, ...]) -> tuple[str, ...]:
    if not values or not all(isinstance(v, str) for v in values):
        raise ValueError("set and append need at least one string value")
    return values


@dataclass(frozen=True, slots=True)
class Continue:
    """Let the request go on, after applying `mutations` in order."""

    mutations: tuple[Mutation, ...] = ()

    def __post_init__(self) -> None:
        mutations = tuple(self.mutations)
        if not all(isinstance(m, Mutation) for m in mutations):
            raise TypeError("Continue(mutations=...) takes Mutation objects")
        object.__setattr__(self, "mutations", mutations)


@dataclass(frozen=True, slots=True)
class Reject:
    """Answer the request with a 4xx instead of forwarding it.

    Only a binding with `allow_reject: true` may do this. `status` is 400-499,
    `body` at most 4096 bytes, and at most 8 `headers` named `content-type`
    (`text/plain; charset=utf-8`, `application/json` or
    `application/problem+json`), `retry-after` or `www-authenticate`.
    """

    status: int
    body: bytes | str = b""
    headers: tuple[tuple[str, str], ...] = field(default=())

    def __post_init__(self) -> None:
        if isinstance(self.status, bool) or not isinstance(self.status, int) or not 400 <= self.status <= 499:
            raise ValueError("a reject status must be an integer from 400 to 499")
        body = self.body.encode() if isinstance(self.body, str) else bytes(self.body)
        if len(body) > MAX_REJECT_BODY_BYTES:
            raise ValueError(f"a reject body is at most {MAX_REJECT_BODY_BYTES} bytes")
        headers = tuple((_header_name(name), str(value)) for name, value in self.headers)
        if len(headers) > MAX_REJECT_HEADERS:
            raise ValueError(f"a reject has at most {MAX_REJECT_HEADERS} headers")
        for name, value in headers:
            if name not in REJECT_HEADER_NAMES:
                raise ValueError("a reject may only carry content-type, retry-after and www-authenticate")
            if name == "content-type" and value not in REJECT_CONTENT_TYPES:
                raise ValueError("a reject content-type is text/plain; charset=utf-8, application/json or application/problem+json")
        object.__setattr__(self, "body", body)
        object.__setattr__(self, "headers", headers)
