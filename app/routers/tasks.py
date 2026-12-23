"""Task modal, create/edit/delete, Kanban status changes and threaded comments."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.auth import (
    ProjectAccess,
    TaskAccess,
    require_project_manager,
    require_task_access,
    require_task_manager,
)
from app.database import get_db
from app.models import AssignmentSource, Role, SkillCategory, Task, TaskComment, TaskStatus
from app.schemas import CommentForm, TaskForm, form_errors
from app.services import assigner
from app.services.board import active_categories, assignable_members, members_by_user, next_position
from app.templating import hx_trigger, render, toast_headers

router = APIRouter(tags=["tasks"])

AUTO = "auto"


# --------------------------------------------------------------------------- helpers


def _alignment(task: Task, members: dict) -> dict:
    """How the assignee's star rating compares with the task's required complexity."""
    if task.assignee_id is None:
        return {"state": "unassigned", "text": "Not assigned yet"}
    member = members.get(task.assignee_id)
    eff = member.effective if member else None
    if eff is None:
        return {"state": "unrated", "text": "Assignee has no star rating on this project"}
    rating, gap = eff.rating, eff.rating - task.complexity_rating
    note = f" (account average {eff.average:.1f}★, not yet rated on this project)" if eff.from_account else ""
    if gap > 0:
        text = f"Assignee exceeds the required level by {gap}★"
    elif gap == 0:
        text = "Assignee's rating matches the required level"
    else:
        return {"state": "stretch", "text": f"Stretch: assignee is {-gap}★ below the required level{note}", "rating": rating}
    return {"state": "matched", "text": text + note, "rating": rating}


def _load_task(db: Session, task_id: int) -> Task:
    return db.scalars(
        select(Task)
        .options(
            selectinload(Task.category),
            selectinload(Task.assignee),
            selectinload(Task.created_by),
            selectinload(Task.document),
            selectinload(Task.comments).selectinload(TaskComment.author),
        )
        .where(Task.id == task_id)
        .execution_options(populate_existing=True)
    ).one()


def _form_options(db: Session, project_id: int, task: Task | None = None) -> dict:
    categories = active_categories(db)
    if task is not None and task.category is not None and task.category not in categories:
        categories.append(task.category)  # keep a deactivated category selectable on old tasks
    assignable = assignable_members(db, project_id)
    # Keep an assignee who has since left the project (or been deactivated) selectable, so
    # editing the task does not silently drop who did the work.
    former = None
    if task is not None and task.assignee is not None and task.assignee_id not in {m.user_id for m in assignable}:
        former = task.assignee
    return {"categories": categories, "assignable": assignable, "former_assignee": former}


def _modal(
    request: Request,
    db: Session,
    access: ProjectAccess,
    task: Task,
    *,
    mode: str = "view",
    errors: dict | None = None,
    form: dict | None = None,
    status_code: int = 200,
    headers: dict | None = None,
):
    task = _load_task(db, task.id)
    members = members_by_user(db, task.project_id)
    ta = TaskAccess(task=task, access=access)
    context = {
        "task": task,
        "ta": ta,
        "access": access,
        "project": access.project,
        "members_by_user": members,
        "alignment": _alignment(task, members),
        "mode": mode,
        "errors": errors or {},
        "form": form or {},
    }
    if mode == "edit":
        context.update(_form_options(db, task.project_id, task))
    return render(request, "partials/task_modal.html", context, status_code=status_code, headers=headers)


def _parse_task_form(raw: dict) -> tuple[TaskForm | None, bool, dict]:
    """Validate the task form. Returns (data, auto_assign, errors)."""
    auto_assign = raw.get("assignee_id") == AUTO
    values = {**raw, "assignee_id": None if auto_assign else raw.get("assignee_id")}
    try:
        return TaskForm(**values), auto_assign, {}
    except ValidationError as exc:
        return None, auto_assign, form_errors(exc)


def _check_references(
    db: Session, project_id: int, data: TaskForm, current_assignee_id: int | None = None
) -> dict:
    errors = {}
    if data.category_id is not None and db.get(SkillCategory, data.category_id) is None:
        errors["category_id"] = "Unknown category."
    # A new assignee must be an active member; keeping the current one is always allowed.
    if data.assignee_id is not None and data.assignee_id != current_assignee_id:
        members = members_by_user(db, project_id)
        member = members.get(data.assignee_id)
        if member is None or member.user.role == Role.ADMIN or not member.user.is_active:
            errors["assignee_id"] = "Assignee must be an active member of this project."
    return errors


def _apply_assignment(db: Session, access: ProjectAccess, task: Task, data: TaskForm, auto: bool) -> str | None:
    if auto:
        result = assigner.assign_tasks(db, access.project, [task])
        return None if result.assigned else "No team member matches this category yet; left unassigned."
    if data.assignee_id != task.assignee_id or task.assignment_source is None:
        task.assignee_id = data.assignee_id
        task.assignment_source = AssignmentSource.MANUAL if data.assignee_id else None
    return None


def _task_form_raw(
    title: str, description: str, category_id: str, complexity_rating: str, estimated_hours: str,
    due_date: str, assignee_id: str, status_value: str,
) -> dict:
    return {
        "title": title, "description": description, "category_id": category_id,
        "complexity_rating": complexity_rating, "estimated_hours": estimated_hours,
        "due_date": due_date, "assignee_id": assignee_id, "status": status_value,
    }


# --------------------------------------------------------------------------- create


@router.get("/projects/{project_id}/tasks/new")
def new_task_form(
    request: Request,
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    return render(
        request,
        "partials/task_form.html",
        {
            "project": access.project,
            "task": None,
            "errors": {},
            "form": {"complexity_rating": "3", "estimated_hours": "8", "assignee_id": AUTO, "status": "todo"},
            **_form_options(db, access.project.id),
        },
    )


@router.post("/projects/{project_id}/tasks")
def create_task(
    request: Request,
    title: str = Form(""),
    description: str = Form(""),
    category_id: str = Form(""),
    complexity_rating: str = Form(""),
    estimated_hours: str = Form(""),
    due_date: str = Form(""),
    assignee_id: str = Form(""),
    status_value: str = Form("todo", alias="status"),
    access: ProjectAccess = Depends(require_project_manager),
    db: Session = Depends(get_db),
):
    raw = _task_form_raw(title, description, category_id, complexity_rating, estimated_hours,
                         due_date, assignee_id, status_value)
    data, auto, errors = _parse_task_form(raw)
    if data is not None:
        errors = _check_references(db, access.project.id, data)
    if errors:
        return render(
            request,
            "partials/task_form.html",
            {"project": access.project, "task": None, "errors": errors, "form": raw,
             **_form_options(db, access.project.id)},
            status_code=422,
        )

    task = Task(
        project_id=access.project.id,
        title=data.title,
        description=data.description,
        category_id=data.category_id,
        complexity_rating=data.complexity_rating,
        estimated_hours=data.estimated_hours,
        due_date=data.due_date,
        position=next_position(db, access.project.id, data.status),
        created_by_id=access.user.id,
    )
    task.set_status(data.status)  # also stamps completed_at when created as Done
    db.add(task)
    db.flush()
    note = _apply_assignment(db, access, task, data, auto)
    db.commit()
    message = f"Task “{task.title}” created." + (f" {note}" if note else "")
    return _modal(
        request, db, access, task,
        headers=toast_headers(message, "warning" if note else "success", taskChanged=True),
    )


# --------------------------------------------------------------------------- view / edit / delete


@router.get("/tasks/{task_id}/modal")
def task_modal(request: Request, ta: TaskAccess = Depends(require_task_access), db: Session = Depends(get_db)):
    return _modal(request, db, ta.access, ta.task)


@router.get("/tasks/{task_id}/edit")
def edit_task_form(request: Request, ta: TaskAccess = Depends(require_task_manager), db: Session = Depends(get_db)):
    return _modal(request, db, ta.access, ta.task, mode="edit")


@router.post("/tasks/{task_id}")
def update_task(
    request: Request,
    title: str = Form(""),
    description: str = Form(""),
    category_id: str = Form(""),
    complexity_rating: str = Form(""),
    estimated_hours: str = Form(""),
    due_date: str = Form(""),
    assignee_id: str = Form(""),
    status_value: str = Form("todo", alias="status"),
    ta: TaskAccess = Depends(require_task_manager),
    db: Session = Depends(get_db),
):
    task, access = ta.task, ta.access
    raw = _task_form_raw(title, description, category_id, complexity_rating, estimated_hours,
                         due_date, assignee_id, status_value)
    data, auto, errors = _parse_task_form(raw)
    if data is not None:
        errors = _check_references(db, task.project_id, data, current_assignee_id=task.assignee_id)
    if errors:
        return _modal(request, db, access, task, mode="edit", errors=errors, form=raw, status_code=422)

    task.title = data.title
    task.description = data.description
    task.category_id = data.category_id
    task.complexity_rating = data.complexity_rating
    task.estimated_hours = data.estimated_hours
    task.due_date = data.due_date
    if data.status != task.status:
        task.set_status(data.status)
        task.position = next_position(db, task.project_id, data.status)
    db.flush()
    note = _apply_assignment(db, access, task, data, auto)
    db.commit()
    message = "Task updated." + (f" {note}" if note else "")
    return _modal(
        request, db, access, task,
        headers=toast_headers(message, "warning" if note else "success", taskChanged=True),
    )


@router.delete("/tasks/{task_id}")
def delete_task(ta: TaskAccess = Depends(require_task_manager), db: Session = Depends(get_db)):
    title = ta.task.title
    db.delete(ta.task)
    db.commit()
    return Response(
        status_code=200,
        headers=toast_headers(f"Task “{title}” deleted.", closeModal=True, taskChanged=True),
    )


# --------------------------------------------------------------------------- status (Kanban)


@router.patch("/tasks/{task_id}/status")
def update_status(
    request: Request,
    status_value: str = Form(..., alias="status"),
    order: str = Form(""),
    source: str = Form("board"),
    ta: TaskAccess = Depends(require_task_access),
    db: Session = Depends(get_db),
):
    if not ta.can_work_on:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only move tasks assigned to you.")
    try:
        new_status = TaskStatus(status_value)
    except ValueError:
        raise HTTPException(422, "Unknown status.") from None

    task = ta.task
    previous = task.status
    task.set_status(new_status)

    # Persist the column order the user dropped the card into.
    ids = [int(i) for i in order.split(",") if i.strip().isdigit()][:500]
    if ids:
        query = select(Task).where(Task.project_id == task.project_id, Task.id.in_(ids))
        if not ta.can_manage:
            query = query.where(Task.assignee_id == ta.access.user.id)
        siblings = {t.id: t for t in db.scalars(query)}
        for index, task_id in enumerate(ids, start=1):
            if task_id in siblings:
                siblings[task_id].position = index
    elif previous != new_status:
        task.position = next_position(db, task.project_id, new_status)
    db.commit()

    toast = None
    if previous != new_status:
        toast = {"message": f"“{task.title}” moved to {new_status.label}.", "level": "success"}

    if source == "modal":
        events = {"taskChanged": True}
        if toast:
            events["showToast"] = toast
        return _modal(request, db, ta.access, task, headers=hx_trigger(events))

    events = {"analyticsRefresh": True, "boardCountsChanged": True}
    if toast:
        events["showToast"] = toast
    return render(
        request,
        "partials/task_card.html",
        {"task": _load_task(db, task.id), "access": ta.access,
         "members_by_user": members_by_user(db, task.project_id)},
        headers=hx_trigger(events),
    )


# --------------------------------------------------------------------------- comments


def _comments(db: Session, task_id: int) -> list[TaskComment]:
    return list(
        db.scalars(
            select(TaskComment)
            .options(selectinload(TaskComment.author))
            .where(TaskComment.task_id == task_id)
            .order_by(TaskComment.created_at, TaskComment.id)
        ).all()
    )


@router.get("/tasks/{task_id}/comments")
def list_comments(request: Request, ta: TaskAccess = Depends(require_task_access), db: Session = Depends(get_db)):
    return render(
        request,
        "partials/comment_list.html",
        {"task": ta.task, "comments": _comments(db, ta.task.id), "current_user": ta.access.user},
    )


@router.post("/tasks/{task_id}/comments")
def add_comment(
    request: Request,
    content: str = Form(""),
    ta: TaskAccess = Depends(require_task_access),
    db: Session = Depends(get_db),
):
    if not ta.can_work_on:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only comment on your own tasks.")
    try:
        data = CommentForm(content=content)
    except ValidationError as exc:
        raise HTTPException(422, "; ".join(form_errors(exc).values())) from None

    comment = TaskComment(task_id=ta.task.id, user_id=ta.access.user.id, content=data.content)
    db.add(comment)
    db.commit()
    count = db.scalar(select(func.count(TaskComment.id)).where(TaskComment.task_id == ta.task.id)) or 0
    return render(
        request,
        "partials/comment_created.html",
        {"comment": comment, "task": ta.task, "count": count, "current_user": ta.access.user},
    )
