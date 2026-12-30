"""Key set, consumer and credential endpoints (E2 spec 10.1). A key is generated here, returned once with
`Cache-Control: no-store` and never stored: the database holds its verifier only. Every change runs in one
transaction that also bumps the key set generation, writes the changelog, the audit row and the outbox row.

A key set is of kind `api_key` (credentials are keys, with verifier keys) or `client_cert` (credentials are matches on a
certificate's names or key hash, plus revocations of certificates nobody registered; nothing secret, no verifier key).
The endpoints of one kind answer 409 `key_set_kind_mismatch` on a set of the other.

`viewer` reads, `publisher` changes consumers and credentials, `admin` creates and deletes key sets and rotates
verifier keys: creating a key grants API access, so it is a publishing decision, not an editor's."""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from gateway_control import api_keys
from gateway_control.audit import audited, write
from gateway_control.problems import CLEAN_TEXT_PATTERN, Problem, if_match_of, parse_if_match, read_json
from gateway_control.rbac import SetAccess, set_access
from gateway_control.secret_keys import FileKeyWrap, KeyWrapError
from gateway_control.services import get_services
from gateway_control.store import credentials as store
from gateway_control.store import sets as sets_store
from gateway_control.store.pool import Connection, utc_iso

KEY_SET_PATTERN = r"^[a-z][a-z0-9-]{0,62}$"
CONSUMER_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
TENANT_PATTERN = r"^[a-z][a-z0-9-]{0,62}$"
KEY_SET_RE = re.compile(KEY_SET_PATTERN)
CONSUMER_RE = re.compile(CONSUMER_PATTERN)
MIN_LIFETIME = timedelta(minutes=1)
MAX_OVERLAP_SECONDS = 2_592_000
DEFAULT_OVERLAP_SECONDS = 86_400
MAX_CLAIM_BYTES = 512
HASH_PREFIX = 16  # the audit trail names a hash by its first characters only

router = APIRouter(prefix="/api/v1")

Claim = Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,32}$")]  # visible ASCII, no spaces, 1 to 32 bytes


class KeySetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=KEY_SET_PATTERN)
    kind: str = Field(default=store.KIND_API_KEY, pattern="^(api_key|client_cert)$")
    max_lifetime_days: int = Field(default=366, ge=1, le=1830, strict=True)


class ConsumerCreate(BaseModel):
    """A new consumer: every field but the id has a default."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=CONSUMER_PATTERN)
    tenant: str = Field(default="default", pattern=TENANT_PATTERN)
    description: str | None = Field(default=None, max_length=256, pattern=CLEAN_TEXT_PATTERN)
    scopes: list[Claim] = Field(default_factory=list, max_length=8)
    roles: list[Claim] = Field(default_factory=list, max_length=8)
    disabled: bool = False


class ConsumerReplace(BaseModel):
    """The whole mutable part of a consumer. `PUT` replaces the consumer, so no field has a default: a body
    that leaves one out would otherwise reset it (the tenant to `default`, the scopes and roles to none)."""

    model_config = ConfigDict(extra="forbid")
    tenant: str = Field(pattern=TENANT_PATTERN)
    scopes: list[Claim] = Field(max_length=8)
    roles: list[Claim] = Field(max_length=8)
    description: str | None = Field(max_length=256, pattern=CLEAN_TEXT_PATTERN)
    disabled: bool


class CredentialBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    consumer: str = Field(pattern=CONSUMER_PATTERN)
    description: str | None = Field(default=None, max_length=256, pattern=CLEAN_TEXT_PATTERN)
    expires_at: AwareDatetime


class CertCredentialBody(BaseModel):
    """A certificate match. The value is checked against the node's grammar for its kind after the body parses."""

    model_config = ConfigDict(extra="forbid")
    consumer: str = Field(pattern=CONSUMER_PATTERN)
    match_kind: Literal["san_uri", "san_dns", "spki_sha256"]
    match_value: str = Field(max_length=512)
    description: str | None = Field(default=None, max_length=256, pattern=CLEAN_TEXT_PATTERN)
    expires_at: AwareDatetime


class CertRevocationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["cert_sha256", "spki_sha256"]
    value: str = Field(max_length=64)
    until: AwareDatetime


class RotateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overlap_seconds: int = Field(default=DEFAULT_OVERLAP_SECONDS, ge=0, le=MAX_OVERLAP_SECONDS, strict=True)
    expires_at: AwareDatetime | None = None


def _key_wrap(request: Request) -> FileKeyWrap:
    key_wrap = get_services(request).key_wrap
    if key_wrap is None:
        raise Problem(503, "secrets_not_configured", "The control plane has no secrets section in its configuration.")
    return key_wrap


def _no_key_set() -> Problem:
    return Problem(404, "key_set_not_found", "No such key set.")


def _no_consumer() -> Problem:
    return Problem(404, "consumer_not_found", "No such consumer.")


def _lookup(text: str) -> bytes:
    found = api_keys.lookup_from_text(text) if text.isascii() else None
    if found is None:
        raise Problem(404, "credential_not_found", "No such credential.")
    return found


def _cert_id(text: str) -> bytes:
    found = api_keys.lookup_from_text(text) if text.isascii() else None
    if found is None:
        raise Problem(404, "credential_not_found", "No such certificate credential.")
    return found


