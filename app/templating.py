"""Shared Jinja2 environment: filters and globals used across templates."""

import json
from datetime import date, datetime, timezone
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from app.auth import get_csrf_token, pop_flashes
from app.config import BASE_DIR, settings
from app.models import Role, TaskStatus, today
from app.services.analytics import stars

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
env = templates.env

AVATAR_COLORS = ["#2563eb", "#7c3aed", "#db2777", "#ea580c", "#0d9488", "#4f46e5", "#0891b2", "#65a30d"]

DUE_BADGES = {
    "overdue": ("Overdue", "text-bg-danger", "bi-exclamation-octagon-fill"),
    "soon": ("Due soon", "text-bg-warning", "bi-hourglass-split"),
    "ok": ("Due", "badge-muted", "bi-calendar3"),
    "done": ("Due", "text-bg-success-subtle", "bi-calendar-check"),
    "none": ("No due date", "badge-muted", "bi-calendar"),
}


def _as_utc(value: datetime) -> datetime:
    # SQLite drops tz info; everything is stored in UTC.
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def fmt_date(value: date | datetime | None, fmt: str = "%d %b %Y") -> str:
    if value is None:
        return ""
    return value.strftime(fmt)


def fmt_datetime(value: datetime | None) -> str:
    if value is None:
        return ""
    return _as_utc(value).strftime("%d %b %Y, %H:%M UTC")


def timeago(value: datetime | None) -> str:
    if value is None:
        return ""
    seconds = int((datetime.now(timezone.utc) - _as_utc(value)).total_seconds())
    if seconds < 45:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            amount = seconds // size
            if unit == "d" and amount > 13:
                return fmt_date(value)
            return f"{amount}{unit} ago"
    return "just now"


def due_badge(task: Any) -> dict[str, str]:
    state = task.due_state()
    label, css, icon = DUE_BADGES[state]
    if task.due_date is not None:
        if state == "overdue":
            days = (today() - task.due_date).days
            text = f"Overdue · {days}d"
        elif state == "soon":
            days = (task.due_date - today()).days
            text = {0: "Due today", 1: "Due tomorrow"}.get(days, f"Due in {days}d")
        else:
            text = fmt_date(task.due_date, "%d %b")
    else:
        text = label
    return {"state": state, "text": text, "css": css, "icon": icon, "label": label}


def avatar_color(user_id: int | None) -> str:
    return AVATAR_COLORS[(user_id or 0) % len(AVATAR_COLORS)]


def hours(value: float | None) -> str:
    if value is None:
        return "0h"
    return f"{value:g}h"


def tojson_attr(value: Any) -> Markup:
    """JSON for use inside a single-quoted HTML attribute (e.g. hx-vals)."""
    return Markup(json.dumps(value).replace("'", "&#39;"))


def csrf_input(request: Request) -> Markup:
    token = get_csrf_token(request)
    return Markup(f'<input type="hidden" name="csrf_token" value="{token}">')


env.filters.update(
    stars=stars,
    fmt_date=fmt_date,
    fmt_datetime=fmt_datetime,
    timeago=timeago,
    hours=hours,
    avatar_color=avatar_color,
    tojson_attr=tojson_attr,
)
env.globals.update(
    app_name=settings.app_name,
    is_production=settings.is_production,
    max_upload_mb=settings.max_upload_mb,
    csrf_token=get_csrf_token,
    csrf_input=csrf_input,
    get_flashed_messages=pop_flashes,
    due_badge=due_badge,
    Role=Role,
    TaskStatus=TaskStatus,
    STATUSES=list(TaskStatus),
)


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    ctx = {"current_user": getattr(request.state, "user", None), "today": today()}
    ctx.update(context or {})
    return templates.TemplateResponse(request, name, ctx, status_code=status_code, headers=headers)


def hx_trigger(events: dict[str, Any]) -> dict[str, str]:
    """Build an HX-Trigger header that fires client-side events after an HTMX response."""
    return {"HX-Trigger": json.dumps(events)}


def toast_headers(message: str, level: str = "success", **events: Any) -> dict[str, str]:
    """HX-Trigger header showing a toast, plus any other client events (e.g. taskChanged=True)."""
    return hx_trigger({"showToast": {"message": message, "level": level}, **events})


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"
