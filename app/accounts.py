from __future__ import annotations

import hashlib
import hmac
import html
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .database import DEFAULT_OWNER, connect_db
from .security import configured_users, hash_password, require_admin

router = APIRouter()
INVITATION_TTL = 24 * 60 * 60


@router.post("/api/admin/account-invitations", status_code=status.HTTP_201_CREATED)
def create_invitation(username: Annotated[str, Depends(require_admin)]) -> dict:
    if username != DEFAULT_OWNER:
        raise HTTPException(status_code=403, detail="Only the server owner can invite new accounts")
    token = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + INVITATION_TTL
    with connect_db() as connection:
        connection.execute("DELETE FROM account_invitations WHERE expires_at <= ?", (int(time.time()),))
        connection.execute(
            "INSERT INTO account_invitations(token_hash, expires_at) VALUES (?, ?)",
            (hashlib.sha256(token.encode("ascii")).hexdigest(), expires_at),
        )
    return {"invitation": token, "expires_at": expires_at}


def signup_form(error: str = "", response_status: int = 200) -> HTMLResponse:
    token = secrets.token_urlsafe(24)
    template = (Path(__file__).resolve().parent / "templates" / "signup.html").read_text(encoding="utf-8")
    body = template.replace("__CSRF_TOKEN__", html.escape(token, quote=True))
    body = body.replace("__ERROR__", f'<p role="alert">{html.escape(error)}</p>' if error else "")
    response = HTMLResponse(body, status_code=response_status, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        "items_signup_csrf", token, max_age=600, path="/signup",
        secure=os.environ.get("APP_ENV", "development").lower() == "production",
        httponly=True, samesite="strict",
    )
    return response


@router.get("/signup", response_class=HTMLResponse)
def signup_page() -> HTMLResponse:
    return signup_form()


@router.post("/signup", response_class=HTMLResponse)
def signup(
    request: Request,
    username: Annotated[str, Form(min_length=1, max_length=40)],
    password: Annotated[str, Form(min_length=14, max_length=1024)],
    invitation: Annotated[str, Form(min_length=1, max_length=120)],
    csrf_token: Annotated[str, Form(min_length=1, max_length=120)],
) -> Response:
    if os.environ.get("APP_ENV", "development").lower() == "production" and request.url.scheme != "https":
        raise HTTPException(status_code=403, detail="HTTPS is required for registration")
    csrf_cookie = request.cookies.get("items_signup_csrf", "")
    if not csrf_cookie or not hmac.compare_digest(csrf_cookie.encode("utf-8"), csrf_token.encode("utf-8")):
        return signup_form("Your form expired. Please try again.", 403)
    username = username.strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{2,39}", username):
        return signup_form("Use 3–40 letters, numbers, underscores, or hyphens; start with a letter or number.", 400)
    if any(name.casefold() == username.casefold() for name in configured_users()):
        return signup_form("That username is unavailable.", 409)
    try:
        token_hash = hashlib.sha256(invitation.encode("ascii")).hexdigest()
    except UnicodeEncodeError:
        return signup_form("Invitation is invalid or expired.", 400)
    now = int(time.time())
    with connect_db() as connection:
        valid = connection.execute(
            "SELECT 1 FROM account_invitations WHERE token_hash = ? AND expires_at > ?", (token_hash, now)
        ).fetchone()
    if valid is None:
        return signup_form("Invitation is invalid or expired.", 400)
    password_hash = hash_password(password)
    try:
        with connect_db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            consumed = connection.execute(
                "DELETE FROM account_invitations WHERE token_hash = ? AND expires_at > ?",
                (token_hash, int(time.time())),
            )
            if not consumed.rowcount:
                return signup_form("Invitation is invalid or expired.", 400)
            connection.execute(
                "INSERT INTO user_accounts(username, password_hash, created_at) VALUES (?, ?, ?)",
                (username, password_hash, now),
            )
            connection.executemany(
                "INSERT INTO categories(owner_username, name) VALUES (?, ?)",
                [(username, name) for name in ("Lighting", "Tools", "Home")],
            )
    except sqlite3.IntegrityError:
        return signup_form("That username is unavailable.", 409)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie("items_signup_csrf", path="/signup")
    return response