def _is_hash(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _is_san_uri(value: str) -> bool:
    """A scheme, a colon and visible ASCII only, at most 512 bytes: the node's grammar for a URI name."""
    scheme, colon, rest = value.partition(":")
    return (
        len(value) <= 512 and colon == ":" and rest != "" and scheme[:1].isascii() and scheme[:1].isalpha()
        and all(c.isascii() and (c.isalnum() or c in "+-.") for c in scheme) and all("!" <= c <= "~" for c in value)
    )


def _is_san_dns(value: str) -> bool:
    """A lower-case DNS name without a wildcard, a trailing dot or an empty label: the node's grammar."""
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789-_")
    return 0 < len(value) <= 253 and all(
        1 <= len(label) <= 63 and set(label) <= allowed and not label.startswith("-") and not label.endswith("-")
        for label in value.split(".")
    )


def _check_match(match_kind: str, match_value: str) -> None:
    ok, rule = {
        "san_uri": (_is_san_uri, "a URI of at most 512 visible ASCII characters with a scheme"),
        "san_dns": (_is_san_dns, "a lower-case DNS name without a wildcard, a trailing dot or an empty label"),
        "spki_sha256": (_is_hash, "64 lower-case hexadecimal characters"),
    }[match_kind]
    if not ok(match_value):
        raise Problem(422, "request_invalid", "The request body is not valid.",
                      errors=[{"code": "match_value_invalid", "pointer": "/match_value", "message": f"{match_kind} must be {rule}"}])


def _check_claims(body: ConsumerCreate | ConsumerReplace) -> None:
    if len({*body.scopes}) != len(body.scopes) or len({*body.roles}) != len(body.roles):
        raise Problem(422, "request_invalid", "The request body is not valid.",
                      errors=[{"code": "duplicate_claim", "pointer": "/scopes", "message": "scopes and roles must not repeat a value"}])
    if sum(len(v) for v in (*body.scopes, *body.roles)) > MAX_CLAIM_BYTES:
        raise Problem(422, "request_invalid", "The request body is not valid.",
                      errors=[{"code": "claims_too_long", "pointer": "/scopes", "message": "scopes and roles hold at most 512 bytes together"}])


def key_set_json(row: store.KeySetRow, consumers: int | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": row.id, "kind": row.kind, "max_lifetime_days": row.max_lifetime_days, "generation": row.generation,
        "created_by": row.created_by, "created_at": utc_iso(row.created_at),
    }
    if consumers is not None:
        body["consumers"] = consumers
    return body


def consumer_json(row: store.ConsumerRow) -> dict[str, Any]:
    return {
        "id": row.id, "tenant": row.tenant, "description": row.description, "scopes": row.scopes, "roles": row.roles,
        "disabled": row.disabled, "version": row.version, "created_by": row.created_by,
        "created_at": utc_iso(row.created_at), "updated_at": utc_iso(row.updated_at),
    }


def credential_state(row: store.CredentialRow, now: datetime) -> str:
    if row.revoked_at is not None:
        return "revoked"
    return "expired" if row.expires_at <= now else "active"


def credential_json(row: store.CredentialRow, now: datetime) -> dict[str, Any]:
    """Metadata only: the lookup id names the credential in consoles, logs and audit; there is no secret and no last-used time."""
    return {
        "id": api_keys.lookup_text(row.lookup_id), "consumer": row.consumer, "state": credential_state(row, now),
        "description": row.description, "created_by": row.created_by, "created_at": utc_iso(row.created_at),
        "expires_at": utc_iso(row.expires_at), "revoked_at": utc_iso(row.revoked_at) if row.revoked_at else None,
        "replaced_by": api_keys.lookup_text(row.replaced_by) if row.replaced_by else None,
    }


def cert_credential_state(row: store.CertCredentialRow, now: datetime) -> str:
    if row.revoked_at is not None:
        return "revoked"
    return "expired" if row.expires_at <= now else "active"


def cert_credential_json(row: store.CertCredentialRow, now: datetime) -> dict[str, Any]:
    """Metadata only: nothing here is secret, but the id (not the value) names the entry in consoles, logs and audit."""
    return {
        "id": api_keys.lookup_text(row.id), "consumer": row.consumer, "match_kind": row.match_kind, "match_value": row.match_value,
        "state": cert_credential_state(row, now), "description": row.description, "created_by": row.created_by,
        "created_at": utc_iso(row.created_at), "expires_at": utc_iso(row.expires_at),
        "revoked_at": utc_iso(row.revoked_at) if row.revoked_at else None,
        "replaced_by": api_keys.lookup_text(row.replaced_by) if row.replaced_by else None,
    }


def cert_revocation_json(row: store.CertRevocationRow) -> dict[str, Any]:
    return {"kind": row.kind, "value": row.value, "until": utc_iso(row.until), "created_by": row.created_by, "created_at": utc_iso(row.created_at)}


def _once(body: dict[str, Any], key: str, *, status_code: int = 201) -> JSONResponse:
    return JSONResponse({**body, "key": key}, status_code=status_code, headers={"Cache-Control": "no-store"})


async def _live(conn: Connection, set_id: UUID, key_set: str, *, lock: bool = False) -> store.KeySetRow:
    if not KEY_SET_RE.fullmatch(key_set):
        raise _no_key_set()
    row = await store.get_key_set(conn, set_id, key_set, lock=lock)
    if row is None:
        raise _no_key_set()
    return row


def _require_kind(row: store.KeySetRow, kind: str) -> store.KeySetRow:
    if row.kind != kind:
        wanted = "a client certificate" if kind == store.KIND_CLIENT_CERT else "an API key"
        raise Problem(409, "key_set_kind_mismatch", f"This endpoint is for {wanted} key set; the key set is of kind {row.kind}.")
    return row


async def _consumer(conn: Connection, set_id: UUID, key_set: str, consumer_id: str, *, lock: bool = False) -> store.ConsumerRow:
    row = await store.get_consumer(conn, set_id, key_set, consumer_id, lock=lock) if CONSUMER_RE.fullmatch(consumer_id) else None
    if row is None:
        raise _no_consumer()
    return row


async def _check_size(conn: Connection, set_id: UUID, key_set: str) -> None:
    if await store.estimated_bytes(conn, set_id, key_set) > store.MAX_SET_BYTES:
        raise Problem(409, "credential_set_full", "The key set would pass the size one message may have.")


async def _lock_set(conn: Connection, set_id: UUID) -> None:
    """The set lock, as publish takes it: READ COMMITTED so a server default of REPEATABLE READ or SERIALIZABLE cannot
    make the reads that follow use a snapshot from before the lock was granted, and a wait past 5 s is `set_busy`."""
    await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    await conn.execute("SET LOCAL lock_timeout = '5s'")
    await conn.execute("SET LOCAL statement_timeout = '10s'")
    try:
        await sets_store.lock(conn, set_id)
    except psycopg.errors.LockNotAvailable:
        raise Problem(503, "set_busy", "Another change holds this deployment set.", headers={"Retry-After": "1"}) from None


def _entry(request: Request, access: SetAccess, action: str, key_set: str) -> Any:
    """The audit entry of an action on a key set. A path segment that is not a key set id (a mistake, or a key
    pasted into the URL) is never written down."""
    entry = access.audit_entry(request, action)
    if KEY_SET_RE.fullmatch(key_set):
        entry.details["key_set"] = key_set
    return entry


def _note_consumer(entry: Any, consumer_id: str) -> None:
    if CONSUMER_RE.fullmatch(consumer_id):
        entry.details["consumer_id"] = consumer_id


# ---- key sets ----------------------------------------------------------------------------------------------------


@router.get("/deployment-sets/{set_id}/key-sets")
async def list_key_sets(request: Request, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    async with get_services(request).db.connection() as conn, conn.transaction():
        rows = await store.list_key_sets(conn, access.deployment_set.id)
    return JSONResponse({"key_sets": [key_set_json(r) for r in rows]})


@router.post("/deployment-sets/{set_id}/key-sets")
async def create_key_set(request: Request, access: SetAccess = Depends(set_access("admin", "key_set.create"))) -> JSONResponse:
    services = get_services(request)
    entry = access.audit_entry(request, "key_set.create")
    async with audited(services.db, entry):
        body = await read_json(request, KeySetBody)
        # A client certificate set holds no secret and no verifier key, so it needs no key-encryption key either.
        key_wrap = _key_wrap(request) if body.kind == store.KIND_API_KEY else None
        entry.details["key_set"] = body.id
        set_id = access.deployment_set.id
        try:
            async with services.db.connection() as conn, conn.transaction():
                # The count and the insert run under the set lock, as a delete does, so two creates cannot both
                # pass the limit. No credential change takes the set lock, so no other order meets this one.
                await _lock_set(conn, set_id)
                if await store.count_key_sets(conn, set_id) >= store.MAX_KEY_SETS_PER_SET:
                    raise Problem(409, "key_set_limit", "The set already holds the most key sets it may.")
                row = await store.create_key_set(conn, set_id, body.id, body.max_lifetime_days, access.caller.subject, body.kind)
                if key_wrap is not None:
                    await store.add_verifier_key(conn, set_id, body.id, 1, key_wrap.seal(api_keys.generate_verifier_key(), aad=api_keys.verifier_key_aad(set_id, body.id, 1)))
                entry.details["credential_generation"] = row.generation  # generation 1 is the set (with its first verifier key, for keys)
                await write(conn, entry, "ok")
        except psycopg.errors.UniqueViolation:
            raise Problem(409, "key_set_exists", "A key set with this id exists, or existed, in the set.") from None
    return JSONResponse(key_set_json(row, 0), status_code=201)


@router.get("/deployment-sets/{set_id}/key-sets/{key_set}")
async def get_key_set(request: Request, key_set: str, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    async with get_services(request).db.connection() as conn, conn.transaction():
        row = await _live(conn, access.deployment_set.id, key_set)
        count = await store.count_consumers(conn, row.set_id, row.id)
    return JSONResponse(key_set_json(row, count))


@router.delete("/deployment-sets/{set_id}/key-sets/{key_set}")
async def delete_key_set(request: Request, key_set: str, access: SetAccess = Depends(set_access("admin", "key_set.delete"))) -> Response:
    services = get_services(request)
    entry = _entry(request, access, "key_set.delete", key_set)
    async with audited(services.db, entry):
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            # A publish holds the set lock while it checks the key sets its document declares: taking it
            # first makes a delete and a publish of a document that declares the key set run one after the
            # other, so one of them sees the other. No credential change takes the set lock, so the order
            # (set, then key set) cannot meet another order.
            await _lock_set(conn, set_id)
            await _live(conn, set_id, key_set, lock=True)
            if await _declared_by_live_revision(conn, set_id, key_set):
                raise Problem(
                    409,
                    "key_set_in_use",
                    "The newest published revision, or the baseline of an open rollout, declares this key set.",
                )
            await store.mark_deleted(conn, set_id, key_set)
            await write(conn, entry, "ok")
    return Response(status_code=204)


async def _declared_by_live_revision(conn: Connection, set_id: UUID, key_set: str) -> bool:
    """Whether a revision that nodes run, or may be sent, declares `key_set`.

    That is the newest published revision and, while its rollout is open (canary, blocked or halted), the
    baseline revision as well: every node outside the cohort still runs the baseline, and a halt puts the cohort
    back on it. Deleting the key set then would stop its beacons and revocations on those nodes, whose routes
    would answer 503 `credentials_stale` once the set ages past `max_stale_seconds`, and a rollback to the
    baseline would be refused. The caller holds the set lock, which publish and rollback take too, so no new
    revision or rollout appears during the check. A promote or halt locks only the rollout row: a promote that
    races the check can only make it refuse a delete that a retry then allows.
    """
    from gateway_control import plan  # noqa: PLC0415
    from gateway_control.credential_refs import declared_key_sets  # noqa: PLC0415 - publish imports this module's store
    from gateway_control.store import revisions as revisions_store  # noqa: PLC0415
    from gateway_control.store import rollouts as rollouts_store  # noqa: PLC0415

    generations: list[int] = []
    newest = await revisions_store.latest(conn, set_id)
    if newest is not None:
        generations.append(newest.generation)
    rollout = await rollouts_store.newest(conn, set_id)
    if rollout is not None and rollout.state in plan.OPEN_STATES and rollout.baseline_generation is not None:
        generations.append(rollout.baseline_generation)
    for generation in generations:
        revision = await revisions_store.get(conn, set_id, generation)
        if revision is not None and revision.document is not None and any(
            declared == key_set for declared, _, _ in declared_key_sets(revision.document)
        ):
            return True
    return False


# ---- consumers ---------------------------------------------------------------------------------------------------


@router.get("/deployment-sets/{set_id}/key-sets/{key_set}/consumers")
async def list_consumers(request: Request, key_set: str, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    async with get_services(request).db.connection() as conn, conn.transaction():
        await _live(conn, access.deployment_set.id, key_set)
        rows = await store.list_consumers(conn, access.deployment_set.id, key_set)
    return JSONResponse({"consumers": [consumer_json(r) for r in rows]})


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/consumers")
async def create_consumer(request: Request, key_set: str, access: SetAccess = Depends(set_access("publisher", "consumer.create"))) -> JSONResponse:
    services = get_services(request)
    entry = _entry(request, access, "consumer.create", key_set)
    async with audited(services.db, entry):
        body = await read_json(request, ConsumerCreate)
        _check_claims(body)
        _note_consumer(entry, body.id)
        set_id = access.deployment_set.id
        try:
            async with services.db.connection() as conn, conn.transaction():
                await _live(conn, set_id, key_set, lock=True)
                if await store.count_consumers(conn, set_id, key_set) >= store.MAX_CONSUMERS:
                    raise Problem(409, "consumer_limit", "The key set already holds the most consumers it may.")
                row = await store.create_consumer(
                    conn, set_id, key_set, body.id, body.tenant, body.description, body.scopes, body.roles, access.caller.subject,
                    disabled=body.disabled,
                )
                await _check_size(conn, set_id, key_set)
                entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("upsert_consumer", body.id)])
                await write(conn, entry, "ok")
        except psycopg.errors.UniqueViolation:
            raise Problem(409, "consumer_exists", "A consumer with this id exists, or existed, in the key set.") from None
    return JSONResponse(consumer_json(row), status_code=201, headers={"ETag": f'"{row.version}"'})


@router.get("/deployment-sets/{set_id}/key-sets/{key_set}/consumers/{consumer_id}")
async def get_consumer(request: Request, key_set: str, consumer_id: str, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    async with get_services(request).db.connection() as conn, conn.transaction():
        await _live(conn, access.deployment_set.id, key_set)
        row = await _consumer(conn, access.deployment_set.id, key_set, consumer_id)
    return JSONResponse(consumer_json(row), headers={"ETag": f'"{row.version}"'})


@router.put("/deployment-sets/{set_id}/key-sets/{key_set}/consumers/{consumer_id}")
async def update_consumer(
    request: Request, key_set: str, consumer_id: str, access: SetAccess = Depends(set_access("publisher", "consumer.update"))
) -> JSONResponse:
    services = get_services(request)
    entry = _entry(request, access, "consumer.update", key_set)
    _note_consumer(entry, consumer_id)
    async with audited(services.db, entry):
        expected = parse_if_match(if_match_of(request))
        body = await read_json(request, ConsumerReplace)
        _check_claims(body)
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            await _live(conn, set_id, key_set, lock=True)
            current = await _consumer(conn, set_id, key_set, consumer_id, lock=True)
            if current.version != expected:
                raise Problem(412, "version_conflict", "The consumer changed.", headers={"ETag": f'"{current.version}"'})
            if body.disabled and not current.disabled:
                entry.action = "consumer.disable"
            row = await store.update_consumer(conn, set_id, key_set, consumer_id, expected, body.tenant, body.description, body.scopes, body.roles, body.disabled)
            assert row is not None
            await _check_size(conn, set_id, key_set)
            entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("upsert_consumer", consumer_id)])
            await write(conn, entry, "ok")
    return JSONResponse(consumer_json(row), headers={"ETag": f'"{row.version}"'})


@router.delete("/deployment-sets/{set_id}/key-sets/{key_set}/consumers/{consumer_id}")
async def delete_consumer(
    request: Request, key_set: str, consumer_id: str, access: SetAccess = Depends(set_access("publisher", "consumer.delete"))
) -> Response:
    services = get_services(request)
    entry = _entry(request, access, "consumer.delete", key_set)
    _note_consumer(entry, consumer_id)
    async with audited(services.db, entry):
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            await _live(conn, set_id, key_set, lock=True)
            await _consumer(conn, set_id, key_set, consumer_id, lock=True)
            if await store.active_count(conn, set_id, key_set, consumer_id) > 0:
                raise Problem(409, "consumer_has_credentials", "Revoke the consumer's credentials first.")
            await store.mark_consumer_deleted(conn, set_id, key_set, consumer_id)
            entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("remove_consumer", consumer_id)])
            await write(conn, entry, "ok")
    return Response(status_code=204)


