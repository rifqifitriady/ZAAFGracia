"""The types a plugin author works with (SDK `gateway.python/v1`).

A handler receives one frozen `Request` and returns `Continue` (optionally with
header mutations) or `Reject`. The gateway validates every answer again: a
header the binding does not own, a protected header or an out-of-range reject
is refused there, whatever this module allowed. What this module does check is
every limit of the wire contract that does not depend on the binding, so a
mistake raises in the plugin's own traceback instead of reaching the gateway
as a bare `invalid_mutation` or `invalid_reject`.
"""

from __future__ import annotations

import re
import string
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

SDK_VERSION = "gateway.python/v1"

# Limits of the wire contract, the same numbers the gateway enforces
# (crates/gateway-lua/src/output.rs for mutations and
# crates/gateway-runtime/src/python_plugin/output.rs for rejects).
MAX_MUTATIONS = 32
MAX_VALUES_PER_MUTATION = 16
MAX_NAME_BYTES = 128
MAX_VALUE_BYTES = 4096
MAX_MUTATION_BYTES = 16 * 1024  # lowercase names plus values of one Continue
MAX_REJECT_BODY_BYTES = 4096
MAX_REJECT_HEADERS = 8
MAX_REJECT_HEADER_VALUE_BYTES = 1024
REJECT_HEADER_NAMES = frozenset({"content-type", "retry-after", "www-authenticate"})
REJECT_CONTENT_TYPES = frozenset(
    {"text/plain; charset=utf-8", "application/json", "application/problem+json"}
)

# RFC 9110 token characters: what a header name may be made of.
_TOKEN_CHARACTERS = frozenset(string.ascii_letters + string.digits + "!#$%&'*+-.^_`|~")
# A mutation value: visible ASCII, space and tab.
_MUTATION_VALUE = re.compile(r"[\t\x20-\x7e]*")
# A reject header value: visible ASCII and space.
_REJECT_VALUE = re.compile(r"[\x20-\x7e]*")
_ASCII_LOWER = {code: code + 32 for code in range(ord("A"), ord("Z") + 1)}


def _fold(name: str) -> str:
    """Lowercases ASCII letters only, as the gateway does (`to_ascii_lowercase`)."""
    return name.translate(_ASCII_LOWER)


class Headers(Mapping[str, tuple[str, ...]]):
    """Request headers: a read-only, case-insensitive multi-map.

    `headers["x-user"]` is the tuple of every value in the order received and
    raises `KeyError` when the header is absent (or the key is not a string);
    `headers.first("x-user")` is the first value, or the default when the
    header is absent or has no value. Names fold ASCII letters only. Iteration
    yields lowercase names. Only the headers the binding lists in
    `input_headers` are ever present.
    """

    __slots__ = ("_items",)

    def __init__(self, items: Iterable[tuple[str, Iterable[str]]] = ()) -> None:
        merged: dict[str, list[str]] = {}
        for name, values in items:
            if not isinstance(name, str):
                raise TypeError("a header name must be a string")
            if isinstance(values, (str, bytes, bytearray)):
                raise TypeError("header values must be an iterable of strings, not one string")
            collected = list(values)
            if not all(isinstance(v, str) for v in collected):
                raise TypeError("header values must be strings")
            merged.setdefault(_fold(name), []).extend(collected)
        self._items = {name: tuple(values) for name, values in merged.items()}

    def __getitem__(self, name: str) -> tuple[str, ...]:
        if not isinstance(name, str):
            raise KeyError(name)
        return self._items[_fold(name)]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and _fold(name) in self._items

    def first(self, name: str, default: str | None = None) -> str | None:
        values = self._items.get(_fold(name)) if isinstance(name, str) else None
        return values[0] if values else default

    def __repr__(self) -> str:
        # Names only: a value may be personal data and must not reach a log by accident.
        return f"Headers(names={sorted(self._items)!r})"


@dataclass(frozen=True, slots=True)
class Request:
    """What the gateway tells the plugin about one request.

    `path` is the effective path without the query string. `headers` holds only
    the binding's `input_headers`. `config` is the binding's `config`; the
    plugin server hands the handler a deeply read-only copy (mappings and
    tuples). The request body, the query string, credentials and the client
    address are never present.

    A request compares by value and has no hash on purpose: it carries
    mappings, so it cannot be a dictionary key or a set member.
    """

    method: str
    path: str
    route_id: str
    request_id: str
    headers: Headers
    config: Mapping[str, Any]

    def __repr__(self) -> str:
        return f"Request(method={self.method!r}, route_id={self.route_id!r}, request_id={self.request_id!r})"

    def __hash__(self) -> int:
        raise TypeError("a Request is not hashable")


def _header_name(name: str) -> str:
    """A valid header name, lowercased: token characters only, 1 to 128 bytes."""
    if not isinstance(name, str) or not name or not _TOKEN_CHARACTERS.issuperset(name):
        raise ValueError("a header name must be a non-empty string of header token characters")
    if len(name) > MAX_NAME_BYTES:
        raise ValueError(f"a header name is at most {MAX_NAME_BYTES} bytes")
    return _fold(name)


