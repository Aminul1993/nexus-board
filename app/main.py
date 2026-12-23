"""FastAPI application: middleware, routers and HTML-aware error handling."""

import logging
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.auth import flash, verify_csrf
from app.config import BASE_DIR, session_secret, settings
from app.database import engine
from app.routers import admin, analytics, auth, projects, tasks
from app.templating import is_htmx, render, toast_headers

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nexus")

app = FastAPI(
    title=settings.app_name,
    dependencies=[Depends(verify_csrf)],
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None,
    openapi_url=None if settings.is_production else "/openapi.json",
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response: Response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.url.path.startswith(("/api/", "/tasks/", "/projects/")):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# Added last so it runs first: the session must exist before the routes and handlers use it.
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret(settings),
    session_cookie=settings.session_cookie_name,
    max_age=settings.session_max_age_seconds,
    same_site="lax",
    https_only=settings.session_https_only,
)

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

for module in (auth, admin, projects, tasks, analytics):
    app.include_router(module.router)


@app.get("/healthz", include_in_schema=False)
def healthz():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok"}


# --------------------------------------------------------------------------- error handling


def _wants_json(request: Request) -> bool:
    return request.url.path.startswith("/api/") or "application/json" in request.headers.get("accept", "")


def _htmx_error(message: str, code: int, headers: dict | None = None) -> Response:
    """Errors for HTMX requests become a toast and never replace page content: base.html lets
    422 replies swap (for re-rendered forms), so a plain-text 422 would otherwise land in the page."""
    return PlainTextResponse(
        message,
        status_code=code,
        headers={**(headers or {}), "HX-Reswap": "none", **toast_headers(message, "danger")},
    )


def _error_response(request: Request, code: int, message: str, headers: dict | None = None) -> Response:
    if _wants_json(request):
        return JSONResponse({"detail": message}, status_code=code, headers=headers)
    if is_htmx(request):
        return _htmx_error(message, code, headers)
    return render(
        request, "error.html", {"code": code, "message": message}, status_code=code, headers=headers
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    message = exc.detail if isinstance(exc.detail, str) else "Request failed."

    if exc.status_code == status.HTTP_401_UNAUTHORIZED:
        if _wants_json(request):
            return JSONResponse({"detail": message}, status_code=401)
        target = "/login"
        if request.method == "GET" and not is_htmx(request):
            target += "?next=" + quote(request.url.path + (f"?{request.url.query}" if request.url.query else ""))
        if is_htmx(request):
            return PlainTextResponse(message, status_code=401, headers={"HX-Redirect": target})
        return RedirectResponse(target, status.HTTP_303_SEE_OTHER)

    if exc.status_code == status.HTTP_403_FORBIDDEN and not (_wants_json(request) or is_htmx(request)):
        flash(request, message, "danger")
        return RedirectResponse("/dashboard", status.HTTP_303_SEE_OTHER)

    return _error_response(request, exc.status_code, message, getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if _wants_json(request):
        return JSONResponse({"detail": exc.errors()}, status_code=422)
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(p) for p in first.get("loc", [])[1:]) or "request"
    return _error_response(request, 422, f"Invalid {field}: {first.get('msg', 'bad input')}")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    # Runs in ServerErrorMiddleware, outside SessionMiddleware: must not touch the session,
    # so no base template here.
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    message = "Something went wrong on our side. Please try again."
    if _wants_json(request):
        return JSONResponse({"detail": message}, status_code=500)
    if is_htmx(request):
        return _htmx_error(message, 500)
    return HTMLResponse(
        "<!doctype html><title>Server error</title>"
        "<div style='font-family:system-ui;max-width:32rem;margin:15vh auto;padding:0 1rem'>"
        f"<h1>500</h1><p>{message}</p><p><a href='/dashboard'>Back to dashboard</a></p></div>",
        status_code=500,
    )
