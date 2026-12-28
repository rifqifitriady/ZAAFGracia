from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pki import TestCa

from gateway_control.settings import ConfigError, check_distributor_files, load_settings, parse_settings


@pytest.fixture
def files(tmp_path: Path) -> dict[str, Path]:
    dsn = tmp_path / "dsn"
    dsn.write_text("host=/tmp port=5432 dbname=gc user=gc password=s3cret-dsn\n")
    dsn.chmod(0o600)
    binary = tmp_path / "gatewayd"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    pki = tmp_path / "pki"
    pki.mkdir()
    ca = TestCa(pki)
    issued = ca.issue("control-plane", ["127.0.0.1"])
    return {"dsn": dsn, "binary": binary, "cert": issued.cert_file, "key": issued.key_file, "ca": ca.ca_file,
            "other_key": ca.other_key("other")}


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


# --- bad values are ConfigError (exit 2), never a TypeError or ValueError (M1) -------------------

JUNK = [5, 1.5, True, [], [[1]], [["RS256"]], {"a": 1}]
LEAF_KEYS = [
    ("listen", "address"),
    ("listen", "tls_cert_file"),
    ("listen", "tls_key_file"),
    ("database", "dsn_file"),
    ("gatewayd", "binary"),
    ("oidc", "issuer"),
    ("oidc", "audience"),
    ("oidc", "discovery_url"),
    ("oidc", "algorithms"),
    ("oidc", "role_claim"),
    ("oidc", "ca_file"),
]


@pytest.mark.parametrize("junk", JUNK, ids=repr)
@pytest.mark.parametrize(("section", "key"), LEAF_KEYS)
def test_a_value_of_the_wrong_type_is_a_config_error(files: dict[str, Path], section: str, key: str, junk: Any) -> None:
    document = config(files)
    document.setdefault(section, {})[key] = junk
    with pytest.raises(ConfigError):
        parse_settings(document)


@pytest.mark.parametrize("junk", [None, 5, [], ["admin"], {"a": 1}, [[]], "x"])
def test_role_mapping_values_of_the_wrong_type_are_config_errors(files: dict[str, Path], junk: Any) -> None:
    for mapping in ({"global": {"g": junk}}, {"global": junk}, {"sets": {"payments": {"g": junk}}}, {"sets": {"payments": junk}}, {"sets": junk}):
        with pytest.raises(ConfigError):
            parse_settings(config(files, role_mapping=mapping))


@pytest.mark.parametrize("document", [[], "text", 5, None, {"database": []}, {"database": {"dsn_file": 1}}])
def test_a_wrongly_shaped_document_is_a_config_error(document: Any) -> None:
    with pytest.raises(ConfigError):
        parse_settings(document)


@pytest.mark.parametrize("raw", [b"", b"[" * 200_000, b"\xff\xfe", b'{"a": 1e999999}', b'{"a":' + b"9" * 6000 + b"}", b"{} trailing"])
def test_unparseable_files_are_config_errors(tmp_path: Path, raw: bytes) -> None:
    path = tmp_path / "control-plane.json"
    path.write_bytes(raw)
    with pytest.raises(ConfigError):
        load_settings(path)


def test_a_missing_config_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "missing.json")


def test_valid_pem_files_are_accepted(files: dict[str, Path]) -> None:
    listen = {"address": "0.0.0.0:8443", "tls_cert_file": str(files["cert"]), "tls_key_file": str(files["key"])}
    settings = parse_settings(config(files, listen=listen, oidc={**config(files)["oidc"], "ca_file": str(files["ca"])}))
    assert settings.oidc.ca_file == files["ca"] and settings.tls_key_file == files["key"]


