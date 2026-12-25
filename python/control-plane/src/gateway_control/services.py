"""The per-app service objects, created by `create_app` and reached from a request."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import Request

if TYPE_CHECKING:
    from gateway_control.auth import KeyCache, TokenVerifier
    from gateway_control.secret_keys import FileKeyWrap
    from gateway_control.settings import Settings
    from gateway_control.store.pool import Database
    from gateway_control.validate import Validator


@dataclass
class Services:
    settings: Settings
    db: Database
    keys: KeyCache
    verifier: TokenVerifier
    validator: Validator
    gatewayd_version: str = ""  # `gatewayd --version`, read once at startup
    key_wrap: FileKeyWrap | None = None  # set when the config has a `secrets` section
    key_wrap: FileKeyWrap | None = None  # set when the config has a `secrets` section


def get_services(request: Request) -> Services:
    return request.app.state.services
