"""Password hashing, session helpers, CSRF protection and RBAC dependencies."""

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import bcrypt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import Project, ProjectMember, Role, Task, User

SESSION_USER_KEY = "uid"
SESSION_CSRF_KEY = "csrf"
CSRF_HEADER = "X-CSRF-Token"
CSRF_FIELD = "csrf_token"
MAX_PASSWORD_BYTES = 72  # bcrypt's input limit
BCRYPT_ROUNDS = 12  # cost factor; tests lower it for speed


# --------------------------------------------------------------------------- passwords


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except (ValueError, TypeError):  # malformed hash, or a password over 72 bytes
        return False


_dummy_hash: str | None = None


def dummy_password_hash() -> str:
    """A real bcrypt hash to verify against when the email is unknown, so response time
    does not reveal which accounts exist."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_urlsafe(16))
    return _dummy_hash


# --------------------------------------------------------------------------- sessions


def get_csrf_token(request: Request) -> str:
    token = request.session.get(SESSION_CSRF_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[SESSION_CSRF_KEY] = token
    return token


def login_user(request: Request, user: User) -> None:
    request.session.clear()
    request.session[SESSION_USER_KEY] = user.id
    request.session[SESSION_CSRF_KEY] = secrets.token_urlsafe(32)


def logout_user(request: Request) -> None:
    request.session.clear()


def flash(request: Request, message: str, category: str = "info") -> None:
    messages = request.session.get("_flashes", [])
    messages.append({"message": message, "category": category})
    request.session["_flashes"] = messages


def pop_flashes(request: Request) -> list[dict]:
    return request.session.pop("_flashes", [])


class LoginThrottle:
    """In-process sliding-window limiter for failed logins, with two limits: per client IP +
    email (guessing one account's password) and per client IP alone (one password tried
    against many accounts).

    Counts live in this worker's memory: with several workers each keeps its own, so put a
    shared store (e.g. Redis) behind this if that matters. Expired entries are pruned once the
    table grows large, so memory stays bounded by the failures inside one window.
    """

    PRUNE_ABOVE_KEYS = 10_000
    PRUNE_EVERY_SECONDS = 60.0

    def __init__(
        self,
        max_per_account: int,
        max_per_ip: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_per_account = max_per_account
        self.max_per_ip = max_per_ip
        self.window = window_seconds
        self._clock = clock
        self._failures: dict[tuple[str, ...], list[float]] = {}
        self._last_prune = float("-inf")
        self._lock = threading.Lock()

    @staticmethod
    def _keys(ip: str, email: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return ("account", ip, email), ("ip", ip)

    def _recent(self, key: tuple[str, ...], now: float) -> list[float]:
        return [t for t in self._failures.get(key, []) if now - t < self.window]

    def is_blocked(self, ip: str, email: str) -> bool:
        with self._lock:
            now = self._clock()
            account, any_account = self._keys(ip, email)
            return (
                len(self._recent(account, now)) >= self.max_per_account
                or len(self._recent(any_account, now)) >= self.max_per_ip
            )

    def record_failure(self, ip: str, email: str) -> None:
        with self._lock:
            now = self._clock()
            for key in self._keys(ip, email):
                self._failures[key] = [*self._recent(key, now), now]
            if len(self._failures) > self.PRUNE_ABOVE_KEYS and now - self._last_prune > self.PRUNE_EVERY_SECONDS:
                self._last_prune = now
                self._failures = {k: v for k, v in self._failures.items() if now - v[-1] < self.window}

    def reset(self, ip: str, email: str) -> None:
        """After a successful login. The per-IP count stays, so logging into one's own
        account does not reset a spraying attempt."""
        with self._lock:
            self._failures.pop(self._keys(ip, email)[0], None)

    def clear(self) -> None:
        with self._lock:
            self._failures.clear()


login_throttle = LoginThrottle(
    settings.login_max_attempts, settings.login_max_attempts_per_ip, settings.login_window_seconds
)


# --------------------------------------------------------------------------- CSRF


async def verify_csrf(request: Request) -> None:
    """Reject state-changing requests that lack the session's CSRF token.

    HTMX sends the token as a header (see base.html); plain forms send a hidden field.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    expected = request.session.get(SESSION_CSRF_KEY)
    supplied = request.headers.get(CSRF_HEADER)
    if not supplied:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            value = form.get(CSRF_FIELD)
            supplied = value if isinstance(value, str) else None
    if not expected or not supplied or not secrets.compare_digest(expected, supplied):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Your session expired or the form was stale. Reload the page."
        )


# --------------------------------------------------------------------------- identity


def get_current_user_optional(request: Request, db: Session = Depends(get_db)) -> User | None:
    user_id = request.session.get(SESSION_USER_KEY)
    if not user_id:
        return None
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        request.session.pop(SESSION_USER_KEY, None)
        return None
    request.state.user = user
    return user


def get_current_user(user: User | None = Depends(get_current_user_optional)) -> User:
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Please sign in.")
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != Role.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins only.")
    return user


def require_manager(user: User = Depends(get_current_user)) -> User:
    """Managers and admins (admins hold every manager capability)."""
    if user.role not in (Role.ADMIN, Role.MANAGER):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Managers only.")
    return user


# --------------------------------------------------------------------------- project scope


@dataclass
class ProjectAccess:
    project: Project
    user: User
    membership: ProjectMember | None

    @property
    def is_admin(self) -> bool:
        return self.user.role == Role.ADMIN

    @property
    def can_manage(self) -> bool:
        if self.user.role == Role.ADMIN:
            return True
        return self.user.role == Role.MANAGER and self.membership is not None

    @property
    def is_workforce(self) -> bool:
        return self.user.role == Role.USER


def get_project_access(db: Session, project_id: int, user: User) -> ProjectAccess:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found.")
    membership = db.scalar(
        select(ProjectMember).where(
            ProjectMember.project_id == project_id, ProjectMember.user_id == user.id
        )
    )
    if user.role != Role.ADMIN and membership is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not a member of this project.")
    return ProjectAccess(project=project, user=user, membership=membership)


def require_project_access(
    project_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ProjectAccess:
    return get_project_access(db, project_id, user)


def require_project_manager(access: ProjectAccess = Depends(require_project_access)) -> ProjectAccess:
    if not access.can_manage:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only this project's managers can do that.")
    return access


# --------------------------------------------------------------------------- task scope


@dataclass
class TaskAccess:
    task: Task
    access: ProjectAccess

    @property
    def is_assignee(self) -> bool:
        return self.task.assignee_id == self.access.user.id

    @property
    def can_manage(self) -> bool:
        return self.access.can_manage

    @property
    def can_work_on(self) -> bool:
        """View, move and comment. Workforce members may only touch tasks assigned to them."""
        return self.can_manage or self.is_assignee


def require_task_access(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TaskAccess:
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found.")
    task_access = TaskAccess(task=task, access=get_project_access(db, task.project_id, user))
    if not task_access.can_work_on:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This task is not assigned to you.")
    return task_access


def require_task_manager(task_access: TaskAccess = Depends(require_task_access)) -> TaskAccess:
    if not task_access.can_manage:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only this project's managers can do that.")
    return task_access