# ---- credentials -------------------------------------------------------------------------------------------------


@router.get("/deployment-sets/{set_id}/key-sets/{key_set}/credentials")
async def list_credentials(request: Request, key_set: str, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    now = datetime.now(UTC)
    async with get_services(request).db.connection() as conn, conn.transaction():
        _require_kind(await _live(conn, access.deployment_set.id, key_set), store.KIND_API_KEY)
        rows = await store.list_credentials(conn, access.deployment_set.id, key_set)
    return JSONResponse({"credentials": [credential_json(r, now) for r in rows]})


async def _newest_key(conn: Connection, key_wrap: FileKeyWrap, set_id: UUID, key_set: str) -> tuple[int, bytes]:
    """The newest verifier key that is not retired, opened for this one MAC."""
    live = [k for k in await store.verifier_keys(conn, set_id, key_set) if k.retired_at is None]
    if not live:
        raise Problem(409, "no_verifier_key", "The key set has no usable verifier key; rotate it first.")
    newest = live[-1]
    try:
        return newest.vk_version, key_wrap.open(newest.sealed, aad=api_keys.verifier_key_aad(set_id, key_set, newest.vk_version))
    except KeyWrapError:  # the key-encryption key of this verifier key is not configured, or the row does not open
        raise Problem(503, "secrets_unavailable", "The verifier key cannot be opened.") from None


MAX_REVOCATION_DAYS = 1_830  # the longest any key set may have (spec 4.4)


def _until_ok(until: datetime, now: datetime) -> datetime:
    """A revocation of a certificate must not lapse while the certificate is valid, and the certificate's `notAfter` can
    be later than the key set's `max_lifetime_days`: only the absolute maximum bounds it."""
    if until < now + MIN_LIFETIME or until > now + timedelta(days=MAX_REVOCATION_DAYS):
        raise Problem(422, "request_invalid", "The request body is not valid.",
                      errors=[{"code": "until_range", "pointer": "/until",
                               "message": f"until must be between 1 minute and {MAX_REVOCATION_DAYS} days ahead"}])
    return until.astimezone(UTC)


def _lifetime_ok(expires_at: datetime, key_set: store.KeySetRow, now: datetime) -> datetime:
    if expires_at < now + MIN_LIFETIME or expires_at > now + timedelta(days=key_set.max_lifetime_days):
        raise Problem(422, "request_invalid", "The request body is not valid.",
                      errors=[{"code": "expires_at_range", "pointer": "/expires_at",
                               "message": f"expires_at must be between 1 minute and {key_set.max_lifetime_days} days ahead"}])
    return expires_at.astimezone(UTC)


async def _issue(
    conn: Connection, key_wrap: FileKeyWrap, key_set: store.KeySetRow, consumer: str, description: str | None, expires_at: datetime, actor: str
) -> tuple[store.CredentialRow, str]:
    """A new credential: returns its row and the key text, which exists only here and in the response."""
    version, verifier_key = await _newest_key(conn, key_wrap, key_set.set_id, key_set.id)
    new = api_keys.generate()
    try:
        row = await store.insert_credential(
            conn, key_set.set_id, key_set.id, new.lookup_id, consumer, version, api_keys.mac(verifier_key, new.lookup_id, new.secret),
            description, actor, expires_at,
        )
    except psycopg.errors.CheckViolation as error:
        if "credential_set_full" in str(error):
            raise Problem(409, "credential_set_full", "The key set already holds the most credentials it may.") from None
        raise
    return row, new.text


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/credentials")
async def create_credential(request: Request, key_set: str, access: SetAccess = Depends(set_access("publisher", "credential.create"))) -> JSONResponse:
    services = get_services(request)
    entry = _entry(request, access, "credential.create", key_set)
    async with audited(services.db, entry):
        body = await read_json(request, CredentialBody)
        entry.details["consumer_id"] = body.consumer
        set_id = access.deployment_set.id
        now = datetime.now(UTC)
        async with services.db.connection() as conn, conn.transaction():
            row_set = _require_kind(await _live(conn, set_id, key_set, lock=True), store.KIND_API_KEY)
            key_wrap = _key_wrap(request)  # after the kind: a certificate set is a 409 whatever the secrets
            expires_at = _lifetime_ok(body.expires_at, row_set, now)
            consumer = await _consumer(conn, set_id, key_set, body.consumer, lock=True)
            if await store.active_count(conn, set_id, key_set, consumer.id) >= store.MAX_ACTIVE_PER_CONSUMER:
                raise Problem(409, "credential_limit", "The consumer already holds the most active credentials it may.")
            row, text = await _issue(conn, key_wrap, row_set, consumer.id, body.description, expires_at, access.caller.subject)
            await _check_size(conn, set_id, key_set)
            entry.details.update(credential_id=api_keys.lookup_text(row.lookup_id), expires_at=utc_iso(expires_at))
            entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("upsert_credential", entry.details["credential_id"])])
            await write(conn, entry, "ok")
    return _once(credential_json(row, now), text)


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/credentials/{credential_id}/rotate")
async def rotate_credential(
    request: Request, key_set: str, credential_id: str, access: SetAccess = Depends(set_access("publisher", "credential.rotate"))
) -> JSONResponse:
    services = get_services(request)
    entry = _entry(request, access, "credential.rotate", key_set)
    async with audited(services.db, entry):
        body = await read_json(request, RotateBody)
        old_id = _lookup(credential_id)
        entry.details.update(credential_id=credential_id, overlap_seconds=body.overlap_seconds)
        set_id = access.deployment_set.id
        now = datetime.now(UTC)
        async with services.db.connection() as conn, conn.transaction():
            row_set = _require_kind(await _live(conn, set_id, key_set, lock=True), store.KIND_API_KEY)
            key_wrap = _key_wrap(request)
            old = await store.get_credential(conn, set_id, key_set, old_id)
            if old is None:
                raise Problem(404, "credential_not_found", "No such credential.")
            if old.revoked_at is not None or old.expires_at <= now:
                raise Problem(409, "credential_not_active", "Only an active credential can be rotated.")
            await _consumer(conn, set_id, key_set, old.consumer, lock=True)
            expires_at = _lifetime_ok(body.expires_at, row_set, now) if body.expires_at else old.expires_at
            if await store.active_count(conn, set_id, key_set, old.consumer) >= store.MAX_ACTIVE_PER_CONSUMER:
                raise Problem(409, "credential_limit", "The consumer already holds the most active credentials it may.")
            new_row, text = await _issue(conn, key_wrap, row_set, old.consumer, old.description, expires_at, access.caller.subject)
            await store.shorten_expiry(conn, set_id, key_set, old_id, min(old.expires_at, now + timedelta(seconds=body.overlap_seconds)), new_row.lookup_id)
            await _check_size(conn, set_id, key_set)
            new_id = api_keys.lookup_text(new_row.lookup_id)
            entry.details.update(expires_at=utc_iso(expires_at))
            entry.details["credential_generation"] = await store.commit_change(
                conn, set_id, key_set, [("upsert_credential", new_id), ("upsert_credential", credential_id)]
            )
            await write(conn, entry, "ok")
    return _once(credential_json(new_row, now), text)


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/credentials/{credential_id}/revoke")
async def revoke_credential(
    request: Request, key_set: str, credential_id: str, access: SetAccess = Depends(set_access("publisher", "credential.revoke"))
) -> JSONResponse:
    services = get_services(request)
    entry = _entry(request, access, "credential.revoke", key_set)
    async with audited(services.db, entry):
        lookup_id = _lookup(credential_id)
        entry.details["credential_id"] = credential_id
        set_id = access.deployment_set.id
        now = datetime.now(UTC)
        async with services.db.connection() as conn, conn.transaction():
            _require_kind(await _live(conn, set_id, key_set, lock=True), store.KIND_API_KEY)
            row = await store.get_credential(conn, set_id, key_set, lookup_id)
            if row is None:
                raise Problem(404, "credential_not_found", "No such credential.")
            if row.revoked_at is None:  # idempotent: a second revoke changes nothing and takes no generation
                await store.revoke_credential(conn, set_id, key_set, lookup_id, access.caller.subject)
                entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("revoke", credential_id)])
                row = await store.get_credential(conn, set_id, key_set, lookup_id)
                assert row is not None
            await write(conn, entry, "ok")
    return JSONResponse(credential_json(row, now))


