"""Login / logout."""

from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import (
    dummy_password_hash,
    get_current_user_optional,
    login_throttle,
    login_user,
    logout_user,
    verify_password,
)
from app.database import get_db
from app.models import User
from app.templating import render

router = APIRouter(tags=["auth"])


def _safe_next(target: str | None) -> str:
    """Only allow same-site relative redirects after login."""
    if not target:
        return "/dashboard"
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return "/dashboard"
    return target


@router.get("/")
def index(user: User | None = Depends(get_current_user_optional)):
    return RedirectResponse("/dashboard" if user else "/login", status.HTTP_303_SEE_OTHER)


@router.get("/login")
def login_page(
    request: Request,
    next: str | None = None,
    user: User | None = Depends(get_current_user_optional),
):
    if user:
        return RedirectResponse(_safe_next(next), status.HTTP_303_SEE_OTHER)
    return render(request, "login.html", {"next": _safe_next(next), "email": ""})


@router.post("/login")
def login_submit(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    next: str = Form("/dashboard"),
    db: Session = Depends(get_db),
):
    email = email.strip().lower()
    client_ip = request.client.host if request.client else "unknown"

    def fail(message: str, code: int = status.HTTP_400_BAD_REQUEST):
        return render(
            request,
            "login.html",
            {"error": message, "email": email, "next": _safe_next(next)},
            status_code=code,
        )

    if login_throttle.is_blocked(client_ip, email):
        return fail(
            "Too many failed attempts. Wait a few minutes and try again.",
            status.HTTP_429_TOO_MANY_REQUESTS,
        )

    user = db.scalar(select(User).where(func.lower(User.email) == email)) if email else None
    password_ok = verify_password(password, user.password_hash if user else dummy_password_hash())
    if user is None or not password_ok:
        login_throttle.record_failure(client_ip, email)
        return fail("Incorrect email or password.")
    if not user.is_active:
        return fail("This account has been deactivated. Contact an administrator.")

    login_throttle.reset(client_ip, email)
    login_user(request, user)
    return RedirectResponse(_safe_next(next), status.HTTP_303_SEE_OTHER)


@router.post("/logout")
def logout(request: Request):
    logout_user(request)
    return RedirectResponse("/login", status.HTTP_303_SEE_OTHER)
