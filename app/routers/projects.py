"""Dashboard, project board, workforce management, BRD upload and re-assignment."""

import logging
from datetime import timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import case, distinct, func, select
from sqlalchemy.orm import Session, selectinload

from app.auth import (
    ProjectAccess,
    flash,
    get_current_user,
    hash_password,
    require_admin,
    require_project_access,
    require_project_manager,
)
from app.config import settings
from app.database import get_db
from app.models import (
    Document,
    DocumentStatus,
    Project,
    ProjectMember,
    Role,
    SkillCategory,
    Task,
    TaskStatus,
    User,
    today,
)
from app.schemas import EMAIL_RE, MemberForm, MemberUpdateForm, ProjectForm, form_errors
from app.services import assigner
from app.services.board import (
    active_categories,
    load_board,
    members_by_user,
    next_position,
)
from app.services.brd_parser import ALLOWED_EXTENSIONS, BRDParseError, extract_text
from app.services.groq_service import GenerationResult, GroqServiceError, generate_tasks_from_brd
from app.services.skills import account_averages, category_average, record_rating
from app.templating import render, toast_headers

log = logging.getLogger(__name__)
router = APIRouter(tags=["projects"])

OPEN = (TaskStatus.TODO, TaskStatus.IN_PROGRESS)


# --------------------------------------------------------------------------- helpers


def _accessible_projects(db: Session, user: User) -> list[Project]:
    query = select(Project).order_by(Project.deadline.is_(None), Project.deadline, Project.name)
    if user.role != Role.ADMIN:
        query = query.join(ProjectMember).where(ProjectMember.user_id == user.id)
    return list(db.scalars(query).unique().all())


def _project_stats(db: Session, project_ids: list[int]) -> dict[int, dict]:
    stats = {
        pid: {"tasks": 0, "done": 0, "open_hours": 0.0, "overdue": 0, "workforce": 0, "managers": []}
        for pid in project_ids
    }
    if not project_ids:
        return stats
    as_of = today()
    rows = db.execute(
        select(
            Task.project_id,
            func.count(Task.id),
            func.sum(case((Task.status == TaskStatus.DONE, 1), else_=0)),
            func.sum(case((Task.status != TaskStatus.DONE, Task.estimated_hours), else_=0.0)),
            func.sum(
                case(((Task.status != TaskStatus.DONE) & (Task.due_date < as_of), 1), else_=0)
            ),
        )
        .where(Task.project_id.in_(project_ids))
        .group_by(Task.project_id)
    ).all()
    for pid, total, done, open_hours, overdue in rows:
        stats[pid].update(
            tasks=total, done=done or 0, open_hours=round(float(open_hours or 0), 1),
            overdue=overdue or 0,
        )
    members = db.execute(
        select(ProjectMember.project_id, User)
        .join(User, User.id == ProjectMember.user_id)
        .where(ProjectMember.project_id.in_(project_ids))
    ).all()
    for pid, user in members:
        if user.role == Role.USER:
            stats[pid]["workforce"] += 1
        elif user.role == Role.MANAGER:
            stats[pid]["managers"].append(user)
    return stats


def _my_tasks(db: Session, user: User) -> list[Task]:
    return list(
        db.scalars(
            select(Task)
            .options(selectinload(Task.project), selectinload(Task.category))
            .where(Task.assignee_id == user.id, Task.status != TaskStatus.DONE)
            .order_by(Task.due_date.is_(None), Task.due_date, Task.id)
        ).all()
    )


# --------------------------------------------------------------------------- dashboard