# ---- certificate matches and revocations -----------------------------------------------------------------------


def _note_hash(entry: Any, value: str) -> None:
    """A hash is named in the audit trail by its first characters only; a URI or DNS name is not written there at all."""
    entry.details["hash_prefix"] = value[:HASH_PREFIX]


@router.get("/deployment-sets/{set_id}/key-sets/{key_set}/cert-credentials")
async def list_cert_credentials(request: Request, key_set: str, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    now = datetime.now(UTC)
    async with get_services(request).db.connection() as conn, conn.transaction():
        _require_kind(await _live(conn, access.deployment_set.id, key_set), store.KIND_CLIENT_CERT)
        rows = await store.list_cert_credentials(conn, access.deployment_set.id, key_set)
    return JSONResponse({"cert_credentials": [cert_credential_json(r, now) for r in rows]}, headers={"Cache-Control": "no-store"})


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/cert-credentials")
async def create_cert_credential(
    request: Request, key_set: str, access: SetAccess = Depends(set_access("publisher", "cert_credential.create"))
) -> JSONResponse:
    services = get_services(request)
    entry = _entry(request, access, "cert_credential.create", key_set)
    async with audited(services.db, entry):
        body = await read_json(request, CertCredentialBody)
        entry.details["match_kind"] = body.match_kind
        _note_consumer(entry, body.consumer)
        _check_match(body.match_kind, body.match_value)
        if body.match_kind == "spki_sha256":
            _note_hash(entry, body.match_value)  # only a value that is a hash: a refused one is never written down
        set_id = access.deployment_set.id
        now = datetime.now(UTC)
        async with services.db.connection() as conn, conn.transaction():
            row_set = _require_kind(await _live(conn, set_id, key_set, lock=True), store.KIND_CLIENT_CERT)
            expires_at = _lifetime_ok(body.expires_at, row_set, now)
            consumer = await _consumer(conn, set_id, key_set, body.consumer, lock=True)
            if await store.active_count(conn, set_id, key_set, consumer.id) >= store.MAX_ACTIVE_PER_CONSUMER:
                raise Problem(409, "credential_limit", "The consumer already holds the most active credentials it may.")
            cert_id = secrets.token_bytes(10)
            try:
                row = await store.insert_cert_credential(
                    conn, set_id, key_set, cert_id, consumer.id, body.match_kind, body.match_value, body.description, access.caller.subject, expires_at
                )
            except psycopg.errors.CheckViolation as error:
                raise _cap_problem(error) from None
            await _check_size(conn, set_id, key_set)
            text = api_keys.lookup_text(cert_id)
            entry.details.update(credential_id=text, expires_at=utc_iso(expires_at))
            entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("upsert_cert_credential", text)])
            await write(conn, entry, "ok")
    return JSONResponse(cert_credential_json(row, now), status_code=201, headers={"Cache-Control": "no-store"})


