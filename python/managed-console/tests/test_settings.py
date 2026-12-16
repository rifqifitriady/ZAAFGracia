from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from zaaf_console_managed.settings import ConfigError, FileUnusable, load_settings, parse_settings


def document(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "public_origin": "https://console.example.com",
        "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": "https://idp.example.com/realms/zaaf", "client_id": "zaaf-console"},
    }
    base.update(overrides)
    return base


def test_defaults() -> None:
    settings = parse_settings(document())
    assert (settings.host, settings.port) == ("127.0.0.1", 8480)
    assert settings.public_origin == "https://console.example.com"
    assert settings.control_plane_url == "https://control.internal:8470"
    assert settings.secure is True
    assert settings.public_host == "console.example.com"
    assert settings.redirect_uri == "https://console.example.com/auth/callback"
    assert settings.oidc.scopes == ("openid",)
    assert settings.oidc.algorithms == ("RS256", "ES256")
    assert (settings.session.absolute_seconds, settings.session.idle_seconds, settings.session.max_sessions) == (28800, 1800, 1000)


def test_origins_are_normalised() -> None:
    settings = parse_settings(document(public_origin="HTTPS://Console.Example.com:8443/"))
    assert settings.public_origin == "https://console.example.com:8443"


def test_loopback_http_origin_is_allowed_and_not_secure() -> None:
    settings = parse_settings(document(public_origin="http://127.0.0.1:8480", control_plane={"url": "http://localhost:8470"}))
    assert settings.secure is False
    assert settings.public_host == "127.0.0.1:8480"


@pytest.mark.parametrize(
    "bad",
    [
        {"public_origin": "http://console.example.com"},
        {"public_origin": "https://console.example.com/app"},
        {"public_origin": "https://console.example.com?x=1"},
        {"public_origin": "https://user:pw@console.example.com"},
        {"public_origin": "ftp://console.example.com"},
        {"public_origin": "https://console.example.com:0"},
        {"public_origin": "console.example.com"},
        {"control_plane": {"url": "http://control.internal:8470"}},
        {"control_plane": {"url": "https://control.internal/api"}},
        {"control_plane": {"url": "https://control.internal", "extra": 1}},
        {"unknown_key": 1},
        {"listen": {"address": "0.0.0.0:8480"}},
        {"listen": {"address": "127.0.0.1:99999"}},
        {"listen": {"address": "127.0.0.1:8480", "tls_cert_file": "/x"}},
        {"session": {"idle_seconds": 90000}},
        {"session": {"absolute_seconds": 100, "idle_seconds": 200}},
        {"session": {"max_sessions": 0}},
        {"session": {"max_sessions": True}},
    ],
)
def test_bad_values_are_exit_2(bad: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        parse_settings(document(**bad))


@pytest.mark.parametrize(
    "oidc",
    [
        {"issuer": "http://idp.example.com", "client_id": "c"},
        {"issuer": "https://idp.example.com/?x=1", "client_id": "c"},
        {"issuer": "https://idp.example.com", "client_id": ""},
        {"issuer": "https://idp.example.com", "client_id": "c", "scopes": ["profile"]},
        {"issuer": "https://idp.example.com", "client_id": "c", "scopes": ["openid", "openid"]},
        {"issuer": "https://idp.example.com", "client_id": "c", "algorithms": ["HS256"]},
        {"issuer": "https://idp.example.com", "client_id": "c", "algorithms": []},
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"state": "x"}},
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"audience": 1}},
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"audience": "a\nb"}},
        {"issuer": "https://idp.example.com", "client_id": "c", "surprise": True},
        {"issuer": "https://idp.example.com"},
    ],
)
def test_bad_oidc_is_exit_2(oidc: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        parse_settings(document(oidc=oidc))


def test_oidc_extras_are_kept() -> None:
    settings = parse_settings(
        document(oidc={"issuer": "https://idp.example.com", "client_id": "c", "scopes": ["openid", "offline_access"],
                       "extra_authorize_params": {"audience": "gateway-control"}, "algorithms": ["ES256"]})
    )
    assert settings.oidc.scopes == ("openid", "offline_access")
    assert settings.oidc.extra_authorize_params == {"audience": "gateway-control"}
    assert settings.oidc.algorithms == ("ES256",)


def test_non_dict_config_and_wrong_types_are_exit_2() -> None:
    for bad in ([], "x", None, {"public_origin": 5, "control_plane": {"url": "x"}, "oidc": {}}):
        with pytest.raises(ConfigError):
            parse_settings(bad)


def write_config(tmp_path: Path, static: bool = True, **overrides: Any) -> Path:
    static_dir = tmp_path / "dist"
    static_dir.mkdir(exist_ok=True)
    if static:
        (static_dir / "index.html").write_text("<!doctype html>")
    path = tmp_path / "console.json"
    path.write_text(json.dumps(document(static_dir=str(static_dir), **overrides)))
    return path


def test_load_settings_ok(tmp_path: Path) -> None:
    settings = load_settings(write_config(tmp_path))
    assert settings.static_dir == tmp_path / "dist"


def test_unreadable_or_invalid_config_is_exit_2(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "missing.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{nope")
    with pytest.raises(ConfigError):
        load_settings(broken)


def test_missing_static_index_is_exit_3(tmp_path: Path) -> None:
    with pytest.raises(FileUnusable, match="static_dir"):
        load_settings(write_config(tmp_path, static=False))


def test_client_secret_file_rules(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("s3cret\n")
    oidc = {"issuer": "https://idp.example.com", "client_id": "c", "client_secret_file": str(secret)}
    secret.chmod(0o644)
    with pytest.raises(FileUnusable, match="mode must be 0600 or 0400"):
        load_settings(write_config(tmp_path, oidc=oidc))
    secret.chmod(0o600)
    settings = load_settings(write_config(tmp_path, oidc=oidc))
    assert settings.read_client_secret() == "s3cret"
    assert "s3cret" not in repr(settings)
    secret.write_text("   \n")
    with pytest.raises(FileUnusable, match="is empty"):
        load_settings(write_config(tmp_path, oidc=oidc))
    oidc["client_secret_file"] = str(tmp_path / "nope")
    with pytest.raises(FileUnusable, match="cannot be read"):
        load_settings(write_config(tmp_path, oidc=oidc))


def test_bad_ca_and_tls_files_are_exit_3(tmp_path: Path) -> None:
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate")
    with pytest.raises(FileUnusable, match="control_plane.ca_file"):
        load_settings(write_config(tmp_path, control_plane={"url": "https://c.internal", "ca_file": str(junk)}))
    with pytest.raises(FileUnusable, match="oidc.ca_file"):
        load_settings(write_config(tmp_path, oidc={"issuer": "https://idp.example.com", "client_id": "c", "ca_file": str(junk)}))
    with pytest.raises(FileUnusable, match="listen.tls_cert_file"):
        load_settings(write_config(tmp_path, listen={"address": "0.0.0.0:8480", "tls_cert_file": str(junk), "tls_key_file": str(junk)}))
    with pytest.raises(FileUnusable, match="control_plane.ca_file"):
        load_settings(write_config(tmp_path, control_plane={"url": "https://c.internal", "ca_file": str(tmp_path / "absent.pem")}))
