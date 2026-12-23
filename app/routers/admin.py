"""Admin-only: skill category settings and account management."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.auth import hash_password, require_admin
from app.database import get_db
from app.models import ProjectMember, Role, SkillCategory, SkillRatingRecord, Task, User
from app.schemas import AccountForm, CategoryForm, form_errors
from app.services.skills import account_averages
from app.templating import render, toast_headers

router = APIRouter(tags=["admin"], dependencies=[Depends(require_admin)])


# --------------------------------------------------------------------------- skill categories


def _counts(db: Session, column) -> dict[int, int]:
    return dict(db.execute(select(column, func.count()).group_by(column)).all())


def _category_rows(db: Session) -> list[dict]:
    """Each category with how much uses it. A category in use by tasks, team members or
    account rating history cannot be deleted (its history would go with it)."""
    tasks = _counts(db, Task.category_id)
    members = _counts(db, ProjectMember.skill_category_id)
    history = _counts(db, SkillRatingRecord.skill_category_id)
    categories = db.scalars(
        select(SkillCategory).order_by(SkillCategory.is_active.desc(), func.lower(SkillCategory.name))
    ).all()
    rows = []
    for c in categories:
        row = {
            "category": c,
            "task_count": tasks.get(c.id, 0),
            "member_count": members.get(c.id, 0),
            "history_count": history.get(c.id, 0),
        }
        row["in_use"] = bool(row["task_count"] or row["member_count"] or row["history_count"])
        rows.append(row)
    return rows


def _render_categories(
    request: Request,
    db: Session,
    *,
    errors: dict | None = None,
    form: dict | None = None,
    editing_id: int | None = None,
    edit_errors: dict | None = None,
    edit_form: dict | None = None,
    toast: str | None = None,
    status_code: int = 200,
):
    headers = toast_headers(toast) if toast else None
    return render(
        request,
        "partials/category_list.html",
        {
            "rows": _category_rows(db),
            "errors": errors or {},
            "form": form or {},
            "editing_id": editing_id,
            "edit_errors": edit_errors or {},
            "edit_form": edit_form or {},
        },
        status_code=status_code,
        headers=headers,
    )


def _name_taken(db: Session, name: str, exclude_id: int | None = None) -> bool:
    query = select(SkillCategory.id).where(func.lower(SkillCategory.name) == name.lower())
    if exclude_id is not None:
        query = query.where(SkillCategory.id != exclude_id)
    return db.scalar(query) is not None


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db)):
    return render(
        request,
        "settings.html",
        {"rows": _category_rows(db), "errors": {}, "form": {}, "editing_id": None},
    )


@router.post("/settings/categories")
def create_category(
    request: Request,
    name: str = Form(""),
    description: str = Form(""),
    color: str = Form("#64748b"),
    db: Session = Depends(get_db),
):
    raw = {"name": name, "description": description, "color": color}
    try:
        data = CategoryForm(**raw)
    except ValidationError as exc:
        return _render_categories(request, db, errors=form_errors(exc), form=raw, status_code=422)
    if _name_taken(db, data.name):
        return _render_categories(
            request, db, errors={"name": "A category with this name already exists."}, form=raw,
            status_code=422,
        )
    db.add(SkillCategory(**data.model_dump()))
    db.commit()
    return _render_categories(request, db, toast=f"Category “{data.name}” added.")


def _get_category(db: Session, category_id: int) -> SkillCategory:
    category = db.get(SkillCategory, category_id)
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found.")
    return category


@router.get("/settings/categories/{category_id}/edit")
def edit_category_form(request: Request, category_id: int, db: Session = Depends(get_db)):
    _get_category(db, category_id)
    return _render_categories(request, db, editing_id=category_id)


@router.get("/settings/categories")
def list_categories(request: Request, db: Session = Depends(get_db)):
    return _render_categories(request, db)


@router.post("/settings/categories/{category_id}")
def update_category(
    request: Request,
    category_id: int,
    name: str = Form(""),
    description: str = Form(""),
    color: str = Form("#64748b"),
    db: Session = Depends(get_db),
):
    category = _get_category(db, category_id)
    raw = {"name": name, "description": description, "color": color}
    try:
        data = CategoryForm(**raw)
    except ValidationError as exc:
        return _render_categories(
            request, db, editing_id=category_id, edit_errors=form_errors(exc), edit_form=raw,
            status_code=422,
        )
    if _name_taken(db, data.name, exclude_id=category_id):
        return _render_categories(
            request, db, editing_id=category_id,
            edit_errors={"name": "A category with this name already exists."}, edit_form=raw,
            status_code=422,
        )
    category.name, category.description, category.color = data.name, data.description, data.color
    db.commit()
    return _render_categories(request, db, toast=f"Category “{data.name}” updated.")


@router.post("/settings/categories/{category_id}/toggle")
def toggle_category(request: Request, category_id: int, db: Session = Depends(get_db)):
    category = _get_category(db, category_id)
    category.is_active = not category.is_active
    db.commit()
    state = "reactivated" if category.is_active else "deactivated"
    return _render_categories(request, db, toast=f"Category “{category.name}” {state}.")


@router.delete("/settings/categories/{category_id}")
def delete_category(request: Request, category_id: int, db: Session = Depends(get_db)):
    category = _get_category(db, category_id)
    if next(r for r in _category_rows(db) if r["category"].id == category_id)["in_use"]:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"“{category.name}” is used by tasks, team members or rating history. Deactivate it instead.",
        )
    name = category.name
    db.delete(category)
    db.commit()
    return _render_categories(request, db, toast=f"Category “{name}” deleted.")


# --------------------------------------------------------------------------- people


def _people_context(db: Session) -> dict:
    users = db.scalars(
        select(User)
        .options(selectinload(User.memberships).selectinload(ProjectMember.project))
        .order_by(User.role, func.lower(User.full_name))
    ).all()
    return {
        "managers": [u for u in users if u.role == Role.MANAGER],
        "users": users,
        "skill_profiles": account_averages(db, [u.id for u in users if u.role == Role.USER]),
    }


@router.get("/admin/people")
def people_page(request: Request, db: Session = Depends(get_db)):
    return render(request, "people.html", {**_people_context(db), "errors": {}, "form": {}})


@router.post("/admin/managers")
def create_manager(
    request: Request,
    email: str = Form(""),
    full_name: str = Form(""),
    password: str = Form(""),
    db: Session = Depends(get_db),
):
    raw = {"email": email, "full_name": full_name}
    try:
        data = AccountForm(email=email, full_name=full_name, password=password)
    except ValidationError as exc:
        return render(
            request,
            "partials/manager_section.html",
            {**_people_context(db), "errors": form_errors(exc), "form": raw},
            status_code=422,
        )
    if db.scalar(select(User.id).where(func.lower(User.email) == data.email)):
        return render(
            request,
            "partials/manager_section.html",
            {**_people_context(db), "errors": {"email": "An account with this email exists."}, "form": raw},
            status_code=422,
        )
    db.add(
        User(
            email=data.email,
            full_name=data.full_name,
            password_hash=hash_password(data.password),
            role=Role.MANAGER,
        )
    )
    db.commit()
    return render(
        request,
        "partials/manager_section.html",
        {**_people_context(db), "errors": {}, "form": {}},
        headers=toast_headers(f"Manager {data.full_name} created."),
    )


@router.post("/admin/users/{user_id}/toggle-active")
def toggle_user_active(
    request: Request,
    user_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found.")
    if user.id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You cannot deactivate your own account.")
    user.is_active = not user.is_active
    db.commit()
    return render(request, "partials/user_roster.html", _people_context(db))
