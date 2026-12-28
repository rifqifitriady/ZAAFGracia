"""The core must be installable in a process that has no database and no web framework: importing every
module of it loads none of the host packages (K1 spec §4.3: the controller must not carry `psycopg`,
`fastapi` or `PyJWT`)."""

from __future__ import annotations

import subprocess
import sys

CODE = """
import sys
import gateway_distributor.codes, gateway_distributor.digest, gateway_distributor.errors, gateway_distributor.health
import gateway_distributor.identity, gateway_distributor.interfaces, gateway_distributor.logs
import gateway_distributor.server, gateway_distributor.sessions, gateway_distributor.snapshot
import gateway_distributor.testing
banned = ("gateway_control", "psycopg", "psycopg_pool", "fastapi", "starlette", "pydantic", "jwt", "httpx2")
loaded = sorted(name for name in banned if name in sys.modules)
print(loaded)
sys.exit(1 if loaded else 0)
"""


def test_importing_the_core_loads_no_host_package() -> None:
    result = subprocess.run([sys.executable, "-I", "-c", CODE], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "[]"
