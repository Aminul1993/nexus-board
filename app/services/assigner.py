"""Star-rating and workload-balancing assignment engine.

Rules, in order:
1. Only active workforce members (role=user) whose project skill category matches the task.
   A member's rating is their project rating or, if this project has not rated them yet, their
   account average for that category (rounded half up). Members with neither are skipped.
2. Prefer members whose star rating >= the task's complexity. If nobody qualifies, fall back
   to the highest-rated member(s) in that category.
3. Among those, pick the lowest current workload: total estimated hours of To Do + In Progress
   tasks assigned to them across all projects (a person on two projects is busy on both).
4. Ties go to the smallest rating surplus (keep experts free for hard work), then lowest id.

Tasks are placed hardest-first so experts are not used up by easy work.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models import AssignmentSource, Project, ProjectMember, Role, Task, TaskStatus
from app.services.skills import apply_effective_ratings

ACTIVE_STATUSES = (TaskStatus.TODO, TaskStatus.IN_PROGRESS)


@dataclass(frozen=True)
class Candidate:
    user_id: int
    name: str
    category_id: int
    rating: int
    from_account: bool = False  # rating is the account average, not a project rating


@dataclass
class AssignmentResult:
    assigned: int = 0
    unassigned: int = 0
    stretch: int = 0  # assigned to someone rated below the task's complexity (fallback rule)
    via_account: int = 0  # assigned on an account-average rating (not yet rated on the project)

    @property
    def total(self) -> int:
        return self.assigned + self.unassigned

    def summary(self) -> str:
        if self.total == 0:
            return "No tasks needed assigning."
        parts = [f"{self.assigned} of {self.total} tasks assigned"]
        if self.via_account:
            parts.append(f"{self.via_account} matched on account averages (not yet rated on this project)")
        if self.stretch:
            parts.append(f"{self.stretch} to the highest-rated member below the required level")
        if self.unassigned:
            parts.append(f"{self.unassigned} left unassigned (no member in that category)")
        return "; ".join(parts) + "."


def choose_assignee(
    category_id: int | None,
    complexity: int,
    candidates: Sequence[Candidate],
    workload: dict[int, float],
) -> Candidate | None:
    """Pure selection rule; see module docstring."""
    if category_id is None:
        return None
    pool = [c for c in candidates if c.category_id == category_id]
    if not pool:
        return None
    qualified = [c for c in pool if c.rating >= complexity]
    if not qualified:
        top = max(c.rating for c in pool)
        qualified = [c for c in pool if c.rating == top]
    return min(
        qualified,
        key=lambda c: (round(workload.get(c.user_id, 0.0), 4), abs(c.rating - complexity), c.user_id),
    )


def project_candidates(db: Session, project_id: int) -> list[Candidate]:
    members = db.scalars(
        select(ProjectMember)
        .options(selectinload(ProjectMember.user))
        .where(ProjectMember.project_id == project_id, ProjectMember.skill_category_id.is_not(None))
    ).all()
    members = [m for m in members if m.user.role == Role.USER and m.user.is_active]
    apply_effective_ratings(db, members)
    return [
        Candidate(
            user_id=m.user_id,
            name=m.user.full_name,
            category_id=m.skill_category_id,
            rating=m.effective.rating,
            from_account=m.effective.from_account,
        )
        for m in members
        if m.effective is not None
    ]


def current_workload(
    db: Session, user_ids: Iterable[int], exclude_task_ids: Iterable[int] = ()
) -> dict[int, float]:
    user_ids = list(set(user_ids))
    if not user_ids:
        return {}
    query = (
        select(Task.assignee_id, func.coalesce(func.sum(Task.estimated_hours), 0.0))
        .where(Task.assignee_id.in_(user_ids), Task.status.in_(ACTIVE_STATUSES))
        .group_by(Task.assignee_id)
    )
    excluded = [i for i in exclude_task_ids if i is not None]
    if excluded:
        query = query.where(Task.id.not_in(excluded))
    workload: dict[int, float] = defaultdict(float)
    for user_id, hours in db.execute(query):
        workload[user_id] = float(hours or 0.0)
    return workload


def assign_tasks(db: Session, project: Project, tasks: Sequence[Task]) -> AssignmentResult:
    """Assign (or reassign) `tasks` in place. The caller commits."""
    result = AssignmentResult()
    if not tasks:
        return result

    candidates = project_candidates(db, project.id)
    rating_of = {c.user_id: c.rating for c in candidates}
    workload = current_workload(db, rating_of.keys(), exclude_task_ids=[t.id for t in tasks])

    ordered = sorted(
        tasks, key=lambda t: (-t.complexity_rating, -(t.estimated_hours or 0), t.id or 0)
    )
    for task in ordered:
        chosen = choose_assignee(task.category_id, task.complexity_rating, candidates, workload)
        if chosen is None:
            task.assignee_id = None
            task.assignment_source = None
            result.unassigned += 1
            continue
        task.assignee_id = chosen.user_id
        task.assignment_source = AssignmentSource.AUTO
        if task.status in ACTIVE_STATUSES:
            workload[chosen.user_id] = workload.get(chosen.user_id, 0.0) + (task.estimated_hours or 0)
        result.assigned += 1
        if chosen.from_account:
            result.via_account += 1
        if chosen.rating < task.complexity_rating:
            result.stretch += 1
    return result


def reassignable_tasks(db: Session, project_id: int) -> list[Task]:
    """Open tasks the engine may move: unassigned ones, plus auto-assigned To Do tasks.

    Manual overrides and work already in progress are left alone.
    """
    return list(
        db.scalars(
            select(Task).where(
                Task.project_id == project_id,
                Task.status != TaskStatus.DONE,
                or_(
                    Task.assignee_id.is_(None),
                    (Task.status == TaskStatus.TODO)
                    & or_(
                        Task.assignment_source.is_(None),
                        Task.assignment_source != AssignmentSource.MANUAL,
                    ),
                ),
            )
        ).all()
    )


def reassign_project(db: Session, project: Project) -> AssignmentResult:
    return assign_tasks(db, project, reassignable_tasks(db, project.id))