@router.get("/dashboard")
def dashboard(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    projects = _accessible_projects(db, user)
    project_ids = [p.id for p in projects]
    stats = _project_stats(db, project_ids)
    context: dict = {"projects": projects, "stats": stats}

    if user.role == Role.USER:
        my_tasks = _my_tasks(db, user)
        context.update(
            my_tasks=my_tasks,
            kpis={
                "open": len(my_tasks),
                "in_progress": sum(1 for t in my_tasks if t.status == TaskStatus.IN_PROGRESS),
                "overdue": sum(1 for t in my_tasks if t.due_state() == "overdue"),
                "open_hours": round(sum(t.estimated_hours for t in my_tasks), 1),
            },
        )
    else:
        workforce = 0
        if project_ids:
            workforce = db.scalar(
                select(func.count(distinct(ProjectMember.user_id)))
                .join(User, User.id == ProjectMember.user_id)
                .where(ProjectMember.project_id.in_(project_ids), User.role == Role.USER)
            ) or 0
        context["kpis"] = {
            "projects": len(projects),
            "open_tasks": sum(s["tasks"] - s["done"] for s in stats.values()),
            "overdue": sum(s["overdue"] for s in stats.values()),
            "open_hours": round(sum(s["open_hours"] for s in stats.values()), 1),
            "workforce": workforce,
        }
        if user.role == Role.ADMIN:
            context["all_managers"] = db.scalars(
                select(User)
                .where(User.role == Role.MANAGER, User.is_active.is_(True))
                .order_by(User.full_name)
            ).all()
    return render(request, "dashboard.html", context)


@router.get("/dashboard/my-tasks")
def dashboard_my_tasks(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return render(request, "partials/my_tasks.html", {"my_tasks": _my_tasks(db, user)})


# --------------------------------------------------------------------------- project CRUD (admin)


def _manager_ids_from_form(db: Session, raw_ids: list[str]) -> list[int]:
    ids = {int(i) for i in raw_ids if str(i).isdigit()}
    if not ids:
        return []
    return list(
        db.scalars(
            select(User.id).where(User.id.in_(ids), User.role == Role.MANAGER, User.is_active.is_(True))
        ).all()
    )


@router.post("/projects")
def create_project(
    request: Request,
    name: str = Form(""),
    description: str = Form(""),
    deadline: str = Form(""),
    manager_ids: list[str] = Form(default=[]),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        data = ProjectForm(name=name, description=description, deadline=deadline)
    except ValidationError as exc:
        flash(request, "Project not created: " + "; ".join(form_errors(exc).values()), "danger")
        return RedirectResponse("/dashboard", status.HTTP_303_SEE_OTHER)
    project = Project(**data.model_dump(), created_by_id=admin.id)
    db.add(project)
    db.flush()
    for manager_id in _manager_ids_from_form(db, manager_ids):
        db.add(ProjectMember(project_id=project.id, user_id=manager_id))
    db.commit()
    flash(request, f"Project “{project.name}” created.", "success")
    return RedirectResponse(f"/projects/{project.id}", status.HTTP_303_SEE_OTHER)


@router.post("/projects/{project_id}/edit")
def edit_project(
    request: Request,
    project_id: int,
    name: str = Form(""),
    description: str = Form(""),
    deadline: str = Form(""),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found.")
    try:
        data = ProjectForm(name=name, description=description, deadline=deadline)
    except ValidationError as exc:
        flash(request, "Project not saved: " + "; ".join(form_errors(exc).values()), "danger")
    else:
        project.name, project.description, project.deadline = data.name, data.description, data.deadline
        db.commit()
        flash(request, "Project details saved.", "success")
    return RedirectResponse(f"/projects/{project_id}#settings", status.HTTP_303_SEE_OTHER)


@router.post("/projects/{project_id}/delete")
def delete_project(
    request: Request,
    project_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found.")
    name = project.name
    db.delete(project)
    db.commit()
    flash(request, f"Project “{name}” deleted.", "success")
    return RedirectResponse("/dashboard", status.HTTP_303_SEE_OTHER)


# --------------------------------------------------------------------------- board


@router.get("/projects/{project_id}")
def project_board(
    request: Request,
    filter: str | None = None,
    access: ProjectAccess = Depends(require_project_access),
    db: Session = Depends(get_db),
):
    board = load_board(db, access, filter)
    context = {"access": access, "project": access.project, "board": board}
    if access.can_manage:
        context.update(_workforce_context(db, access))
        context["documents"] = _documents(db, access.project.id)
        context["allowed_extensions"] = sorted(ALLOWED_EXTENSIONS)
        context["max_upload_mb"] = settings.max_upload_mb
    else:
        mine = [t for column in board.columns.values() for t in column]
        context["my_summary"] = {
            "open": sum(1 for t in mine if t.status != TaskStatus.DONE),
            "overdue": sum(1 for t in mine if t.due_state() == "overdue"),
            "open_hours": round(sum(t.estimated_hours for t in mine if t.status != TaskStatus.DONE), 1),
            "done": sum(1 for t in mine if t.status == TaskStatus.DONE),
        }
    return render(request, "project_board.html", context)


@router.get("/projects/{project_id}/board")
def board_partial(
    request: Request,
    filter: str | None = None,
    access: ProjectAccess = Depends(require_project_access),
    db: Session = Depends(get_db),
):
    board = load_board(db, access, filter)
    return render(
        request,
        "partials/kanban_board.html",
        {"access": access, "project": access.project, "board": board},
    )


# --------------------------------------------------------------------------- workforce


def _workforce_context(db: Session, access: ProjectAccess) -> dict:
    members = list(members_by_user(db, access.project.id).values())
    open_hours = dict(
        db.execute(
            select(Task.assignee_id, func.sum(Task.estimated_hours))
            .where(Task.project_id == access.project.id, Task.status.in_(OPEN))
            .group_by(Task.assignee_id)
        ).all()
    )
    workforce = sorted(
        (m for m in members if m.user.role == Role.USER), key=lambda m: m.user.full_name.lower()
    )
    managers = sorted(
        (m for m in members if m.user.role == Role.MANAGER), key=lambda m: m.user.full_name.lower()
    )
    context = {
        "workforce": workforce,
        "project_managers": managers,
        "open_hours": {k: round(float(v or 0), 1) for k, v in open_hours.items()},
        "categories": active_categories(db),
        "all_categories": db.scalars(select(SkillCategory).order_by(SkillCategory.name)).all(),
        # (user_id, category_id) -> CategoryAverage, the account-wide average shown beside each rating
        "account_avgs": {
            (user_id, avg.category_id): avg
            for user_id, averages in account_averages(db, [m.user_id for m in workforce]).items()
            for avg in averages
        },
        # Same, without this project's own ratings: what matching uses if the project rating is cleared.
        "fallback_avgs": {
            (user_id, avg.category_id): avg
            for user_id, averages in account_averages(
                db, [m.user_id for m in workforce], exclude_project_id=access.project.id
            ).items()
            for avg in averages
        },
    }
    if access.is_admin:
        assigned_ids = {m.user_id for m in managers}
        context["available_managers"] = [
            u
            for u in db.scalars(
                select(User)
                .where(User.role == Role.MANAGER, User.is_active.is_(True))
                .order_by(User.full_name)
            ).all()
            if u.id not in assigned_ids
        ]
    return context


def _render_workforce(
    request: Request,
    db: Session,
    access: ProjectAccess,
    *,
    errors: dict | None = None,
    form: dict | None = None,
    status_code: int = 200,
    headers: dict | None = None,
):
    form = form or {}
    suggestion = _member_suggestion(db, access, form.get("email", ""), form.get("skill_category_id"))
    return render(
        request,
        "partials/workforce_list.html",
        {
            "access": access,
            "project": access.project,
            **_workforce_context(db, access),
            "errors": errors or {},
            "form": form,
            "suggestion": suggestion,
            "selected_rating": form.get("skill_rating", "3") if form else "3",
            "average": suggestion.get("current") if suggestion and not suggestion.get("problem") else None,
        },
        status_code=status_code,
        headers=headers,
    )


def _member_suggestion(db: Session, access: ProjectAccess, email: str, category_id) -> dict | None:
    """Look up the email typed into the add-member form: is it an existing account, can it
    join, and what is its rating history (per-category account averages)?"""
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        return None
    user = db.scalar(select(User).where(func.lower(User.email) == email))
    if user is None:
        return {"new_account": True}
    problem = None
    if user.role != Role.USER:
        problem = f"This is a {user.role.label.lower()} account; only workforce accounts can join a team."
    elif not user.is_active:
        problem = "This account is deactivated. Ask an admin to reactivate it."
    elif db.scalar(
        select(ProjectMember.id).where(
            ProjectMember.project_id == access.project.id, ProjectMember.user_id == user.id
        )
    ):
        problem = "This person is already on this project."
    averages = account_averages(db, [user.id]).get(user.id, [])
    selected_category = int(category_id) if str(category_id or "").isdigit() else None
    current = next((a for a in averages if a.category_id == selected_category), None)
    return {"user": user, "problem": problem, "averages": averages, "current": current}


def _remove_membership(db: Session, member: ProjectMember) -> int:
    """Delete a membership and release the person's open tasks on that project."""
    released = 0
    for task in db.scalars(
        select(Task).where(
            Task.project_id == member.project_id,
            Task.assignee_id == member.user_id,
            Task.status != TaskStatus.DONE,
        )
    ):
        task.assignee_id = None
        task.assignment_source = None
        released += 1
    db.delete(member)
    return released


@router.get("/projects/{project_id}/members")
def members_partial(
    request: Request,
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    return _render_workforce(request, db, access)


@router.get("/projects/{project_id}/members/suggest")
def member_suggestion(
    request: Request,
    email: str = "",
    skill_category_id: str = "",
    skill_rating: str = "",
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    """HTMX: account hint for the add-member form, plus the rating select (out-of-band swap)
    defaulting to "Use account average" when the account has history in the chosen category."""
    suggestion = _member_suggestion(db, access, email, skill_category_id)
    current = suggestion.get("current") if suggestion and not suggestion.get("problem") else None
    selected = "" if current else (skill_rating or "3")
    return render(
        request,
        "partials/member_suggestion.html",
        {"suggestion": suggestion, "selected_rating": selected, "average": current, "errors": {}, "oob": True},
    )


@router.post("/projects/{project_id}/members")
def add_member(
    request: Request,
    email: str = Form(""),
    full_name: str = Form(""),
    password: str = Form(""),
    skill_category_id: str = Form(""),
    skill_rating: str = Form(""),
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    raw = {
        "email": email, "full_name": full_name, "skill_category_id": skill_category_id,
        "skill_rating": skill_rating,
    }

    def fail(errors: dict):
        return _render_workforce(request, db, access, errors=errors, form=raw, status_code=422)

    try:
        data = MemberForm(**raw, password=password)
    except ValidationError as exc:
        return fail(form_errors(exc))

    category = db.get(SkillCategory, data.skill_category_id)
    if category is None or not category.is_active:
        return fail({"skill_category_id": "Choose an active skill category."})

    # Same rules as the live lookup the form shows while typing.
    lookup = _member_suggestion(db, access, data.email, category.id) or {}
    if lookup.get("problem"):
        return fail({"email": lookup["problem"]})
    user = lookup.get("user")

    # No rating: leave the project rating empty so matching uses the live account average.
    # That needs history in this category, otherwise the person could never be auto-assigned.
    rating, average = data.skill_rating, None
    if rating is None:
        average = lookup.get("current")
        if average is None:
            return fail({"skill_rating": f"Choose a star rating: there is no {category.name} rating history to use."})

    created = user is None
    if created:
        missing = {}
        if not data.full_name:
            missing["full_name"] = "Name is required for a new account."
        if not data.password:
            missing["password"] = "Set an initial password for the new account."
        if missing:
            return fail(missing)
        user = User(
            email=data.email,
            full_name=data.full_name,
            password_hash=hash_password(data.password),
            role=Role.USER,
        )
        db.add(user)
        db.flush()
        created = True

    member = ProjectMember(
        project_id=access.project.id,
        user_id=user.id,
        skill_category_id=category.id,
        skill_rating=rating,
    )
    db.add(member)
    db.flush()
    record_rating(db, member, access.user.id)
    db.commit()
    verb = "created and added" if created else "added"
    if average:
        rated = f"using their {average.average:g}★ account average until rated here"
    else:
        rated = "★" * rating
    return _render_workforce(
        request, db, access,
        headers=toast_headers(f"{user.full_name} {verb} as {category.name} ({rated}).", analyticsRefresh=True),
    )


def _get_member(db: Session, access: ProjectAccess, member_id: int) -> ProjectMember:
    member = db.get(ProjectMember, member_id)
    if member is None or member.project_id != access.project.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Member not found on this project.")
    return member


@router.post("/projects/{project_id}/members/{member_id}")
def update_member(
    request: Request,
    member_id: int,
    skill_category_id: str = Form(""),
    skill_rating: str = Form(""),
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    member = _get_member(db, access, member_id)
    if member.user.role != Role.USER:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only workforce members have skill ratings.")
    try:
        data = MemberUpdateForm(skill_category_id=skill_category_id, skill_rating=skill_rating)
    except ValidationError as exc:
        raise HTTPException(422, "; ".join(form_errors(exc).values()))
    category = db.get(SkillCategory, data.skill_category_id)
    if category is None:
        raise HTTPException(422, "Unknown skill category.")
    member.skill_category_id = category.id
    member.skill_rating = data.skill_rating
    record_rating(db, member, access.user.id)  # a cleared rating withdraws this project's record
    db.flush()
    if data.skill_rating is None:
        average = category_average(db, member.user_id, category.id)
        if average is None:
            db.rollback()
            raise HTTPException(
                422, f"{member.user.full_name} has no other {category.name} rating history; choose a rating."
            )
        rated = f"using account average {average.average:g}★"
    else:
        rated = "★" * data.skill_rating
    db.commit()
    return _render_workforce(
        request, db, access,
        headers=toast_headers(f"{member.user.full_name}: {category.name}, {rated}.", analyticsRefresh=True),
    )


@router.delete("/projects/{project_id}/members/{member_id}")
def remove_member(
    request: Request,
    member_id: int,
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    member = _get_member(db, access, member_id)
    if member.user.role != Role.USER:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Use the managers section to remove a manager.")
    name = member.user.full_name
    released = _remove_membership(db, member)
    db.commit()
    note = f" {released} open task(s) are now unassigned." if released else ""
    return _render_workforce(
        request, db, access, headers=toast_headers(f"{name} removed from the project.{note}", taskChanged=True)
    )


@router.post("/projects/{project_id}/managers")
def add_project_manager(
    request: Request,
    user_id: str = Form(""),
    access: ProjectAccess = Depends(require_project_access),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    manager = db.get(User, int(user_id)) if user_id.isdigit() else None
    if manager is None or manager.role != Role.MANAGER or not manager.is_active:
        raise HTTPException(422, "Choose an active manager.")
    exists = db.scalar(
        select(ProjectMember.id).where(
            ProjectMember.project_id == access.project.id, ProjectMember.user_id == manager.id
        )
    )
    if not exists:
        db.add(ProjectMember(project_id=access.project.id, user_id=manager.id))
        db.commit()
    return _render_workforce(request, db, access, headers=toast_headers(f"{manager.full_name} now manages this project."))


@router.delete("/projects/{project_id}/managers/{user_id}")
def remove_project_manager(
    request: Request,
    user_id: int,
    access: ProjectAccess = Depends(require_project_access),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    member = db.scalar(
        select(ProjectMember).where(
            ProjectMember.project_id == access.project.id, ProjectMember.user_id == user_id
        )
    )
    if member is None or member.user.role != Role.MANAGER:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That manager is not on this project.")
    name = member.user.full_name
    _remove_membership(db, member)
    db.commit()
    return _render_workforce(
        request, db, access, headers=toast_headers(f"{name} no longer manages this project.", taskChanged=True)
    )


# --------------------------------------------------------------------------- BRD documents


def _documents(db: Session, project_id: int) -> list[Document]:
    return list(
        db.scalars(
            select(Document)
            .options(selectinload(Document.uploaded_by))
            .where(Document.project_id == project_id)
            .order_by(Document.created_at.desc(), Document.id.desc())
        ).all()
    )


def _render_documents(request: Request, db: Session, access: ProjectAccess, headers: dict | None = None):
    return render(
        request,
        "partials/document_list.html",
        {"access": access, "project": access.project, "documents": _documents(db, access.project.id)},
        headers=headers,
    )


def _save_generated_tasks(
    db: Session, access: ProjectAccess, document: Document, result: GenerationResult, auto_assign: bool
) -> str:
    """Store the AI's tasks for a document, optionally auto-assign them. Returns a summary."""
    category_ids = {c.name: c.id for c in db.scalars(select(SkillCategory))}
    start_day = today()
    position = next_position(db, access.project.id, TaskStatus.TODO)
    new_tasks = []
    for offset, generated in enumerate(result.tasks):
        task = Task(
            project_id=access.project.id,
            document_id=document.id,
            title=generated.title,
            description=generated.description,
            category_id=category_ids.get(generated.category_name),
            complexity_rating=generated.complexity_rating,
            estimated_hours=generated.estimated_hours,
            due_date=start_day + timedelta(days=generated.suggested_days_to_complete),
            status=TaskStatus.TODO,
            position=position + offset,
            created_by_id=access.user.id,
        )
        db.add(task)
        new_tasks.append(task)
    db.flush()

    document.status = DocumentStatus.PROCESSED
    document.error_message = None
    document.task_count = len(new_tasks)

    summary = f"Generated {len(new_tasks)} tasks from {document.original_filename}."
    if result.dropped:
        summary += f" {len(result.dropped)} invalid task(s) were skipped."
    if result.truncated:
        summary += f" Only the first {settings.brd_max_chars:,} characters were analysed."
    if auto_assign:
        summary += " " + assigner.assign_tasks(db, access.project, new_tasks).summary()
    return summary


def _process_document(
    request: Request, db: Session, access: ProjectAccess, document: Document, auto_assign: bool
):
    """Run the AI on a saved document and store the resulting tasks.

    The document is committed as "processing" before the slow AI call, and the read transaction
    is closed, so no database connection is held while waiting and a repeat upload can see
    that this one is still running.
    """
    document.start_processing()
    db.commit()
    # Descriptions tell the AI what work belongs in each category (e.g. design vs build).
    descriptions = {c.name: c.description for c in active_categories(db)}
    text, project_name, deadline = document.extracted_text, access.project.name, access.project.deadline
    db.commit()  # release the connection for the duration of the AI call

    try:
        result = generate_tasks_from_brd(
            text, list(descriptions), project_name=project_name, project_deadline=deadline,
            category_descriptions=descriptions,
        )
    except GroqServiceError as exc:
        document.status = DocumentStatus.FAILED
        document.error_message = str(exc)
        db.commit()
        log.warning("BRD generation failed for project %s: %s", access.project.id, exc)
        return _render_documents(request, db, access, headers=toast_headers(str(exc), "danger"))
    except Exception:
        db.rollback()
        document.status = DocumentStatus.FAILED
        document.error_message = "Unexpected error while generating tasks. Try again."
        db.commit()
        raise

    summary = _save_generated_tasks(db, access, document, result, auto_assign)
    db.commit()
    return _render_documents(request, db, access, headers=toast_headers(summary, taskChanged=True))


@router.get("/projects/{project_id}/documents")
def documents_partial(
    request: Request,
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    return _render_documents(request, db, access)


@router.post("/projects/{project_id}/documents")
def upload_brd(
    request: Request,
    file: UploadFile = File(...),
    auto_assign: bool = Form(False),
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    data = file.file.read(settings.max_upload_bytes + 1)
    filename = (file.filename or "document")[:255]
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(413, f"Files must be {settings.max_upload_mb} MB or smaller.")

    # The same file still being processed (e.g. the browser gave up waiting and it was sent
    # again): refuse, or its tasks would be created twice.
    in_flight = db.scalars(
        select(Document).where(
            Document.project_id == access.project.id,
            Document.original_filename == filename,
            Document.size_bytes == len(data),
            Document.status == DocumentStatus.PROCESSING,
        )
    ).all()
    if any(d.is_busy for d in in_flight):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"“{filename}” is already being processed. Its tasks will appear when it finishes.",
        )

    document = Document(
        project_id=access.project.id,
        uploaded_by_id=access.user.id,
        original_filename=filename,
        content_type=(file.content_type or "")[:120],
        size_bytes=len(data),
    )
    try:
        document.extracted_text = extract_text(filename, data)
    except BRDParseError as exc:
        document.status = DocumentStatus.FAILED
        document.error_message = str(exc)
        db.add(document)
        db.commit()
        return _render_documents(request, db, access, headers=toast_headers(str(exc), "danger"))

    db.add(document)
    return _process_document(request, db, access, document, auto_assign)


@router.post("/projects/{project_id}/documents/{document_id}/retry")
def retry_document(
    request: Request,
    document_id: int,
    auto_assign: bool = Form(True),
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    document = db.get(Document, document_id)
    if document is None or document.project_id != access.project.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found.")
    if document.is_busy:
        raise HTTPException(status.HTTP_409_CONFLICT, "This document is already being processed.")
    if document.status == DocumentStatus.PROCESSED or not document.extracted_text:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only failed documents with readable text can be retried.")
    return _process_document(request, db, access, document, auto_assign)


# --------------------------------------------------------------------------- re-assignment


@router.post("/projects/{project_id}/reassign")
def reassign_tasks(
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    result = assigner.reassign_project(db, access.project)
    db.commit()
    level = "warning" if result.unassigned else "success"
    return Response(status_code=200, headers=toast_headers(result.summary(), level, taskChanged=True))
