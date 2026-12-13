"""Sign-in, sign-out, session and password change for the single local administrator."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from zaaf_console.auth_store import InvalidCurrentPassword, PasswordPolicyError, User
from zaaf_console.problems import Problem
from zaaf_console.sessions import ABSOLUTE_LIFETIME_SECONDS, Session

COOKIE_NAME = "zaaf_session"

router = APIRouter(prefix="/api/auth")


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=128)
    password: str = Field(max_length=1024)


class PasswordBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


def services(request: Request):  # -> Services (import cycle with app.py avoided)
    return request.app.state.services


def current_session(request: Request) -> Session:
    """Any signed-in session, including one that still has to change the default password."""
    session_id = request.cookies.get(COOKIE_NAME)
    session = services(request).sessions.get(session_id) if session_id else None
    if session is None:
        raise Problem(401, "unauthenticated", "Sign in to use the console.")
    return session


def active_session(request: Request, session: Annotated[Session, Depends(current_session)]) -> Session:
    """A signed-in session whose password is no longer the default one."""
    if services(request).auth.user().must_change_password:
        raise Problem(403, "password_change_required", "Change the default password before using the console.")
    return session


def _session_body(user: User) -> dict[str, object]:
    return {"user": user.username, "must_change_password": user.must_change_password}


def _set_cookie(response: Response, session: Session) -> None:
    response.set_cookie(
        COOKIE_NAME,
        session.id,
        max_age=ABSOLUTE_LIFETIME_SECONDS,
        path="/",
        httponly=True,
        samesite="strict",
    )


def _locked(seconds: int) -> Problem:
    return Problem(
        429,
        "login_locked",
        "Too many failed sign-in attempts.",
        f"Try again in {seconds} seconds.",
        headers={"Retry-After": str(seconds)},
        retry_after=seconds,
    )


@router.get("/session")
def get_session(request: Request, _: Annotated[Session, Depends(current_session)]) -> dict[str, object]:
    return _session_body(services(request).auth.user())


@router.post("/login")
def login(request: Request, response: Response, body: LoginBody) -> dict[str, object]:
    svc = services(request)
    # Check and reserve in one step: the slow verification must not be reachable by a parallel burst.
    retry_after = svc.throttle.begin_attempt(body.username)
    if retry_after is not None:
        raise _locked(retry_after)
    user = svc.auth.verify(body.username, body.password)
    if user is None:
        raise Problem(401, "invalid_credentials", "Incorrect username or password.")
    svc.throttle.record_success(body.username)
    old = request.cookies.get(COOKIE_NAME)
    if old:
        svc.sessions.delete(old)
    _set_cookie(response, svc.sessions.create(user.username))
    return _session_body(user)


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response) -> None:
    session_id = request.cookies.get(COOKIE_NAME)
    if session_id:
        services(request).sessions.delete(session_id)
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="strict")


@router.post("/password")
def change_password(
    request: Request,
    response: Response,
    body: PasswordBody,
    session: Annotated[Session, Depends(current_session)],
) -> dict[str, object]:
    svc = services(request)
    retry_after = svc.throttle.begin_attempt(session.username)
    if retry_after is not None:
        raise _locked(retry_after)
    try:
        user = svc.auth.change_password(body.current_password, body.new_password)
    except InvalidCurrentPassword:
        raise Problem(400, "invalid_current_password", "The current password is incorrect.") from None
    except PasswordPolicyError as error:
        # The current password was right (it is checked first), so this is not a guessing attempt.
        svc.throttle.record_success(session.username)
        raise Problem(400, "password_policy", "The new password is not allowed.", str(error)) from None
    svc.throttle.record_success(session.username)
    # Rotate: every existing session (this one included) ends; this browser gets a new one.
    svc.sessions.delete_all()
    _set_cookie(response, svc.sessions.create(user.username))
    return _session_body(user)
