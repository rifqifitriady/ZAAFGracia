"""TLS Secrets: read by name, checked for shape only, held in memory (K1 design 10.6).

Only the Secrets a set lists in `tls_secrets` are read, each by `get` from the Gateway's namespace,
every `secrets.poll_seconds`. A Secret is `kubernetes.io/tls` with `tls.crt` and `tls.key`; the
controller checks the shape (PEM blocks, sizes) and does no cryptographic parsing: whether the chain
parses and the key matches is the node's decision and comes back as a NACK.

A value is `bytes` in a `HeldPin` inside the snapshot that carries it, and nowhere else: not in a log
(the log writes only its closed fields), not in a metric label, not in a status message, not in an
exception, not in a `repr`. A failed read leaves the previous state in place, so the last good
generation keeps being served from the pins it already holds.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from gateway_controller.adapter import CERTIFICATE_INVALID, SECRET_FORBIDDEN, SecretRefs, secret_base
from gateway_controller.kube import SECRETS, ApiError, ApiUnavailable, Forbidden, KubeApi, NotFound
from gateway_controller.logs import log
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.settings import MAX_SECRETS_PER_SET, MAX_SECRETS_TOTAL, Settings

TLS_TYPE = "kubernetes.io/tls"
CERTIFICATE_KEY = "tls.crt"
PRIVATE_KEY_KEY = "tls.key"
MEDIA_TYPE = "application/x-pem-file"
MAX_VALUE_BYTES = 1_048_576  # one value (the node's limit)
MAX_BUNDLE_BYTES = 3_145_728  # all values of one snapshot (the node's limit)
MAX_BLOCKS = 16  # certificates in one chain
MAX_PARALLEL_READS = 8

_BODY = rb"[A-Za-z0-9+/=\r\n]+"
_CERTIFICATE_BLOCK = re.compile(rb"-----BEGIN CERTIFICATE-----(" + _BODY + rb")-----END CERTIFICATE-----")
_KEY_BLOCK = re.compile(rb"-----BEGIN ((?:RSA |EC )?PRIVATE KEY)-----(" + _BODY + rb")-----END \1-----")


@dataclass(frozen=True)
class HeldRef:
    """A `PinRef` of the distributor core: the id, the version (an integer, the core's type) and the digest.
    Only the id is shown in `repr`: the version and the digest derive from the value."""

    secret_id: str
    version: int = field(repr=False)  # the first 8 bytes of the value's digest: left out of `repr`
    sha256: bytes = field(repr=False)


@dataclass(frozen=True)
class HeldPin:
    """A `PinnedSecret` that carries its value. The value is left out of `repr`."""

    pin: HeldRef
    media_type: str
    value: bytes = field(repr=False, compare=False)


@dataclass(frozen=True)
class Loaded:
    """A Secret that passed the shape check: the ids the document refers to and the two pins."""

    refs: SecretRefs
    pins: tuple[HeldPin, HeldPin]

    @property
    def size(self) -> int:
        return sum(len(pin.value) for pin in self.pins)


State = Loaded | str  # a `Loaded`, or the fixed code the Secret failed with


def _pin(secret_id: str, value: bytes) -> HeldPin:
    digest = hashlib.sha256(value).digest()
    # The version is the first 8 bytes of the entry's digest as an integer: it changes with the value
    # and never repeats with other content (design 10.6; the core's version type is an integer).
    return HeldPin(HeldRef(secret_id, int.from_bytes(digest[:8], "big"), digest), MEDIA_TYPE, value)


def _blocks_only(value: bytes, pattern: re.Pattern[bytes], *, limit: int) -> int | None:
    """The number of PEM blocks if `value` is made of nothing but whitespace and blocks of `pattern`
    whose bodies are base64, else None."""
    count, position = 0, 0
    for found in pattern.finditer(value):
        if value[position : found.start()].strip():
            return None
        body = found.group(found.lastindex or 1)
        try:
            if not base64.b64decode(b"".join(body.split()), validate=True):
                return None
        except (binascii.Error, ValueError):
            return None
        count, position = count + 1, found.end()
        if count > limit:
            return None
    return count if not value[position:].strip() else None


def shape(certificate: bytes, key: bytes) -> bool:
    """One or more certificate blocks, exactly one private key block, each value within its limit."""
    if not certificate or not key or len(certificate) > MAX_VALUE_BYTES or len(key) > MAX_VALUE_BYTES:
        return False
    chain = _blocks_only(certificate, _CERTIFICATE_BLOCK, limit=MAX_BLOCKS)
    return bool(chain) and _blocks_only(key, _KEY_BLOCK, limit=1) == 1


def _encoded_limit(decoded: int) -> int:
    """The longest base64 text that can decode to `decoded` bytes or fewer (rounded up to whole groups)."""
    return 4 * ((decoded + 2) // 3)


def oversized(obj: dict[str, Any]) -> bool:
    """True if a value (or both together) is larger than the node's limit, judged from the length of the
    base64 text alone, before anything is decoded."""
    data = obj.get("data")
    if not isinstance(data, dict):
        return False
    lengths = [len(data[name]) for name in (CERTIFICATE_KEY, PRIVATE_KEY_KEY) if isinstance(data.get(name), str)]
    return any(length > _encoded_limit(MAX_VALUE_BYTES) for length in lengths) or sum(lengths) > _encoded_limit(MAX_BUNDLE_BYTES)


def parse(namespace: str, name: str, obj: dict[str, Any]) -> State:
    """The state of one Secret object: `Loaded`, or the code `certificate_invalid`. Never raises on content."""
    data = obj.get("data")
    if oversized(obj):
        return CERTIFICATE_INVALID
    if obj.get("type") != TLS_TYPE or not isinstance(data, dict) or set(data) != {CERTIFICATE_KEY, PRIVATE_KEY_KEY}:
        return CERTIFICATE_INVALID
    try:
        certificate = base64.b64decode(data[CERTIFICATE_KEY], validate=True)
        key = base64.b64decode(data[PRIVATE_KEY_KEY], validate=True)
    except (binascii.Error, ValueError, TypeError):
        return CERTIFICATE_INVALID
    if not shape(certificate, key):
        return CERTIFICATE_INVALID
    base = secret_base(namespace, name)
    refs = SecretRefs(f"{base}-crt", f"{base}-key")
    return Loaded(refs, (_pin(refs.certificate, certificate), _pin(refs.key, key)))


def bundle_within_limit(loaded: Iterable[Loaded]) -> bool:
    """The values of one snapshot together stay within the node's bundle limit."""
    return sum(item.size for item in loaded) <= MAX_BUNDLE_BYTES


class TlsSecrets:
    """The states of every Secret named in the configuration, refreshed by `poll_once` and `run`."""

    def __init__(self, api: KubeApi, settings: Settings, metrics: ControllerMetrics, on_change: Callable[[str, str], None] | None = None) -> None:
        self._api = api
        self._metrics = metrics
        self._on_change = on_change or (lambda namespace, name: None)
        self._poll_seconds = float(settings.secrets.poll_seconds)
        self.names: tuple[tuple[str, str], ...] = tuple(
            sorted({(entry.gateway_namespace, name) for entry in settings.sets for name in entry.tls_secrets})
        )
        if len(self.names) > MAX_SECRETS_TOTAL or any(len(entry.tls_secrets) > MAX_SECRETS_PER_SET for entry in settings.sets):
            raise ValueError("more TLS Secrets than the limits allow")
        self._state: dict[tuple[str, str], State] = {}
        self._epoch = 0  # `forget` ends it: a read that began in an earlier one stores nothing

    def known(self, namespace: str, names: Iterable[str]) -> bool:
        """True once every one of `names` has been read at least once."""
        return all((namespace, name) in self._state for name in names)

    def states(self, namespace: str, names: Iterable[str]) -> dict[str, State]:
        """The state of each of `names` that has been read."""
        return {name: self._state[(namespace, name)] for name in names if (namespace, name) in self._state}

    def forget(self) -> None:
        """Drops every Secret value held: a replica that stops leading keeps no key material."""
        self._epoch += 1
        self._state.clear()
        self._metrics.tls_secrets_loaded.set(0)

    def loaded(self) -> int:
        return sum(1 for state in self._state.values() if isinstance(state, Loaded))

    async def poll_once(self) -> None:
        gate = asyncio.Semaphore(MAX_PARALLEL_READS)

        async def one(namespace: str, name: str) -> None:
            async with gate:
                await self._read(namespace, name)

        outcomes = await asyncio.gather(*(one(namespace, name) for namespace, name in self.names), return_exceptions=True)
        self._metrics.tls_secrets_loaded.set(self.loaded())
        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError)]
        for failure in failures:
            log("tls_secret_read_failed", reason=type(failure).__name__)  # the type only, never the text
        if failures:
            raise failures[0]  # every Secret was still read; a failure of the callback ends the loop as before

    async def refresh(self, namespace: str, names: Iterable[str]) -> None:
        """Reads these Secrets now (a reconcile that finds one never read). Only names the configuration lists are read."""
        await asyncio.gather(*(self._read(namespace, name) for name in names if (namespace, name) in self.names))
        self._metrics.tls_secrets_loaded.set(self.loaded())

    async def run(self, stop: asyncio.Event, *, interval: float | None = None) -> None:
        """Polls until `stop` is set; the first pass runs at once."""
        while not stop.is_set():
            await self.poll_once()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), interval if interval is not None else self._poll_seconds)

    async def _read(self, namespace: str, name: str) -> None:
        key = (namespace, name)
        epoch = self._epoch
        result: str
        new: State | None
        try:
            obj = await self._api.get(SECRETS.at(namespace), name)
        except NotFound:
            result, new = "missing", CERTIFICATE_INVALID
        except Forbidden:
            result, new = "forbidden", SECRET_FORBIDDEN
        except ApiUnavailable as error:
            # A Secret too large to read is invalid; any other failure keeps what was known.
            result, new = ("too_large", CERTIFICATE_INVALID) if error.reason == "response_too_large" else ("unavailable", None)
        except ApiError:
            result, new = "unavailable", None
        else:
            new = parse(namespace, name, obj)
            result = "ok" if isinstance(new, Loaded) else ("too_large" if oversized(obj) else "invalid")
        self._metrics.secret_reads.inc(result=result)
        log("secret_read", level="info" if result == "ok" else "warn", result=result)  # no name and no value (design 15)
        if epoch != self._epoch:
            return  # `forget` ran while this read was in flight: key material is not kept by a replica that stopped leading
        if new is None or self._state.get(key) == new:
            return
        self._state[key] = new
        log("tls_secret_changed", result=result)  # no name and no value: the metric carries the same result
        self._on_change(namespace, name)