def _cap_problem(error: psycopg.errors.CheckViolation) -> Exception:
    """The cap triggers of the certificate tables raise `credential_set_full` and `credential_limit`; anything else is a bug."""
    if "credential_set_full" in str(error):
        return Problem(409, "credential_set_full", "The key set already holds the most credentials and revocations it may.")
    if "credential_limit" in str(error):
        return Problem(409, "credential_limit", "The consumer already holds the most active credentials it may.")
    return error


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/cert-credentials/{credential_id}/revoke")
async def revoke_cert_credential(
    request: Request, key_set: str, credential_id: str, access: SetAccess = Depends(set_access("publisher", "cert_credential.revoke"))
) -> JSONResponse:
    services = get_services(request)
    entry = _entry(request, access, "cert_credential.revoke", key_set)
    async with audited(services.db, entry):
        cert_id = _cert_id(credential_id)
        entry.details["credential_id"] = credential_id
        set_id = access.deployment_set.id
        now = datetime.now(UTC)
        async with services.db.connection() as conn, conn.transaction():
            _require_kind(await _live(conn, set_id, key_set, lock=True), store.KIND_CLIENT_CERT)
            row = await store.get_cert_credential(conn, set_id, key_set, cert_id)
            if row is None:
                raise Problem(404, "credential_not_found", "No such certificate credential.")
            entry.details["match_kind"] = row.match_kind
            _note_consumer(entry, row.consumer)
            if row.match_kind == "spki_sha256":
                _note_hash(entry, row.match_value)
            if row.revoked_at is None:  # idempotent: a second revoke changes nothing and takes no generation
                await store.revoke_cert_credential(conn, set_id, key_set, cert_id, access.caller.subject)
                entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("cert_revoke", credential_id)])
                row = await store.get_cert_credential(conn, set_id, key_set, cert_id)
                assert row is not None
            await write(conn, entry, "ok")
    return JSONResponse(cert_credential_json(row, now), headers={"Cache-Control": "no-store"})


