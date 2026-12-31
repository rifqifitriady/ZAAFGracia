"""Secret endpoints (E2 spec 9.2, 10.4): write-only, `admin` on the set, every action audited. A value is
checked for form, sealed and stored; it is never returned, logged, put in an error or in the audit row."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

import psycopg
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from gateway_control.audit import audited, write
from gateway_control.problems import Problem, read_json
from gateway_control.rbac import SetAccess, set_access
from gateway_control.secret_keys import FileKeyWrap, value_aad
from gateway_control.services import get_services
from gateway_control.store import secrets as store
from gateway_control.store.pool import utc_iso

SECRET_ID_PATTERN = r"^[a-z][a-z0-9-]{0,62}$"
SECRET_ID_RE = re.compile(SECRET_ID_PATTERN)
MAX_VALUE_BYTES = 1_048_576  # the same limit the node enforces per secret (SECRET_TOO_LARGE)
# The minimum is 16 bytes and the digest is a plain SHA-256 (the node's contract; it is not secret by design). A `client_secret`
# must be a generated value of high entropy (the identity provider's own), never a chosen one: documented in OPERATIONS.
MIN_CLIENT_SECRET_BYTES = 16
MEDIA_TYPES = ("application/x-pem-file", "application/octet-stream")

router = APIRouter(prefix="/api/v1")


class CreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=SECRET_ID_PATTERN)
    kind: Literal["tls_private_key", "tls_certificate", "ca_bundle", "client_secret"]
    media_type: Literal["application/x-pem-file", "application/octet-stream"] = "application/x-pem-file"
    value: str = Field(min_length=1, max_length=MAX_VALUE_BYTES)


class VersionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    media_type: Literal["application/x-pem-file", "application/octet-stream"] = "application/x-pem-file"
    value: str = Field(min_length=1, max_length=MAX_VALUE_BYTES)


def _key_wrap(request: Request) -> FileKeyWrap:
    key_wrap = get_services(request).key_wrap
    if key_wrap is None:
        raise Problem(503, "secrets_not_configured", "The control plane has no secrets section in its configuration.")
    return key_wrap


def encode_value(text: str) -> bytes:
    """The value as stored: UTF-8 bytes, at most `MAX_VALUE_BYTES` of them. The request field limit counts
    characters, so a value of multi-byte characters is refused here, before anything is sealed."""
    raw = text.encode()
    if len(raw) > MAX_VALUE_BYTES:
        raise Problem(422, "secret_too_large", "The value is larger than 1048576 bytes.")
    return raw


_PEM_BEGIN = re.compile(rb"-----BEGIN ([A-Z0-9 ]+)-----")
_PEM_WHITE_SPACE = b" \t\n\r\x0b\x0c"
_PRIVATE_KEY_LABELS = (b"PRIVATE KEY", b"RSA PRIVATE KEY", b"EC PRIVATE KEY")


def _pem_labels(value: bytes) -> tuple[list[bytes], bool]:
    """The labels of the PEM blocks that make up `value` and whether anything but white space lies outside
    them. One left-to-right pass: each block starts where the previous one ended (after white space) and ends
    at the first matching END line, and a block that does not end makes the value unusable at once, so the time
    is linear in the size of the value (a pattern with a lazy body is quadratic on many BEGIN lines)."""
    labels: list[bytes] = []
    position, size = 0, len(value)
    while True:
        while position < size and value[position] in _PEM_WHITE_SPACE:
            position += 1
        if position == size:
            return labels, False
        begin = _PEM_BEGIN.match(value, position)
        if begin is None:
            return labels, True
        end_marker = b"-----END " + begin.group(1) + b"-----"
        end = value.find(end_marker, begin.end())
        if end < 0:
            return labels, True
        labels.append(begin.group(1))
        position = end + len(end_marker)


def check_form(kind: str, value: bytes) -> None:
    """The value has the form its kind promises. The error never repeats any part of it. A certificate and
    a bundle of authorities hold CERTIFICATE blocks and nothing else (a private key next to them would be
    stored and sent as public material); a private key is exactly one key block and nothing else."""
    invalid = Problem(422, "secret_invalid", "The value is not valid for this kind of secret.")
    try:
        if kind == "tls_private_key":
            labels, extra = _pem_labels(value)
            if extra or len(labels) != 1 or labels[0] not in _PRIVATE_KEY_LABELS:
                raise invalid
            serialization.load_pem_private_key(value, password=None)
        elif kind in ("tls_certificate", "ca_bundle"):
            labels, extra = _pem_labels(value)
            if extra or not labels or any(label != b"CERTIFICATE" for label in labels):
                raise invalid
            if not x509.load_pem_x509_certificates(value):
                raise invalid
        elif kind == "client_secret":
            if len(value) < MIN_CLIENT_SECRET_BYTES:
                raise invalid
            if any(byte < 0x20 or byte > 0x7E for byte in value):
                # RFC 6749 appendix A.2: client-secret = *VSCHAR, %x20-7E. A trailing newline from a copy would
                # otherwise be stored, rolled out, and refused by the identity provider on every call.
                raise Problem(422, "secret_invalid", "A client secret may only hold printable ASCII characters (0x20-0x7E; no control character, no newline).")
    except Problem:
        raise
    except Exception:  # cryptography raises ValueError, TypeError and UnsupportedAlgorithm
        raise invalid from None


def _version_json(version: store.VersionRow, kind: str) -> dict[str, Any]:
    return {
        "version": version.version,
        "media_type": version.media_type,
        # a prefix of the digest of a client secret would help to confirm a guess: not shown for that kind
        "sha256_prefix": None if kind == "client_secret" else version.sha256.hex()[:8],
        "created_by": version.created_by,
        "created_at": utc_iso(version.created_at),
        "retired_at": utc_iso(version.retired_at) if version.retired_at else None,
        "revoked_at": utc_iso(version.revoked_at) if version.revoked_at else None,
    }


def secret_json(secret: store.SecretRow, versions: list[store.VersionRow], *, newest: int | None = None) -> dict[str, Any]:
    """`newest` keeps only the last versions (the listing); `versions_total` always counts all of them."""
    shown = versions if newest is None else versions[-newest:]
    return {
        "id": secret.secret_id,
        "kind": secret.kind,
        "created_by": secret.created_by,
        "created_at": utc_iso(secret.created_at),
        "versions_total": len(versions),
        "versions": [_version_json(v, secret.kind) for v in shown],
    }


MAX_VERSION_DIGITS = 10  # 2**31 - 1 has ten digits


def _version_number(raw: str) -> int:
    """ASCII digits only, no leading zero (one path per version) and a bounded length: `isdigit()` alone accepts
    digits of other scripts and superscripts, and `int()` refuses a very long string, which would be a 500
    instead of a 404."""
    if not (raw.isascii() and raw.isdigit() and raw[0] != "0" and len(raw) <= MAX_VERSION_DIGITS and 0 < int(raw) < 2**31):
        raise Problem(404, "secret_not_found", "No such secret version.")
    return int(raw)


@router.get("/deployment-sets/{set_id}/secrets")
async def list_secrets(request: Request, access: SetAccess = Depends(set_access("admin", "secret.list"))) -> JSONResponse:
    _key_wrap(request)
    async with get_services(request).db.connection() as conn, conn.transaction():
        found = await store.all_secrets(conn, access.deployment_set.id)
    return JSONResponse({"secrets": [secret_json(s, v, newest=store.LISTED_VERSIONS) for s, v in found]})


@router.post("/deployment-sets/{set_id}/secrets")
async def create_secret(request: Request, access: SetAccess = Depends(set_access("admin", "secret.create"))) -> JSONResponse:
    services = get_services(request)
    entry = access.audit_entry(request, "secret.create")
    async with audited(services.db, entry):
        key_wrap = _key_wrap(request)
        body = await read_json(request, CreateBody)
        entry.details.update(secret_id=body.id, secret_kind=body.kind)
        value = encode_value(body.value)
        check_form(body.kind, value)
        set_id = access.deployment_set.id
        try:
            async with services.db.connection() as conn, conn.transaction():
                await store.lock_set_secrets(conn, set_id)
                if await store.count_secrets(conn, set_id) >= store.MAX_SECRETS_PER_SET:
                    raise Problem(409, "secret_limit", "The set already holds the most secrets it may.")
                secret = await store.create_secret(conn, set_id, body.id, body.kind, access.caller.subject)
                sealed = key_wrap.seal(value, aad=value_aad(set_id, body.id, 1, body.kind))
                version = await store.add_version(
                    conn, set_id, body.id, 1, body.media_type, hashlib.sha256(value).digest(), sealed, access.caller.subject
                )
                entry.details.update(secret_version=1)
                await write(conn, entry, "ok")
        except psycopg.errors.UniqueViolation:
            raise Problem(409, "secret_exists", "A secret with this id exists in the set.") from None
    return JSONResponse(secret_json(secret, [version]), status_code=201)


@router.post("/deployment-sets/{set_id}/secrets/{secret_id}/versions")
async def add_version(
    request: Request, secret_id: str, access: SetAccess = Depends(set_access("admin", "secret.version"))
) -> JSONResponse:
    services = get_services(request)
    entry = access.audit_entry(request, "secret.version")
    async with audited(services.db, entry):
        key_wrap = _key_wrap(request)
        body = await read_json(request, VersionBody)
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            secret = await store.get_secret(conn, set_id, secret_id, lock=True) if SECRET_ID_RE.fullmatch(secret_id) else None
            if secret is None:
                raise Problem(404, "secret_not_found", "No such secret.")
            entry.details.update(secret_id=secret_id, secret_kind=secret.kind)
            value = encode_value(body.value)
            check_form(secret.kind, value)
            try:
                number = await store.next_version(conn, set_id, secret_id)
            except store.VersionLimit:
                raise Problem(409, "secret_limit", "The secret already has the most versions it may.") from None
            sealed = key_wrap.seal(value, aad=value_aad(set_id, secret_id, number, secret.kind))
            await store.add_version(conn, set_id, secret_id, number, body.media_type, hashlib.sha256(value).digest(), sealed, access.caller.subject)
            entry.details.update(secret_version=number)
            versions = await store.versions_of(conn, set_id, secret_id)
            await write(conn, entry, "ok")
    return JSONResponse(secret_json(secret, versions), status_code=201)


async def _mark(request: Request, secret_id: str, raw_version: str, access: SetAccess, action: str, *, revoke: bool) -> JSONResponse:
    services = get_services(request)
    entry = access.audit_entry(request, action)
    async with audited(services.db, entry):
        _key_wrap(request)
        number = _version_number(raw_version)
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            secret = await store.get_secret(conn, set_id, secret_id, lock=True) if SECRET_ID_RE.fullmatch(secret_id) else None
            if secret is None or await store.mark(conn, set_id, secret_id, number, revoke=revoke, actor=access.caller.subject) is None:
                raise Problem(404, "secret_not_found", "No such secret version.")
            entry.details.update(secret_id=secret_id, secret_version=number, secret_kind=secret.kind)
            versions = await store.versions_of(conn, set_id, secret_id)
            await write(conn, entry, "ok")
    return JSONResponse(secret_json(secret, versions))


@router.post("/deployment-sets/{set_id}/secrets/{secret_id}/versions/{version}/retire")
async def retire(request: Request, secret_id: str, version: str, access: SetAccess = Depends(set_access("admin", "secret.retire"))) -> JSONResponse:
    return await _mark(request, secret_id, version, access, "secret.retire", revoke=False)


@router.post("/deployment-sets/{set_id}/secrets/{secret_id}/versions/{version}/revoke")
async def revoke(request: Request, secret_id: str, version: str, access: SetAccess = Depends(set_access("admin", "secret.revoke"))) -> JSONResponse:
    return await _mark(request, secret_id, version, access, "secret.revoke", revoke=True)


@router.delete("/deployment-sets/{set_id}/secrets/{secret_id}")
async def delete_secret(request: Request, secret_id: str, access: SetAccess = Depends(set_access("admin", "secret.delete"))) -> Response:
    services = get_services(request)
    entry = access.audit_entry(request, "secret.delete")
    async with audited(services.db, entry):
        _key_wrap(request)
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            secret = await store.get_secret(conn, set_id, secret_id, lock=True) if SECRET_ID_RE.fullmatch(secret_id) else None
            if secret is None:
                raise Problem(404, "secret_not_found", "No such secret.")
            entry.details.update(secret_id=secret_id, secret_kind=secret.kind)
            if await store.is_pinned(conn, set_id, secret_id):
                raise Problem(409, "secret_in_use", "A published revision pins this secret; revoke its versions instead.")
            try:
                await store.delete_secret(conn, set_id, secret_id)
            except psycopg.errors.ForeignKeyViolation:
                # A publish pinned a version after the check above: the foreign key is the last word.
                raise Problem(409, "secret_in_use", "A published revision pins this secret; revoke its versions instead.") from None
            await write(conn, entry, "ok")
    return Response(status_code=204)
