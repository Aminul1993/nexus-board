"""Pydantic v2 models: Groq structured output, analytics payloads and form validation."""

import re
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from app.auth import MAX_PASSWORD_BYTES
from app.models import TaskStatus

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Typographic characters some models emit. Stored as plain ASCII so search and filters match
# what people type: hyphen, non-breaking hyphen, figure dash, en dash, minus -> "-";
# no-break, narrow no-break and figure spaces -> " ".
PLAIN_TEXT = str.maketrans({
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2212": "-",
    "\u00a0": " ", "\u202f": " ", "\u2007": " ",
})
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _blank_to_none(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return value


OptionalInt = Annotated[int | None, BeforeValidator(_blank_to_none)]
OptionalDate = Annotated[date | None, BeforeValidator(_blank_to_none)]
OptionalStr = Annotated[str | None, BeforeValidator(_blank_to_none)]
OptionalRating = Annotated[Annotated[int, Field(ge=1, le=5)] | None, BeforeValidator(_blank_to_none)]


def form_errors(exc: ValidationError) -> dict[str, str]:
    """Flatten a ValidationError into {field: first message} for re-rendering a form."""
    errors: dict[str, str] = {}
    for err in exc.errors():
        field = str(err["loc"][0]) if err["loc"] else "__all__"
        message = err["msg"].removeprefix("Value error, ")
        errors.setdefault(field, message)
    return errors


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# --------------------------------------------------------------------------- Groq output


class GeneratedTask(BaseModel):
    """One sub-task produced by the LLM. Validated against the live category list via context."""

    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=3, max_length=255)
    description: str = ""
    category_name: str
    complexity_rating: int = Field(ge=1, le=5)
    estimated_hours: float = Field(gt=0, le=400)
    suggested_days_to_complete: int = Field(ge=1, le=365)

    @field_validator("title", mode="before")
    @classmethod
    def _trim_title(cls, value: Any) -> Any:
        return value.translate(PLAIN_TEXT).strip()[:255] if isinstance(value, str) else value

    @field_validator("description", mode="before")
    @classmethod
    def _description_text(cls, value: Any) -> Any:
        if value is None:
            return ""
        return value.translate(PLAIN_TEXT) if isinstance(value, str) else value

    @field_validator("category_name")
    @classmethod
    def _known_category(cls, value: str, info: ValidationInfo) -> str:
        allowed: list[str] = (info.context or {}).get("allowed_categories", [])
        if not allowed:
            return value
        lookup = {name.casefold(): name for name in allowed}
        canonical = lookup.get(value.casefold())
        if canonical is None:
            raise ValueError(f"'{value}' is not one of the allowed categories: {', '.join(allowed)}")
        return canonical

    @field_validator("complexity_rating", mode="before")
    @classmethod
    def _complexity(cls, value: Any) -> Any:
        try:
            return int(_clamp(round(float(value)), 1, 5))
        except (TypeError, ValueError):
            return value

    @field_validator("estimated_hours", mode="before")
    @classmethod
    def _hours(cls, value: Any) -> Any:
        try:
            return round(_clamp(float(value), 0.5, 400), 1)
        except (TypeError, ValueError):
            return value

    @field_validator("suggested_days_to_complete", mode="before")
    @classmethod
    def _days(cls, value: Any) -> Any:
        try:
            return int(_clamp(round(float(value)), 1, 365))
        except (TypeError, ValueError):
            return value


class GeneratedTaskEnvelope(BaseModel):
    """Top-level JSON object returned in JSON mode. Items are validated one by one."""

    tasks: list[dict[str, Any]] = Field(min_length=1)


# --------------------------------------------------------------------------- analytics


class AnalyticsKPIs(BaseModel):
    task_count: int
    open_task_count: int
    total_hours: float
    open_hours: float
    done_hours: float
    overdue_count: int
    due_soon_count: int
    unassigned_count: int
    assigned_count: int
    matched_count: int
    match_rate: float | None = Field(
        description="Percent of assigned tasks whose assignee's star rating (project rating, else "
        "account average) >= task complexity."
    )


class WorkloadMember(BaseModel):
    user_id: int
    name: str
    label: str
    rating: int | None
    rating_source: str | None = Field(
        default=None, description="'project', or 'account' when the account average stands in"
    )
    category: str | None
    todo_hours: float
    in_progress_hours: float
    done_hours: float


class WorkloadChart(BaseModel):
    labels: list[str]
    members: list[WorkloadMember]
    todo: list[float]
    in_progress: list[float]
    done: list[float]


class CategorySlice(BaseModel):
    name: str
    color: str
    task_count: int
    hours: float


class ProjectAnalytics(BaseModel):
    project_id: int
    project_name: str
    deadline: date | None
    generated_at: datetime
    kpis: AnalyticsKPIs
    workload: WorkloadChart
    categories: list[CategorySlice]


# --------------------------------------------------------------------------- forms


def _validate_email(value: str) -> str:
    value = value.strip().lower()
    if len(value) > 255 or not EMAIL_RE.match(value):
        raise ValueError("Enter a valid email address.")
    return value


def _validate_password(value: str) -> str:
    if len(value) < 8:
        raise ValueError("Password must be at least 8 characters.")
    if len(value.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError(f"Password must be at most {MAX_PASSWORD_BYTES} bytes.")
    return value


class CategoryForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=255)
    color: str = "#64748b"

    @field_validator("color")
    @classmethod
    def _hex(cls, value: str) -> str:
        if not HEX_COLOR_RE.match(value):
            raise ValueError("Use a hex colour such as #3b82f6.")
        return value.lower()


class AccountForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: str
    full_name: str = Field(min_length=2, max_length=120)
    password: str

    _email = field_validator("email")(_validate_email)
    _password = field_validator("password")(_validate_password)


class ProjectForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=5000)
    deadline: OptionalDate = None


class MemberForm(BaseModel):
    """Add a workforce member to a project; creates the account when the email is new.

    A blank rating leaves the project rating empty, so matching uses the account's live
    average for this category (requires rating history in that category).
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    email: str
    full_name: OptionalStr = None
    password: OptionalStr = None
    skill_category_id: int
    skill_rating: OptionalRating = None

    _email = field_validator("email")(_validate_email)

    @field_validator("full_name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        if value is not None and not 2 <= len(value) <= 120:
            raise ValueError("Name must be 2-120 characters.")
        return value

    @field_validator("password")
    @classmethod
    def _password(cls, value: str | None) -> str | None:
        return None if value is None else _validate_password(value)


class MemberUpdateForm(BaseModel):
    """A blank rating clears the project rating: matching then uses the account average."""

    skill_category_id: int
    skill_rating: OptionalRating = None


class TaskForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=3, max_length=255)
    description: str = Field(default="", max_length=10_000)
    category_id: OptionalInt = None
    complexity_rating: int = Field(ge=1, le=5)
    estimated_hours: float = Field(ge=0, le=1000)
    due_date: OptionalDate = None
    assignee_id: OptionalInt = None
    status: TaskStatus = TaskStatus.TODO


class CommentForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    content: str = Field(min_length=1, max_length=5000)