@router.get("/deployment-sets/{set_id}/key-sets/{key_set}/cert-revocations")
async def list_cert_revocations(request: Request, key_set: str, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    async with get_services(request).db.connection() as conn, conn.transaction():
        _require_kind(await _live(conn, access.deployment_set.id, key_set), store.KIND_CLIENT_CERT)
        rows = await store.list_cert_revocations(conn, access.deployment_set.id, key_set)
    return JSONResponse({"cert_revocations": [cert_revocation_json(r) for r in rows]}, headers={"Cache-Control": "no-store"})


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/cert-revocations")
async def create_cert_revocation(
    request: Request, key_set: str, access: SetAccess = Depends(set_access("publisher", "cert_revocation.create"))
) -> JSONResponse:
    """Revokes a certificate or a key by its hash, registered or not: what to do when a leaf leaks. `until` is when the
    revocation stops mattering: the certificate's `notAfter` (or later) for `cert_sha256`; for `spki_sha256` the time
    after which no certificate of that key can still be accepted, which the operator chooses. It is bound as an entry's
    expiry is (at least a minute ahead), at most 1,830 days ahead, whatever the key set's `max_lifetime_days`. Revoking again is idempotent and can only make
    the revocation last longer."""
    services = get_services(request)
    entry = _entry(request, access, "cert_revocation.create", key_set)
    async with audited(services.db, entry):
        body = await read_json(request, CertRevocationBody)
        entry.details["revocation_kind"] = body.kind
        if _is_hash(body.value):
            _note_hash(entry, body.value)
        else:
            raise Problem(422, "request_invalid", "The request body is not valid.",
                          errors=[{"code": "value_invalid", "pointer": "/value", "message": "value must be 64 lower-case hexadecimal characters"}])
        set_id = access.deployment_set.id
        now = datetime.now(UTC)
        async with services.db.connection() as conn, conn.transaction():
            _require_kind(await _live(conn, set_id, key_set, lock=True), store.KIND_CLIENT_CERT)
            until = _until_ok(body.until, now)
            existing = await store.get_cert_revocation(conn, set_id, key_set, body.kind, body.value)
            created = existing is None
            if existing is None:
                try:
                    row = await store.insert_cert_revocation(conn, set_id, key_set, body.kind, body.value, until, access.caller.subject)
                except psycopg.errors.CheckViolation as error:
                    raise _cap_problem(error) from None
                changed = True
            elif until > existing.until:
                try:
                    row = await store.extend_cert_revocation(conn, set_id, key_set, body.kind, body.value, until)
                except psycopg.errors.CheckViolation as error:  # a lapsed revocation brought back into a full set
                    raise _cap_problem(error) from None
                changed = True
            else:
                row, changed = existing, False  # idempotent: nothing changes and no generation is taken
            if changed:
                await _check_size(conn, set_id, key_set)
                prefix = "cert" if body.kind == "cert_sha256" else "spki"
                entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("cert_revoke", f"{prefix}:{body.value}")])
            entry.details["expires_at"] = utc_iso(row.until)
            await write(conn, entry, "ok")
    return JSONResponse(cert_revocation_json(row), status_code=201 if created else 200, headers={"Cache-Control": "no-store"})