@pytest.mark.parametrize("content", [b"", b"not a certificate", b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"])
def test_the_ca_file_must_be_a_pem_bundle(files: dict[str, Path], tmp_path: Path, content: bytes) -> None:
    bad = tmp_path / "bad-ca.pem"
    bad.write_bytes(content)
    with pytest.raises(ConfigError, match="oidc.ca_file: must be a PEM certificate bundle") as error:
        parse_settings(config(files, oidc={**config(files)["oidc"], "ca_file": str(bad)}))
    assert "not a certificate" not in str(error.value)


@pytest.mark.parametrize(
    "case",
    ["garbage-cert", "garbage-key", "empty-cert", "swapped", "mismatched-key"],
)
def test_the_tls_files_must_be_a_matching_pem_pair(files: dict[str, Path], tmp_path: Path, case: str) -> None:
    garbage = tmp_path / "garbage.pem"
    garbage.write_text("not pem")
    empty = tmp_path / "empty.pem"
    empty.write_bytes(b"")
    cert, key = files["cert"], files["key"]
    cert, key = {
        "garbage-cert": (garbage, key),
        "garbage-key": (cert, garbage),
        "empty-cert": (empty, key),
        "swapped": (key, cert),
        "mismatched-key": (cert, files["other_key"]),
    }[case]
    listen = {"address": "0.0.0.0:8443", "tls_cert_file": str(cert), "tls_key_file": str(key)}
    with pytest.raises(ConfigError, match="listen.tls_cert_file and listen.tls_key_file: must be a PEM certificate and its private key") as error:
        parse_settings(config(files, listen=listen))
    assert "not pem" not in str(error.value)


@pytest.mark.parametrize(("section", "key"), [("listen", "tls_cert_file"), ("listen", "tls_key_file"), ("database", "dsn_file"), ("gatewayd", "binary"), ("oidc", "ca_file"), ("oidc", "issuer"), ("oidc", "discovery_url")])
def test_a_path_or_url_with_a_nul_byte_is_a_config_error(files: dict[str, Path], section: str, key: str) -> None:
    document = config(files)
    document.setdefault(section, {})[key] = "/tmp/a\x00b"
    with pytest.raises(ConfigError):
        parse_settings(document)


@pytest.mark.parametrize("dsn", ["s3cret-dsn-garbage", "host=/tmp =x", "postgresql://u:s3cret@[bad/db"])
def test_a_dsn_libpq_cannot_parse_is_a_config_error_that_does_not_echo_it(files: dict[str, Path], dsn: str) -> None:
    files["dsn"].write_text(dsn)
    with pytest.raises(ConfigError, match="database.dsn_file: is not a valid connection string") as error:
        parse_settings(config(files))
    assert "s3cret" not in str(error.value)


# --- C2: the distributor section -----------------------------------------------------------------


def distributor(files: dict[str, Path], **overrides: Any) -> dict[str, Any]:
    files["key"].chmod(0o600)
    section: dict[str, Any] = {"tls_cert_file": str(files["cert"]), "tls_key_file": str(files["key"]), "client_ca_file": str(files["ca"])}
    section.update(overrides)
    return section


def test_the_distributor_section_is_optional_and_gets_its_defaults(files: dict[str, Path]) -> None:
    assert parse_settings(config(files)).distributor is None
    settings = parse_settings(config(files, distributor=distributor(files)))
    assert settings.distributor is not None
    d = settings.distributor
    assert (d.host, d.port, d.health_host, d.health_port) == ("127.0.0.1", 8471, "127.0.0.1", 8472)
    assert (d.tls_cert_file, d.tls_key_file, d.client_ca_file) == (files["cert"], files["key"], files["ca"])
    zero = parse_settings(config(files, distributor=distributor(files, listen={"address": "0.0.0.0:0"}, health_address="[::1]:0"))).distributor
    assert zero is not None and (zero.host, zero.port, zero.health_host, zero.health_port) == ("0.0.0.0", 0, "::1", 0)
    v6 = parse_settings(config(files, distributor=distributor(files, listen={"address": "[::]:8471"}, health_address="[::1]:8472"))).distributor
    assert v6 is not None and (v6.host, v6.port, v6.health_host, v6.health_port) == ("::", 8471, "::1", 8472)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"extra": 1}, "distributor: unknown key 'extra'"),
        ({"listen": {"address": "127.0.0.1"}}, "distributor.listen.address"),
        ({"listen": {"address": "127.0.0.1:70000"}}, "distributor.listen.address"),
        ({"listen": {"address": "127.0.0.1:²"}}, "distributor.listen.address"),
        ({"listen": {"address": "127.0.0.1\n:8471"}}, "distributor.listen.address"),
        ({"listen": {"address": ":8471"}}, "distributor.listen.address"),
        ({"health_address": "nope"}, "distributor.health_address"),
        ({"health_address": "a b:8472"}, "distributor.health_address"),
        # IPv6 hosts are bracketed literals: a bare one is ambiguous and never bound as written.
        ({"listen": {"address": "::1:8471"}}, "distributor.listen.address"),
        ({"listen": {"address": "[localhost]:8471"}}, "distributor.listen.address"),
        ({"listen": {"address": "[127.0.0.1]:8471"}}, "distributor.listen.address"),
        ({"health_address": "::1:8472"}, "distributor.health_address"),
        ({"client_ca_file": ""}, "distributor.client_ca_file"),
        ({"tls_key_file": 5}, "distributor.tls_key_file"),
    ],
)
def test_invalid_distributor_sections_are_refused(files: dict[str, Path], change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_settings(config(files, distributor=distributor(files, **change)))


def test_the_distributor_needs_its_files_and_a_private_key(files: dict[str, Path]) -> None:
    for key in ("tls_cert_file", "tls_key_file", "client_ca_file"):
        section = distributor(files)
        del section[key]
        with pytest.raises(ConfigError, match=f"missing key '{key}'"):
            parse_settings(config(files, distributor=section))
    section = distributor(files)
    files["key"].chmod(0o644)
    with pytest.raises(ConfigError, match="distributor.tls_key_file: mode must be 0600 or 0400"):
        checked(files, section)
    for key in ("tls_cert_file", "tls_key_file", "client_ca_file"):
        with pytest.raises(ConfigError, match=f"distributor.{key}: "):
            checked(files, distributor(files, **{key: "/nonexistent/file.pem"}))


def checked(files: dict[str, Path], section: dict[str, Any]) -> None:
    """What `gateway-control distributor` does before it starts: parse, then check the files."""
    settings = parse_settings(config(files, distributor=section)).distributor
    assert settings is not None
    check_distributor_files(settings)


def test_parsing_leaves_the_distributor_files_to_the_distributor(files: dict[str, Path], tmp_path: Path) -> None:
    """Spec §7.1: `serve` ignores the section, so parsing (every command) never opens its files."""
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate")
    for change in (
        {"tls_key_file": str(files["other_key"])},
        {"client_ca_file": "/nonexistent/ca.pem"},
        {"client_ca_file": str(junk)},
        {"tls_cert_file": "/nonexistent/cert.pem"},
    ):
        section = distributor(files, **change)
        files["key"].chmod(0o644)
        parsed = parse_settings(config(files, distributor=section)).distributor
        assert parsed is not None and parsed.tls_key_file == Path(section["tls_key_file"])
        with pytest.raises(ConfigError):
            check_distributor_files(parsed)
    checked(files, distributor(files))


def test_the_distributor_files_must_be_usable_pem(files: dict[str, Path], tmp_path: Path) -> None:
    """Exit 2 before the distributor starts, not a failed bind later (a mismatched pair, a non-PEM CA bundle)."""
    mismatched = distributor(files, tls_key_file=str(files["other_key"]))
    files["other_key"].chmod(0o600)
    with pytest.raises(ConfigError, match="distributor.tls_cert_file and distributor.tls_key_file: must be a PEM certificate and its private key"):
        checked(files, mismatched)
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate")
    with pytest.raises(ConfigError, match="distributor.client_ca_file: must be a PEM certificate bundle"):
        checked(files, distributor(files, client_ca_file=str(junk)))


# --- E2a: the secrets section --------------------------------------------------------------------


def test_the_secrets_section_is_optional_and_parsing_never_opens_a_key_file(files: dict[str, Path]) -> None:
    assert parse_settings(config(files)).secrets is None
    section = {"keks": {"kek-a": "/nonexistent/kek-a.key", "kek-b": "relative/kek-b.key"}, "active": "kek-b"}
    settings = parse_settings(config(files, secrets=section))  # only `serve` and `distributor` read the files
    assert settings.secrets is not None
    assert settings.secrets.active == "kek-b" and sorted(settings.secrets.keks) == ["kek-a", "kek-b"]


def test_at_most_eight_key_files_are_listed(files: dict[str, Path]) -> None:
    eight = {f"kek-{i}": f"/x/{i}" for i in range(8)}
    assert parse_settings(config(files, secrets={"keks": eight, "active": "kek-0"})).secrets is not None
    with pytest.raises(ConfigError, match="1 to 8"):
        parse_settings(config(files, secrets={"keks": {**eight, "kek-8": "/x/8"}, "active": "kek-0"}))
