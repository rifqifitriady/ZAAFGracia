"""Serves the built SPA on the same origin. A path that is not a file of the built SPA gets
`index.html` (the SPA routes `/`, `/sets/*` and `/signin` itself); `/api/*`, `/auth/*` and `/health/*`
never fall back to it, in any letter case. A name under `assets/` that does not exist is a 404, never
the shell, so a stale hashed file cannot arrive as HTML.

Register this after every other route: it matches everything. Nothing outside `static_dir` is ever
served: a request path that holds a NUL byte, a backslash, an empty, `.`/`..` or dot-leading segment,
or that resolves (symlinks included) outside the directory or onto a dotfile is not a file here.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from zaaf_console_managed.problems import Problem

NOT_SPA_PREFIXES = ("api", "auth", "health")
NO_STORE = {"Cache-Control": "no-store"}
IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}
ASSETS = "assets"


def mount_static(app: FastAPI, static_dir: Path) -> None:
    root = static_dir.resolve()
    index = root / "index.html"
    assets = root / ASSETS

    def is_same(a: Path, b: Path) -> bool:
        # By identity on disk, not by spelling: on a case-insensitive filesystem /INDEX.HTML is the shell.
        try:
            return os.path.samefile(a, b)
        except OSError:
            return False

    def is_in_assets(candidate: Path) -> bool:
        return any(is_same(parent, assets) for parent in candidate.parents)

    def find_file(path: str) -> Path | None:
        if not path or "\x00" in path or "\\" in path:
            return None
        if any(not part or part.startswith(".") for part in path.split("/")):
            return None
        try:
            candidate = (root / path).resolve()
            inside = candidate.relative_to(root)
            if any(part.startswith(".") for part in inside.parts) or not candidate.is_file():
                return None
        except (OSError, ValueError):  # outside the directory, a NUL byte or an over-long name: not a file
            return None
        return candidate

    @app.get("/{path:path}", include_in_schema=False)
    async def console(path: str) -> FileResponse:
        if path.lstrip("/").split("/", 1)[0].lower() in NOT_SPA_PREFIXES:
            raise Problem(404, "not_found", "Not found.")
        candidate = find_file(path)
        if candidate is not None and not is_same(candidate, index):
            # Vite names files under assets/ by content hash, so they can be cached for good.
            return FileResponse(candidate, headers=IMMUTABLE if is_in_assets(candidate) else None)
        if path.lower().startswith(f"{ASSETS}/"):
            raise Problem(404, "not_found", "Not found.")
        return FileResponse(index, headers=NO_STORE)
