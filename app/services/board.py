"""Queries shared by the project board and task views."""

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.auth import ProjectAccess
from app.models import ProjectMember, Role, SkillCategory, Task, TaskStatus, today
from app.services.skills import apply_effective_ratings

BOARD_FILTERS = {"all": "All Tasks", "mine": "My Tasks", "overdue": "Overdue Only"}


@dataclass
class BoardData:
    filter: str
    columns: dict[TaskStatus, list[Task]]
    members_by_user: dict[int, ProjectMember]
    total: int
    filters: dict[str, str] = field(default_factory=dict)


def normalise_filter(access: ProjectAccess, value: str | None) -> str:
    value = value if value in BOARD_FILTERS else None
    if access.is_workforce:
        # Workforce members only ever see their own tasks, so "all" means "mine" for them.
        return "overdue" if value == "overdue" else "mine"
    return value or "all"


def available_filters(access: ProjectAccess) -> dict[str, str]:
    if access.is_workforce:
        return {k: v for k, v in BOARD_FILTERS.items() if k != "all"}
    return BOARD_FILTERS


def members_by_user(db: Session, project_id: int) -> dict[int, ProjectMember]:
    members = db.scalars(
        select(ProjectMember)
        .options(selectinload(ProjectMember.user), selectinload(ProjectMember.skill_category))
        .where(ProjectMember.project_id == project_id)
    ).all()
    apply_effective_ratings(db, members)
    return {m.user_id: m for m in members}


def load_board(db: Session, access: ProjectAccess, filter_value: str | None) -> BoardData:
    flt = normalise_filter(access, filter_value)
    query = (
        select(Task)
        .options(selectinload(Task.category), selectinload(Task.assignee))
        .where(Task.project_id == access.project.id)
        .order_by(Task.position, Task.id)
    )
    if access.is_workforce or flt == "mine":
        query = query.where(Task.assignee_id == access.user.id)
    if flt == "overdue":
        query = query.where(Task.status != TaskStatus.DONE, Task.due_date < today())

    tasks = db.scalars(query).all()
    columns: dict[TaskStatus, list[Task]] = {s: [] for s in TaskStatus}
    for task in tasks:
        columns[task.status].append(task)
    return BoardData(
        filter=flt,
        columns=columns,
        members_by_user=members_by_user(db, access.project.id),
        total=len(tasks),
        filters=available_filters(access),
    )


def assignable_members(db: Session, project_id: int) -> list[ProjectMember]:
    """Everyone on the project who may hold a task (workforce first, then managers)."""
    members = list(members_by_user(db, project_id).values())
    members = [m for m in members if m.user.is_active and m.user.role != Role.ADMIN]
    members.sort(key=lambda m: (m.user.role != Role.USER, m.user.full_name.lower()))
    return members


def active_categories(db: Session) -> list[SkillCategory]:
    return list(
        db.scalars(
            select(SkillCategory)
            .where(SkillCategory.is_active.is_(True))
            .order_by(func.lower(SkillCategory.name))
        ).all()
    )


def next_position(db: Session, project_id: int, status: TaskStatus) -> int:
    current = db.scalar(
        select(func.max(Task.position)).where(Task.project_id == project_id, Task.status == status)
    )
    return (current or 0) + 1
