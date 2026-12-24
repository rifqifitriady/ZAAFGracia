"""The real stack behind the console server's end-to-end tests: PostgreSQL 17 (a throwaway `initdb`
cluster), the real `gateway_control` application served over HTTP on loopback, a real `gatewayd` for
validation, and the fake IdP. The control plane is the C1/C2 code in `python/control-plane`
(installed into the same environment); nothing in it is faked.

Used by `test_real_control_plane.py` and by the Playwright server script of `apps/web-console`.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import uvicorn
from fake_idp import AUDIENCE, FakeIdp

REPO_ROOT = Path(__file__).resolve().parents[3]
# Appended, not prepended: the control plane tests have a `pki.py` of their own that must not shadow ours.
sys.path.append(str(REPO_ROOT / "python" / "control-plane" / "tests"))
from pgcluster import PgServer, create_database, drop_database, postgres_17  # noqa: E402

from gateway_control.app import create_app  # noqa: E402
from gateway_control.settings import load_settings  # noqa: E402
from gateway_control.store.migrate import load_migrations, migrate  # noqa: E402

EXAMPLE_CONFIG = REPO_ROOT / "examples" / "standalone" / "gateway.json"
SET_NAME = "payments"
# Mutation tests need sets of their own, so the read-only tests above keep seeing `payments` at generation 2.
SCRATCH_SETS = [f"scratch-{n}" for n in range(1, 9)]
_GROUPS = {"pay-viewers": "viewer", "pay-editors": "editor", "pay-publishers": "publisher", "pay-admins": "admin"}
ROLE_MAPPING: dict[str, Any] = {
    "global": {"gc-viewers": "viewer", "gc-editors": "editor", "gc-publishers": "publisher", "gc-admins": "admin"},
    "sets": {SET_NAME: dict(_GROUPS), **{name: dict(_GROUPS) for name in SCRATCH_SETS}},
}
# sub -> groups. `nobody` has no role anywhere.
USERS: dict[str, list[str]] = {
    "root": ["gc-admins"],
    "vera": ["pay-viewers"],
    "ed": ["pay-editors"],
    "pub": ["pay-publishers"],
    "adm": ["pay-admins"],
    "nobody": [],
}


def gatewayd_binary() -> Path:
    path = Path(os.environ.get("ZAAF_GATEWAYD", REPO_ROOT / "target" / "release" / "gatewayd"))
    if not path.is_file():
        raise FileNotFoundError(f"gatewayd not found at {path}; run `cargo build --release --locked -p gatewayd` or set ZAAF_GATEWAYD")
    return path


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class RealStack:
    idp: FakeIdp
    url: str
    dsn: str
    set_id: str
    _used: int = 0

    def headers(self, sub: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.idp.mint_access(sub)}"}

    def call(self, method: str, path: str, sub: str = "root", **kwargs: Any) -> httpx2.Response:
        headers = {**self.headers(sub), **kwargs.pop("headers", {})}
        return httpx2.request(method, self.url + "/api/v1" + path, headers=headers, timeout=30, **kwargs)

    def publish(self, document: dict[str, Any], generation: int, draft_version: int) -> httpx2.Response:
        """PUT the draft, validate it with the real gatewayd, publish it as the next generation."""
        base = f"/deployment-sets/{self.set_id}"
        put = self.call("PUT", base + "/draft", "ed", json={"document": document}, headers={"If-Match": f'"{draft_version}"'})
        assert put.status_code == 200, put.text
        checked = self.call("POST", base + "/draft/validate", "ed")
        assert checked.status_code == 200 and checked.json()["valid"] is True, checked.text
        published = self.call("POST", base + "/publish", "pub", json={"draft_version": put.json()["version"]},
                              headers={"If-Match": f'"{generation}"'})
        assert published.status_code == 201, published.text
        return published

    def fresh_set(self) -> tuple[str, str]:
        """Creates the next scratch set as the global admin: (name, id). Eight are mapped to the four groups."""
        assert self._used < len(SCRATCH_SETS) - 1, "the last scratch set is kept for the set-creation test"
        name = SCRATCH_SETS[self._used]
        self._used += 1
        created = self.call("POST", "/deployment-sets", "root", json={"name": name})
        assert created.status_code == 201, created.text
        return name, created.json()["id"]


def variant(n: int) -> dict[str, Any]:
    document = json.loads(EXAMPLE_CONFIG.read_text())
    document["metadata"]["name"] = f"variant-{n}"
    return document


@contextlib.contextmanager
def real_stack(directory: Path, idp: FakeIdp, *, pg: PgServer | None = None, publishes: int = 2) -> Iterator[RealStack]:
    """Starts the control plane on a free loopback port with `payments` created and `publishes`
    generations published (through the real API, with the real validator)."""
    idp.groups = dict(USERS)
    with contextlib.ExitStack() as cleanup:
        server = pg or cleanup.enter_context(postgres_17())
        name = create_database(server, "template0")
        cleanup.callback(drop_database, server, name)
        dsn = server.dsn(name)
        with psycopg.connect(dsn, autocommit=True) as conn:
            migrate(conn, load_migrations())
        dsn_file = directory / "dsn"
        dsn_file.write_text(dsn)
        dsn_file.chmod(0o600)
        port = free_port()
        config = directory / "control-plane.json"
        config.write_text(json.dumps({
            "listen": {"address": f"127.0.0.1:{port}"},
            "database": {"dsn_file": str(dsn_file)},
            "gatewayd": {"binary": str(gatewayd_binary())},
            "oidc": {"issuer": idp.issuer, "audience": AUDIENCE, "role_claim": ["groups"], "ca_file": str(idp.ca_file)},
            "role_mapping": ROLE_MAPPING,
        }))
        uvicorn_server = uvicorn.Server(uvicorn.Config(
            create_app(load_settings(config)), host="127.0.0.1", port=port, log_config=None, access_log=False,
            lifespan="on", ws="none", http="h11",
        ))
        thread = threading.Thread(target=uvicorn_server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 30
        while not uvicorn_server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the control plane did not start"
            time.sleep(0.05)
        cleanup.callback(thread.join, 30)
        cleanup.callback(setattr, uvicorn_server, "should_exit", True)
        stack = RealStack(idp, f"http://127.0.0.1:{port}", dsn, "")
        created = stack.call("POST", "/deployment-sets", "root", json={"name": SET_NAME})
        assert created.status_code == 201, created.text
        stack.set_id = created.json()["id"]
        draft_version = 0
        for generation in range(publishes):
            stack.publish(variant(generation + 1), generation, draft_version)
            draft_version += 1
        yield stack
