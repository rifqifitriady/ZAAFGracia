from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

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


def test_a_default_port_is_dropped_from_the_public_origin() -> None:
    # Browsers omit the default port from Origin and Host, so a configured default port would never match.
    for given, expected in (
        ("https://console.example.com:443", "https://console.example.com"),
        ("HTTPS://Console.Example.COM:443/", "https://console.example.com"),
        ("http://127.0.0.1:80", "http://127.0.0.1"),
        ("http://[::1]:80", "http://[::1]"),
        ("https://console.example.com:8443", "https://console.example.com:8443"),
        ("https://console.example.com:80", "https://console.example.com:80"),  # 80 is not the https default
        ("http://127.0.0.1:443", "http://127.0.0.1:443"),
        ("https://console.example.com.", "https://console.example.com."),  # a trailing dot is a different name
    ):
        settings = parse_settings(document(public_origin=given))
        assert settings.public_origin == expected, given
    plain = parse_settings(document(public_origin="https://console.example.com:443"))
    assert plain.public_host == "console.example.com" and plain.redirect_uri == "https://console.example.com/auth/callback"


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
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"Prompt": "none"}},
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"REQUEST_URI": "https://x"}},
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"request": "eyJ"}},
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
    assert "s3cret" not in repr(settings) and "s3cret" not in repr(settings.oidc)
    assert settings.oidc.client_secret_file == secret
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


def test_duplicate_keys_in_the_config_are_exit_2(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    text = path.read_text()
    path.write_text(text.replace('{"public_origin"', '{"public_origin": "https://other.example.com", "public_origin"', 1))
    with pytest.raises(ConfigError, match="duplicate key"):
        load_settings(path)
    nested = tmp_path / "nested.json"
    nested.write_text('{"public_origin": "https://c.example.com", "control_plane": {"url": "https://c.internal", "url": "https://d.internal"},'
                      ' "oidc": {"issuer": "https://idp.example.com", "client_id": "c"}}')
    with pytest.raises(ConfigError, match="duplicate key"):
        load_settings(nested)


def test_a_nul_byte_in_the_secret_path_is_exit_3_not_a_traceback(tmp_path: Path) -> None:
    oidc = {"issuer": "https://idp.example.com", "client_id": "c", "client_secret_file": str(tmp_path / "s\x00ecret")}
    with pytest.raises(FileUnusable, match="client_secret_file"):
        load_settings(write_config(tmp_path, oidc=oidc))
    with pytest.raises(FileUnusable, match="client_secret_file"):
        parse_settings(document(oidc=oidc)).read_client_secret()


def test_a_0400_secret_file_is_accepted(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("s3cret")
    secret.chmod(0o400)
    oidc = {"issuer": "https://idp.example.com", "client_id": "c", "client_secret_file": str(secret)}
    assert load_settings(write_config(tmp_path, oidc=oidc)).read_client_secret() == "s3cret"


def test_ipv6_loopback_listener_and_origins() -> None:
    settings = parse_settings(document(listen={"address": "[::1]:8480"}, public_origin="http://[::1]:8480",
                                       control_plane={"url": "http://[::1]:8470"}))
    assert (settings.host, settings.port) == ("::1", 8480)
    assert settings.public_origin == "http://[::1]:8480" and settings.public_host == "[::1]:8480"
    assert settings.control_plane_url == "http://[::1]:8470" and settings.secure is False
    with pytest.raises(ConfigError):
        parse_settings(document(listen={"address": "[::]:8480"}))


def make_cert(tmp_path: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "console.example.com")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    cert_file, key_file = tmp_path / "tls.pem", tmp_path / "tls.key"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_file, key_file


def test_a_non_loopback_listener_with_a_valid_certificate_and_key_is_accepted(tmp_path: Path) -> None:
    cert_file, key_file = make_cert(tmp_path)
    listen = {"address": "0.0.0.0:8480", "tls_cert_file": str(cert_file), "tls_key_file": str(key_file)}
    settings = load_settings(write_config(tmp_path, listen=listen, control_plane={"url": "https://c.internal", "ca_file": str(cert_file)}))
    assert (settings.host, settings.port, settings.tls_cert_file, settings.tls_key_file) == ("0.0.0.0", 8480, cert_file, key_file)
    assert settings.control_plane_ca == cert_file
    (tmp_path / "other").mkdir()
    other_key = make_cert(tmp_path / "other")[1]
    with pytest.raises(FileUnusable, match="listen.tls_cert_file"):
        load_settings(write_config(tmp_path, listen={**listen, "tls_key_file": str(other_key)}))


def test_a_certificate_without_a_key_is_exit_2(tmp_path: Path) -> None:
    cert_file, _ = make_cert(tmp_path)
    with pytest.raises(ConfigError):
        parse_settings(document(listen={"address": "127.0.0.1:8480", "tls_cert_file": str(cert_file)}))


def test_step_up_defaults_and_values() -> None:
    settings = parse_settings(document())
    assert (settings.step_up.enabled, settings.step_up.window_seconds) == (True, 600)
    custom = parse_settings(document(step_up={"enabled": False, "window_seconds": 120}))
    assert (custom.step_up.enabled, custom.step_up.window_seconds) == (False, 120)
    partial = parse_settings(document(step_up={"window_seconds": 3600}))
    assert (partial.step_up.enabled, partial.step_up.window_seconds) == (True, 3600)
    lowest = parse_settings(document(step_up={"window_seconds": 60}))
    assert (lowest.step_up.enabled, lowest.step_up.window_seconds) == (True, 60)


@pytest.mark.parametrize("value", [
    {"enabled": "yes"}, {"enabled": 1}, {"enabled": None}, {"window_seconds": 59}, {"window_seconds": 3601},
    {"window_seconds": True}, {"window_seconds": 60.5}, {"window_seconds": "600"}, {"unknown": 1}, "x", [], 7, None,
])
def test_step_up_refuses_a_wrong_section(value: Any) -> None:
    with pytest.raises(ConfigError):
        parse_settings(document(step_up=value))
