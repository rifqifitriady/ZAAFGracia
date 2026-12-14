from __future__ import annotations

from pathlib import Path

import pytest
from conftest import CSRF


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<!doctype html><title>console</title>")
    (root / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path / "secret.txt").write_text("outside")
    return root


def test_spa_routes_fall_back_to_index_html(make_client, dist: Path) -> None:
    client = make_client(static_dir=dist)
    for path in ("/", "/routes/echo-route/edit", "/explain"):
        response = client.get(path)
        assert response.status_code == 200
        assert "<title>console</title>" in response.text
        assert response.headers["cache-control"] == "no-store"


def test_index_html_requested_directly_is_never_cached(make_client, dist: Path) -> None:
    response = make_client(static_dir=dist).get("/index.html")
    assert response.status_code == 200
    assert "<title>console</title>" in response.text
    assert response.headers["cache-control"] == "no-store"


def test_assets_are_served(make_client, dist: Path) -> None:
    response = make_client(static_dir=dist).get("/assets/app.js")
    assert response.text == "console.log(1)"


def test_paths_outside_dist_are_never_served(make_client, dist: Path) -> None:
    client = make_client(static_dir=dist)
    for path in ("/../secret.txt", "/assets/../../secret.txt", "/%2e%2e/secret.txt"):
        assert "outside" not in client.get(path).text


def test_api_paths_never_fall_back(make_client, dist: Path) -> None:
    response = make_client(static_dir=dist).get("/api/console/nope")
    assert response.status_code in (401, 404)
    assert response.headers["content-type"] == "application/problem+json"


def test_missing_build_is_a_clear_503(make_client, tmp_path: Path) -> None:
    response = make_client(static_dir=tmp_path / "missing").get("/")
    assert response.status_code == 503
    assert response.json()["code"] == "console_not_built"


def test_unknown_api_paths_are_problems(make_client, dist: Path) -> None:
    client = make_client(static_dir=dist)
    get = client.get("/api/nope")
    post = client.post("/api/nope", headers=CSRF)  # the SPA route only answers GET, so this is 405
    assert (get.status_code, post.status_code) == (404, 405)
    for response in (get, post):
        assert response.headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize("path", ["/%00", "/assets/%00.js", "/" + "a" * 5000, "/assets/" + "b" * 300])
def test_odd_paths_fall_back_instead_of_failing(make_client, dist: Path, path: str) -> None:
    response = make_client(static_dir=dist).get(path)
    assert response.status_code == 200
    assert "<title>console</title>" in response.text


def test_symlinks_out_of_dist_are_not_followed(make_client, dist: Path, tmp_path: Path) -> None:
    (dist / "assets" / "leak.txt").symlink_to(tmp_path / "secret.txt")
    response = make_client(static_dir=dist).get("/assets/leak.txt")
    assert "outside" not in response.text


def test_favicons_at_the_root_are_served_as_images(make_client, dist: Path) -> None:
    # Vite copies public/ (favicon.ico, favicon-32.png, apple-touch-icon.png) to the root of dist/.
    (dist / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    (dist / "favicon-32.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    client = make_client(static_dir=dist)
    ico = client.get("/favicon.ico")
    png = client.get("/favicon-32.png")
    assert (ico.status_code, ico.content) == (200, b"\x00\x00\x01\x00")
    assert (png.status_code, png.content) == (200, b"\x89PNG\r\n\x1a\n")
    assert ico.headers["content-type"].startswith("image/")
    assert png.headers["content-type"] == "image/png"
