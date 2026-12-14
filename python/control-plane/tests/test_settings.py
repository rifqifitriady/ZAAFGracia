from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gateway_control.settings import ConfigError, load_settings, parse_settings


@pytest.fixture
def files(tmp_path: Path) -> dict[str, Path]:
    dsn = tmp_path / "dsn"
    dsn.write_text("host=/tmp port=5432 dbname=gc user=gc password=s3cret-dsn\n")
    dsn.chmod(0o600)
    binary = tmp_path / "gatewayd"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    cert, key = tmp_path / "tls.crt", tmp_path / "tls.key"
    cert.write_text("cert")
    key.write_text("key")
    return {"dsn": dsn, "binary": binary, "cert": cert, "key": key}


def config(files: dict[str, Path], **overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "database": {"dsn_file": str(files["dsn"])},
        "gatewayd": {"binary": str(files["binary"])},
        "oidc": {"issuer": "https://idp.example/realms/zaaf", "audience": "gateway-control", "role_claim": ["realm_access", "roles"]},
        "role_mapping": {"global": {"gc-admins": "admin"}, "sets": {"payments": {"pay-editors": "editor"}}},
    }
    document.update(overrides)
    return document


def test_minimal_config_gets_the_defaults(files: dict[str, Path]) -> None:
    settings = parse_settings(config(files))
    assert (settings.host, settings.port) == ("127.0.0.1", 8470)
    assert settings.tls_cert_file is None and settings.tls_key_file is None
    assert settings.dsn == "host=/tmp port=5432 dbname=gc user=gc password=s3cret-dsn"
    assert settings.oidc.discovery_url == "https://idp.example/realms/zaaf/.well-known/openid-configuration"
    assert settings.oidc.algorithms == ("RS256", "ES256")
    assert settings.oidc.role_claim == ("realm_access", "roles")
    assert settings.global_roles == {"gc-admins": "admin"}
    assert settings.set_roles == {"payments": {"pay-editors": "editor"}}


def test_the_dsn_never_appears_in_repr(files: dict[str, Path]) -> None:
    assert "s3cret-dsn" not in repr(parse_settings(config(files)))


def test_load_settings_reads_the_file(files: dict[str, Path], tmp_path: Path) -> None:
    path = tmp_path / "control-plane.json"
    path.write_text(json.dumps(config(files)))
    assert load_settings(path).oidc.audience == "gateway-control"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"extra": 1}, "unknown key 'extra'"),
        ({"oidc": {"issuer": "http://idp.example", "audience": "a", "role_claim": ["groups"]}}, "oidc.issuer"),
        ({"oidc": {"issuer": "https://idp.example", "audience": "a", "role_claim": []}}, "oidc.role_claim"),
        ({"oidc": {"issuer": "https://idp.example", "audience": "a", "role_claim": ["g"], "algorithms": ["HS256"]}}, "oidc.algorithms"),
        ({"oidc": {"issuer": "https://idp.example", "audience": "a", "role_claim": ["g"], "algorithms": []}}, "oidc.algorithms"),
        ({"oidc": {"issuer": "https://idp.example", "audience": "a", "role_claim": ["g"], "jwks_url": "x"}}, "unknown key 'jwks_url'"),
        ({"role_mapping": {"global": {"g": "owner"}}}, "role_mapping.global"),
        ({"role_mapping": {"sets": {"Bad Name": {"g": "viewer"}}}}, "role_mapping.sets"),
        ({"listen": {"address": "127.0.0.1"}}, "listen.address"),
        ({"listen": {"address": "127.0.0.1:0"}}, "listen.address"),
        ({"gatewayd": {"binary": "gatewayd"}}, "gatewayd.binary: must be an absolute path"),
    ],
)
def test_invalid_configs_are_refused(files: dict[str, Path], change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_settings(config(files, **change))


@pytest.mark.parametrize("address", ["0.0.0.0:8470", "192.0.2.10:8470", "[::]:8470", "control.example:8470"])
def test_a_non_loopback_bind_without_tls_is_refused(files: dict[str, Path], address: str) -> None:
    with pytest.raises(ConfigError, match="non-loopback address needs listen.tls_cert_file"):
        parse_settings(config(files, listen={"address": address}))


def test_a_non_loopback_bind_with_tls_is_accepted(files: dict[str, Path]) -> None:
    listen = {"address": "0.0.0.0:8443", "tls_cert_file": str(files["cert"]), "tls_key_file": str(files["key"])}
    settings = parse_settings(config(files, listen=listen))
    assert (settings.host, settings.port, settings.tls_cert_file) == ("0.0.0.0", 8443, files["cert"])


@pytest.mark.parametrize("address", ["localhost:9000", "[::1]:9000", "127.0.0.2:9000"])
def test_loopback_binds_need_no_tls(files: dict[str, Path], address: str) -> None:
    assert parse_settings(config(files, listen={"address": address})).port == 9000


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o700])
def test_the_dsn_file_must_be_private(files: dict[str, Path], mode: int) -> None:
    files["dsn"].chmod(mode)
    with pytest.raises(ConfigError, match="database.dsn_file: mode must be 0600 or 0400") as error:
        parse_settings(config(files))
    assert "s3cret" not in str(error.value)


def test_a_read_only_dsn_file_is_accepted(files: dict[str, Path]) -> None:
    files["dsn"].chmod(0o400)
    assert parse_settings(config(files)).dsn.startswith("host=")


def test_gatewayd_must_be_executable(files: dict[str, Path]) -> None:
    files["binary"].chmod(0o644)
    with pytest.raises(ConfigError, match="gatewayd.binary: must be an executable regular file"):
        parse_settings(config(files))


BAD_HTTPS_URLS = [
    "https://[::1",
    "https://idp.example:99999/x",
    "https://idp.example:0/x",
    "https://idp.example:http/x",
    "https://éxample..com/",
    "https://a..b/x",
    "https:///x",
    "https://",
    "https://a b/x",
    "https://idp.example/\n",
    "http://idp.example/x",
]


@pytest.mark.parametrize("url", BAD_HTTPS_URLS)
@pytest.mark.parametrize("key", ["issuer", "discovery_url"])
def test_bad_oidc_urls_are_refused_at_load(files: dict[str, Path], key: str, url: str) -> None:
    oidc = {"issuer": "https://idp.example", "audience": "a", "role_claim": ["g"], key: url}
    with pytest.raises(ConfigError, match=f"oidc.{key}: must be an https:// URL") as error:
        parse_settings(config(files, oidc=oidc))
    assert url == "https://" or url not in str(error.value)  # the value is never echoed


@pytest.mark.parametrize("url", ["https://idp.example/x", "https://idp.example:8443/x", "https://[::1]:8443/x", "https://127.0.0.1/x", "https://idp.example./x"])
def test_good_oidc_urls_are_accepted(files: dict[str, Path], url: str) -> None:
    oidc = {"issuer": "https://idp.example", "audience": "a", "role_claim": ["g"], "discovery_url": url}
    assert parse_settings(config(files, oidc=oidc)).oidc.discovery_url == url