@dataclass(frozen=True, slots=True)
class Mutation:
    """One change to a request header. Build it with `set`, `append` or `remove`.

    Checked on construction against the wire limits: a name of token
    characters (at most 128 bytes, lowercased), and for `set` and `append` one
    to 16 values of visible ASCII, space or tab, at most 4096 bytes each;
    `remove` takes none. The gateway accepts only headers the binding lists in
    `owned_headers`; any other name makes the whole answer invalid.
    """

    op: Literal["set", "append", "remove"]
    name: str
    values: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.op not in ("set", "append", "remove"):
            raise ValueError("a mutation op is set, append or remove")
        name = _header_name(self.name)
        if not isinstance(self.values, (tuple, list)):
            raise ValueError("mutation values are a tuple of strings")
        values = tuple(self.values)
        if self.op == "remove":
            if values:
                raise ValueError("remove takes no values")
        else:
            if not values or len(values) > MAX_VALUES_PER_MUTATION:
                raise ValueError(f"set and append need 1 to {MAX_VALUES_PER_MUTATION} values")
            for value in values:
                if not isinstance(value, str):
                    raise ValueError("a mutation value must be a string")
                if len(value) > MAX_VALUE_BYTES:
                    raise ValueError(f"a mutation value is at most {MAX_VALUE_BYTES} bytes")
                if not _MUTATION_VALUE.fullmatch(value):
                    raise ValueError("a mutation value is visible ASCII, space or tab")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "values", values)

    @classmethod
    def set(cls, name: str, *values: str) -> Mutation:
        """Replaces every value of the header with `values` (at least one)."""
        return cls("set", name, values)

    @classmethod
    def append(cls, name: str, *values: str) -> Mutation:
        """Adds `values` (at least one) after the values already present."""
        return cls("append", name, values)

    @classmethod
    def remove(cls, name: str) -> Mutation:
        """Removes the header."""
        return cls("remove", name, ())

    def __repr__(self) -> str:
        # The values are not shown: they may carry personal data.
        return f"Mutation(op={self.op!r}, name={self.name!r}, values=<{len(self.values)}>)"


@dataclass(frozen=True, slots=True, init=False)
class Continue:
    """Let the request go on, after applying `mutations` in order.

    At most 32 mutations, and at most 16 KiB of lowercase names plus values in
    all.
    """

    mutations: tuple[Mutation, ...]

    def __init__(self, mutations: Iterable[Mutation] = ()) -> None:
        checked = tuple(mutations)
        if not all(isinstance(m, Mutation) for m in checked):
            raise TypeError("Continue(mutations=...) takes Mutation objects")
        if len(checked) > MAX_MUTATIONS:
            raise ValueError(f"a Continue has at most {MAX_MUTATIONS} mutations")
        if sum(len(m.name) + sum(len(v) for v in m.values) for m in checked) > MAX_MUTATION_BYTES:
            raise ValueError(f"a Continue carries at most {MAX_MUTATION_BYTES} bytes of header names and values")
        object.__setattr__(self, "mutations", checked)

    def __repr__(self) -> str:
        return f"Continue(mutations={[(m.op, m.name) for m in self.mutations]!r})"


@dataclass(frozen=True, slots=True, init=False)
class Reject:
    """Answer the request with a 4xx instead of forwarding it.

    Only a binding with `allow_reject: true` may do this. `status` is 400-499;
    `body` is text (encoded as UTF-8) or bytes, at most 4096 bytes; `headers`
    are (name, value) pairs of at most 8 entries, named `content-type`
    (`text/plain; charset=utf-8`, `application/json` or
    `application/problem+json`), `retry-after` or `www-authenticate`, each name
    at most once, each value visible ASCII or space and at most 1024 bytes.
    Anything that is not text or bytes where text or bytes belong raises
    `TypeError`; an out-of-range value raises `ValueError`.
    """

    status: int
    body: bytes
    headers: tuple[tuple[str, str], ...]

    def __init__(
        self,
        status: int,
        body: bytes | bytearray | memoryview | str = b"",
        headers: Iterable[tuple[str, str]] = (),
    ) -> None:
        if isinstance(status, bool) or not isinstance(status, int) or not 400 <= status <= 499:
            raise ValueError("a reject status must be an integer from 400 to 499")
        if isinstance(body, str):
            raw = body.encode()
        elif isinstance(body, (bytes, bytearray, memoryview)):
            raw = bytes(body)
        else:
            raise TypeError("a reject body is text or bytes")
        if len(raw) > MAX_REJECT_BODY_BYTES:
            raise ValueError(f"a reject body is at most {MAX_REJECT_BODY_BYTES} bytes")
        if isinstance(headers, (str, bytes, bytearray)):
            raise TypeError("reject headers are an iterable of (name, value) pairs")
        pairs = tuple(headers)
        if len(pairs) > MAX_REJECT_HEADERS:
            raise ValueError(f"a reject has at most {MAX_REJECT_HEADERS} headers")
        checked: list[tuple[str, str]] = []
        for pair in pairs:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise TypeError("a reject header is a (name, value) pair")
            name, value = pair
            if not isinstance(name, str) or not isinstance(value, str):
                raise TypeError("a reject header name and value are strings")
            name = _fold(name)
            if name not in REJECT_HEADER_NAMES:
                raise ValueError("a reject may only carry content-type, retry-after and www-authenticate")
            if any(name == seen for seen, _ in checked):
                raise ValueError("a reject header name may not appear more than once")
            if not _REJECT_VALUE.fullmatch(value):
                raise ValueError("a reject header value is visible ASCII or space")
            if len(value) > MAX_REJECT_HEADER_VALUE_BYTES:
                raise ValueError(f"a reject header value is at most {MAX_REJECT_HEADER_VALUE_BYTES} bytes")
            if name == "content-type" and value not in REJECT_CONTENT_TYPES:
                raise ValueError("a reject content-type is text/plain; charset=utf-8, application/json or application/problem+json")
            checked.append((name, value))
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "body", raw)
        object.__setattr__(self, "headers", tuple(checked))

    def __repr__(self) -> str:
        # Neither the body nor a header value is shown: they may carry personal data.
        return f"Reject(status={self.status!r}, body=<{len(self.body)} bytes>, headers={[n for n, _ in self.headers]!r})"
