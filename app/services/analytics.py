"""Workload and category analytics for a project (feeds the Chart.js panels)."""

from collections import defaultdict
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Project, ProjectMember, Role, SkillCategory, Task, TaskStatus, today, utcnow
from app.schemas import (
    AnalyticsKPIs,
    CategorySlice,
    ProjectAnalytics,
    WorkloadChart,
    WorkloadMember,
)
from app.services.skills import apply_effective_ratings

UNCATEGORISED_COLOR = "#94a3b8"


def stars(rating: int | None) -> str:
    if not rating:
        return "unrated"
    rating = max(0, min(5, int(rating)))
    return "★" * rating + "☆" * (5 - rating)


def project_analytics(db: Session, project: Project, as_of: date | None = None) -> ProjectAnalytics:
    as_of = as_of or today()
    tasks = db.scalars(
        select(Task).options(selectinload(Task.category)).where(Task.project_id == project.id)
    ).all()
    members = db.scalars(
        select(ProjectMember)
        .options(selectinload(ProjectMember.user), selectinload(ProjectMember.skill_category))
        .where(ProjectMember.project_id == project.id)
    ).all()
    apply_effective_ratings(db, members)
    member_by_user = {m.user_id: m for m in members}

    # ---- KPIs
    open_tasks = [t for t in tasks if t.status != TaskStatus.DONE]
    assigned = [t for t in tasks if t.assignee_id is not None]
    matched = [
        t
        for t in assigned
        if (m := member_by_user.get(t.assignee_id)) is not None
        and m.effective is not None
        and m.effective.rating >= t.complexity_rating
    ]
    states = [t.due_state(as_of) for t in tasks]
    kpis = AnalyticsKPIs(
        task_count=len(tasks),
        open_task_count=len(open_tasks),
        total_hours=round(sum(t.estimated_hours for t in tasks), 1),
        open_hours=round(sum(t.estimated_hours for t in open_tasks), 1),
        done_hours=round(sum(t.estimated_hours for t in tasks if t.status == TaskStatus.DONE), 1),
        overdue_count=states.count("overdue"),
        due_soon_count=states.count("soon"),
        unassigned_count=len(tasks) - len(assigned),
        assigned_count=len(assigned),
        matched_count=len(matched),
        match_rate=round(100 * len(matched) / len(assigned), 1) if assigned else None,
    )

    # ---- workload per person, stacked by status
    hours: dict[int, dict[TaskStatus, float]] = defaultdict(lambda: defaultdict(float))
    for t in assigned:
        hours[t.assignee_id][t.status] += t.estimated_hours

    people = [m for m in members if m.user.role == Role.USER]
    # Include anyone else (e.g. a manager) who holds tasks, so no hours go missing.
    people += [m for m in members if m.user.role != Role.USER and m.user_id in hours]
    people.sort(
        key=lambda m: (
            -sum(hours[m.user_id].values()) if m.user_id in hours else 0,
            m.user.full_name.lower(),
        )
    )

    workload_members = []
    for m in people:
        h = hours.get(m.user_id, {})
        eff = m.effective
        if eff is None:
            rating_label = m.user.role.label
        else:
            rating_label = stars(eff.rating) + (" account avg" if eff.from_account else "")
        workload_members.append(
            WorkloadMember(
                user_id=m.user_id,
                name=m.user.full_name,
                label=f"{m.user.full_name} ({rating_label})",
                rating=eff.rating if eff else None,
                rating_source=("account" if eff.from_account else "project") if eff else None,
                category=m.skill_category.name if m.skill_category else None,
                todo_hours=round(h.get(TaskStatus.TODO, 0.0), 1),
                in_progress_hours=round(h.get(TaskStatus.IN_PROGRESS, 0.0), 1),
                done_hours=round(h.get(TaskStatus.DONE, 0.0), 1),
            )
        )
    workload = WorkloadChart(
        labels=[w.label for w in workload_members],
        members=workload_members,
        todo=[w.todo_hours for w in workload_members],
        in_progress=[w.in_progress_hours for w in workload_members],
        done=[w.done_hours for w in workload_members],
    )

    # ---- category breakdown
    by_category: dict[int | None, list[Task]] = defaultdict(list)
    for t in tasks:
        by_category[t.category_id].append(t)
    categories_by_id = {
        c.id: c for c in db.scalars(select(SkillCategory).order_by(SkillCategory.name)).all()
    }
    slices = []
    for cat_id, cat_tasks in by_category.items():
        cat = categories_by_id.get(cat_id) if cat_id is not None else None
        slices.append(
            CategorySlice(
                name=cat.name if cat else "Uncategorised",
                color=cat.color if cat else UNCATEGORISED_COLOR,
                task_count=len(cat_tasks),
                hours=round(sum(t.estimated_hours for t in cat_tasks), 1),
            )
        )
    slices.sort(key=lambda s: (-s.hours, s.name))

    return ProjectAnalytics(
        project_id=project.id,
        project_name=project.name,
        deadline=project.deadline,
        generated_at=utcnow(),
        kpis=kpis,
        workload=workload,
        categories=slices,
    )