# ---- verifier keys -----------------------------------------------------------------------------------------------


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/verifier-keys/rotate")
async def rotate_verifier_key(
    request: Request, key_set: str, access: SetAccess = Depends(set_access("admin", "verifier_key.rotate"))
) -> JSONResponse:
    services = get_services(request)
    entry = _entry(request, access, "verifier_key.rotate", key_set)
    async with audited(services.db, entry):
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            _require_kind(await _live(conn, set_id, key_set, lock=True), store.KIND_API_KEY)
            key_wrap = _key_wrap(request)
            keys = await store.verifier_keys(conn, set_id, key_set)
            if sum(1 for k in keys if k.retired_at is None) >= store.MAX_KEY_VERSIONS:
                raise Problem(409, "verifier_key_limit", "The key set already holds the most verifier key versions it may.")
            version = (keys[-1].vk_version if keys else 0) + 1
            await store.add_verifier_key(conn, set_id, key_set, version, key_wrap.seal(api_keys.generate_verifier_key(), aad=api_keys.verifier_key_aad(set_id, key_set, version)))
            entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, [("vk_add", str(version))])
            await write(conn, entry, "ok")
    return JSONResponse({"vk_version": version}, status_code=201)


@router.post("/deployment-sets/{set_id}/key-sets/{key_set}/verifier-keys/{vk_version}/retire")
async def retire_verifier_key(
    request: Request, key_set: str, vk_version: str, force: bool = False,
    access: SetAccess = Depends(set_access("admin", "verifier_key.rotate")),
) -> JSONResponse:
    """`force=true` is for a verifier key that leaked: the credentials that still verify under it are revoked and the key
    is retired in one change, so a node never holds one without the other. Without it a version in use is not retired."""
    services = get_services(request)
    entry = _entry(request, access, "verifier_key.rotate", key_set)
    async with audited(services.db, entry):
        if not (vk_version.isascii() and vk_version.isdigit() and vk_version[0] != "0" and len(vk_version) <= 9):
            raise Problem(404, "verifier_key_not_found", "No such verifier key.")
        number = int(vk_version)
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            _require_kind(await _live(conn, set_id, key_set, lock=True), store.KIND_API_KEY)
            keys = await store.verifier_keys(conn, set_id, key_set)
            target = next((k for k in keys if k.vk_version == number), None)
            if target is None:
                raise Problem(404, "verifier_key_not_found", "No such verifier key.")
            if target.retired_at is None:
                if all(k.retired_at is not None or k.vk_version == number for k in keys):
                    raise Problem(409, "verifier_key_last", "The key set must keep one verifier key; rotate first.")
                revoked: list[bytes] = []
                if await store.key_in_use(conn, set_id, key_set, number):
                    if not force:
                        raise Problem(
                            409, "verifier_key_in_use",
                            "An unexpired credential still verifies under this version; revoke them, or retire with force=true if the key leaked.",
                        )
                    revoked = await store.revoke_dependants(conn, set_id, key_set, number, access.caller.subject)
                await store.retire_verifier_key(conn, set_id, key_set, number)
                operations = [("revoke", api_keys.lookup_text(lookup_id)) for lookup_id in revoked] + [("vk_retire", str(number))]
                entry.details["credential_generation"] = await store.commit_change(conn, set_id, key_set, operations)
                entry.details["revoked_credentials"] = len(revoked)
            await write(conn, entry, "ok")
    return JSONResponse({"vk_version": number, "retired": True})


# ---- what each node holds ----------------------------------------------------------------------------------------


@router.get("/deployment-sets/{set_id}/credential-status")
async def credential_status(request: Request, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    now = datetime.now(UTC)
    async with get_services(request).db.connection() as conn, conn.transaction():
        sets = await store.list_key_sets(conn, access.deployment_set.id)
        statuses = await store.node_statuses(conn, access.deployment_set.id)
    out = []
    for row in sets:
        nodes = [s for s in statuses if s.key_set == row.id]
        out.append({
            "key_set": row.id, "generation": row.generation,
            "nodes": [
                {"node_id": s.node_id, "epoch": s.epoch, "generation": s.generation, "lag": max(0, row.generation - s.generation),
                 "result": s.result, "error_code": s.error_code, "age_seconds": max(0, int((now - s.updated_at).total_seconds()))}
                for s in nodes
            ],
        })
    return JSONResponse({"key_sets": out})
