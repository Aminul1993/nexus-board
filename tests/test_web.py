"""End-to-end HTTP tests: auth, RBAC, CSRF, Kanban, comments, analytics, admin, BRD upload."""

import json

from sqlalchemy import select

from app.models import Document, Project, Task, TaskComment, TaskStatus, User
from app.schemas import GeneratedTask
from app.services.groq_service import GenerationResult, GroqServiceError
from tests.conftest import csrf_from, login

HX = {"HX-Request": "true"}


def task_by_title(db, title) -> Task:
    return db.scalar(select(Task).where(Task.title == title))


def project_id(db) -> int:
    return db.scalar(select(Project.id))


# --------------------------------------------------------------------------- auth


def test_anonymous_is_redirected_to_login_with_next(client):
    resp = client.get("/projects/1", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?next=/projects/1"


def test_anonymous_htmx_gets_hx_redirect(client):
    resp = client.get("/projects/1/board", headers=HX, follow_redirects=False)
    assert resp.status_code == 401
    assert resp.headers["HX-Redirect"] == "/login"


def test_login_rejects_bad_password_and_open_redirect(client):
    token = csrf_from(client.get("/login").text)
    bad = client.post("/login", data={"email": "admin@example.com", "password": "nope", "csrf_token": token})
    assert bad.status_code == 400 and "Incorrect email or password" in bad.text

    ok = client.post(
        "/login",
        data={"email": "ADMIN@example.com", "password": "admin123", "csrf_token": token, "next": "//evil.example"},
        follow_redirects=False,
    )
    assert ok.status_code == 303 and ok.headers["location"] == "/dashboard"


def test_login_is_throttled_after_repeated_failures(client):
    token = csrf_from(client.get("/login").text)
    for _ in range(10):
        client.post("/login", data={"email": "admin@example.com", "password": "x", "csrf_token": token})
    blocked = client.post("/login", data={"email": "admin@example.com", "password": "admin123", "csrf_token": token})
    assert blocked.status_code == 429


def test_post_without_csrf_token_is_rejected(as_manager, db):
    as_manager.headers.pop("X-CSRF-Token")
    resp = as_manager.post(f"/projects/{project_id(db)}/reassign", headers=HX)
    assert resp.status_code == 403


def test_deactivated_user_loses_session(as_user1, db):
    user = db.scalar(select(User).where(User.email == "user1@example.com"))
    user.is_active = False
    db.commit()
    assert as_user1.get("/dashboard", follow_redirects=False).status_code == 303


# --------------------------------------------------------------------------- RBAC


def test_settings_is_admin_only(client):
    login(client, "manager@example.com", "manager123")
    resp = client.get("/settings", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/dashboard"
    assert "Admins only" in client.get("/dashboard").text  # flashed message


def test_manager_cannot_open_unassigned_project(as_admin, client, db):
    other = Project(name="Secret project")
    db.add(other)
    db.commit()
    login(client, "manager@example.com", "manager123")
    assert client.get(f"/projects/{other.id}", headers=HX).status_code == 403
    assert client.get(f"/api/projects/{other.id}/analytics").status_code == 403


def test_workforce_sees_only_own_tasks(as_user1, db):
    pid = project_id(db)
    board = as_user1.get(f"/projects/{pid}/board?filter=all").text
    assert "Build product catalog REST API" in board  # Aisha's
    assert "Implement cart and checkout UI" not in board  # Ben's
    other = task_by_title(db, "Implement cart and checkout UI")
    assert as_user1.get(f"/tasks/{other.id}/modal", headers=HX).status_code == 403
    assert as_user1.get(f"/api/projects/{pid}/analytics").status_code == 403


def test_workforce_can_move_own_task_but_not_others(as_user1, db):
    own = task_by_title(db, "Integrate payment gateway (cards and wallets)")
    resp = as_user1.patch(f"/tasks/{own.id}/status", data={"status": "in_progress", "source": "board"}, headers=HX)
    assert resp.status_code == 200
    assert f'id="task-{own.id}"' in resp.text
    triggers = json.loads(resp.headers["HX-Trigger"])
    assert triggers["analyticsRefresh"] is True
    db.refresh(own)
    assert own.status == TaskStatus.IN_PROGRESS

    other = task_by_title(db, "Implement cart and checkout UI")
    denied = as_user1.patch(f"/tasks/{other.id}/status", data={"status": "done"}, headers=HX)
    assert denied.status_code == 403


def test_workforce_cannot_edit_or_delete_tasks(as_user1, db):
    own = task_by_title(db, "Build product catalog REST API")
    assert as_user1.get(f"/tasks/{own.id}/edit", headers=HX).status_code == 403
    assert as_user1.delete(f"/tasks/{own.id}", headers=HX).status_code == 403


def test_done_sets_completed_at_and_clears_overdue(as_manager, db):
    overdue = task_by_title(db, "Write regression suite for cart flows")
    assert overdue.due_state() == "overdue"
    as_manager.patch(f"/tasks/{overdue.id}/status", data={"status": "done", "source": "modal"}, headers=HX)
    db.refresh(overdue)
    assert overdue.status == TaskStatus.DONE and overdue.completed_at is not None
    assert overdue.due_state() == "done"


def test_board_overdue_filter(as_manager, db):
    html = as_manager.get(f"/projects/{project_id(db)}/board?filter=overdue").text
    assert "Write regression suite for cart flows" in html
    assert "Build product catalog REST API" not in html


# --------------------------------------------------------------------------- comments


def test_comment_appends_and_updates_counters(as_user4, db):
    task = task_by_title(db, "Write regression suite for cart flows")
    resp = as_user4.post(f"/tasks/{task.id}/comments", data={"content": "Fixtures received, back on track."}, headers=HX)
    assert resp.status_code == 200
    assert "Fixtures received" in resp.text
    assert f'id="comment-count-{task.id}" hx-swap-oob="true">3<' in resp.text
    assert db.query(TaskComment).filter_by(task_id=task.id).count() == 3


def test_workforce_cannot_comment_on_others_task(as_user4, db):
    task = task_by_title(db, "Build product catalog REST API")
    resp = as_user4.post(f"/tasks/{task.id}/comments", data={"content": "hi"}, headers=HX)
    assert resp.status_code == 403


def test_empty_comment_rejected(as_manager, db):
    task = task_by_title(db, "Build product catalog REST API")
    assert as_manager.post(f"/tasks/{task.id}/comments", data={"content": "   "}, headers=HX).status_code == 422


# --------------------------------------------------------------------------- tasks CRUD


def test_manager_creates_task_with_auto_assign(as_manager, db):
    pid = project_id(db)
    frontend_id = db.execute(select(Task.category_id).where(Task.title == "Implement cart and checkout UI")).scalar()
    resp = as_manager.post(
        f"/projects/{pid}/tasks",
        data={"title": "Build order history page", "description": "", "category_id": str(frontend_id),
              "complexity_rating": "2", "estimated_hours": "6", "due_date": "", "assignee_id": "auto", "status": "todo"},
        headers=HX,
    )
    assert resp.status_code == 200, resp.text
    task = task_by_title(db, "Build order history page")
    ben = db.scalar(select(User).where(User.email == "user2@example.com"))
    assert task.assignee_id == ben.id
    assert json.loads(resp.headers["HX-Trigger"])["taskChanged"] is True


def test_task_form_validation_rerenders_with_422(as_manager, db):
    resp = as_manager.post(
        f"/projects/{project_id(db)}/tasks",
        data={"title": "x", "complexity_rating": "9", "estimated_hours": "-1", "status": "todo"},
        headers=HX,
    )
    assert resp.status_code == 422
    assert "is-invalid" in resp.text


def test_manual_override_and_delete(as_manager, db):
    task = task_by_title(db, "Set up CI/CD pipeline with staging deploys")
    aisha = db.scalar(select(User).where(User.email == "user1@example.com"))
    resp = as_manager.post(
        f"/tasks/{task.id}",
        data={"title": task.title, "description": task.description, "category_id": str(task.category_id),
              "complexity_rating": "3", "estimated_hours": "8", "due_date": "2030-01-31",
              "assignee_id": str(aisha.id), "status": "todo"},
        headers=HX,
    )
    assert resp.status_code == 200
    db.refresh(task)
    assert task.assignee_id == aisha.id and task.assignment_source.value == "manual"
    assert str(task.due_date) == "2030-01-31"

    task_id = task.id
    gone = as_manager.delete(f"/tasks/{task_id}", headers=HX)
    assert gone.status_code == 200
    assert json.loads(gone.headers["HX-Trigger"])["closeModal"] is True
    db.expire_all()
    assert db.scalar(select(Task).where(Task.id == task_id)) is None


# --------------------------------------------------------------------------- analytics


def test_analytics_payload(as_manager, db):
    data = as_manager.get(f"/api/projects/{project_id(db)}/analytics").json()
    k = data["kpis"]
    assert k["task_count"] == 6 and k["total_hours"] == 90
    assert k["overdue_count"] == 1 and k["unassigned_count"] == 1
    # 5 assigned; only Diego (2 stars) on a 3-star task is below the required level.
    assert (k["matched_count"], k["assigned_count"], k["match_rate"]) == (4, 5, 80.0)
    w = data["workload"]
    assert len(w["labels"]) == len(w["todo"]) == len(w["in_progress"]) == len(w["done"]) == 4
    aisha = next(m for m in w["members"] if m["name"] == "Aisha Rahman")
    assert (aisha["todo_hours"], aisha["in_progress_hours"], aisha["rating"]) == (24, 16, 5)
    assert {c["name"] for c in data["categories"]} == {"Backend", "Frontend", "UI/UX", "QA", "DevOps"}


def test_reassign_returns_toast_and_trigger(as_manager, db):
    resp = as_manager.post(f"/projects/{project_id(db)}/reassign", headers=HX)
    assert resp.status_code == 200
    triggers = json.loads(resp.headers["HX-Trigger"])
    assert triggers["taskChanged"] is True
    assert "left unassigned" in triggers["showToast"]["message"]  # DevOps has no member


# --------------------------------------------------------------------------- workforce & admin


def test_manager_adds_new_workforce_member(as_manager, db):
    pid = project_id(db)
    qa_id = db.execute(select(Task.category_id).where(Task.title == "Write regression suite for cart flows")).scalar()
    form = {"email": "erin@example.com", "full_name": "Erin Shaw", "password": "longenough1",
            "skill_category_id": str(qa_id), "skill_rating": "4"}
    resp = as_manager.post(f"/projects/{pid}/members", data=form, headers=HX)
    assert resp.status_code == 200 and "Erin Shaw" in resp.text
    dup = as_manager.post(f"/projects/{pid}/members", data=form, headers=HX)
    assert dup.status_code == 422 and "already on this project" in dup.text
    mgr = as_manager.post(f"/projects/{pid}/members", data={**form, "email": "admin@example.com"}, headers=HX)
    assert mgr.status_code == 422 and "admin account" in mgr.text


def test_admin_category_lifecycle(as_admin):
    created = as_admin.post("/settings/categories", data={"name": "Data", "description": "ETL", "color": "#6a4ce2"}, headers=HX)
    assert created.status_code == 200 and "Data" in created.text
    dup = as_admin.post("/settings/categories", data={"name": "data", "color": "#6a4ce2"}, headers=HX)
    assert dup.status_code == 422
    in_use = as_admin.delete("/settings/categories/1", headers=HX)  # Backend has tasks
    assert in_use.status_code == 409


def test_admin_creates_manager_and_project(as_admin, db):
    resp = as_admin.post("/admin/managers", data={"email": "pm@example.com", "full_name": "Priya M", "password": "password1"}, headers=HX)
    assert resp.status_code == 200 and "Priya M" in resp.text
    pm = db.scalar(select(User).where(User.email == "pm@example.com"))
    created = as_admin.post(
        "/projects", data={"name": "Mobile App", "description": "", "deadline": "2031-06-30", "manager_ids": [str(pm.id)]},
        follow_redirects=False,
    )
    assert created.status_code == 303
    project = db.scalar(select(Project).where(Project.name == "Mobile App"))
    assert [m.user_id for m in project.members] == [pm.id]


# --------------------------------------------------------------------------- BRD upload


def test_brd_upload_creates_and_assigns_tasks(as_manager, db, monkeypatch):
    captured = {}

    def fake_generate(text, categories, **kwargs):
        captured["categories"] = categories
        captured["descriptions"] = kwargs.get("category_descriptions")
        return GenerationResult(
            tasks=[
                GeneratedTask(title="Wishlist API", description="Save items", category_name="Backend",
                              complexity_rating=3, estimated_hours=8, suggested_days_to_complete=5),
                GeneratedTask(title="Wishlist page", description="UI", category_name="Frontend",
                              complexity_rating=2, estimated_hours=6, suggested_days_to_complete=9),
            ],
            attempts=1,
        )

    monkeypatch.setattr("app.routers.projects.generate_tasks_from_brd", fake_generate)
    pid = project_id(db)
    brd = b"Customers want a wishlist so they can save products and buy them later."
    resp = as_manager.post(
        f"/projects/{pid}/documents", files={"file": ("wishlist.txt", brd, "text/plain")},
        data={"auto_assign": "true"}, headers=HX,
    )
    assert resp.status_code == 200, resp.text
    assert set(captured["categories"]) == {"Backend", "Frontend", "UI/UX", "QA", "DevOps"}
    assert captured["descriptions"]["UI/UX"] == "Research, wireframes, visual and interaction design"
    trig = json.loads(resp.headers["HX-Trigger"])
    assert trig["taskChanged"] is True and "Generated 2 tasks" in trig["showToast"]["message"]

    api = task_by_title(db, "Wishlist API")
    assert api.assignee.email == "user1@example.com" and api.due_date is not None
    assert api.document.original_filename == "wishlist.txt"


def test_brd_upload_failure_is_recorded_and_retryable(as_manager, db, monkeypatch):
    def failing(*args, **kwargs):
        raise GroqServiceError("Groq rate limit reached. Try again in a minute.")

    monkeypatch.setattr("app.routers.projects.generate_tasks_from_brd", failing)
    pid = project_id(db)
    resp = as_manager.post(
        f"/projects/{pid}/documents",
        files={"file": ("spec.txt", b"A long enough requirements document body.", "text/plain")},
        headers=HX,
    )
    assert resp.status_code == 200
    assert json.loads(resp.headers["HX-Trigger"])["showToast"]["level"] == "danger"
    doc = db.scalar(select(Document))
    assert doc.status.value == "failed" and doc.extracted_text
    assert "Retry" in resp.text


def test_brd_upload_rejects_bad_file_type(as_manager, db):
    resp = as_manager.post(
        f"/projects/{project_id(db)}/documents",
        files={"file": ("evil.exe", b"MZ....", "application/octet-stream")}, headers=HX,
    )
    assert resp.status_code == 200
    assert "Unsupported file type" in json.loads(resp.headers["HX-Trigger"])["showToast"]["message"]


def test_workforce_cannot_upload(as_user1, db):
    resp = as_user1.post(
        f"/projects/{project_id(db)}/documents",
        files={"file": ("x.txt", b"some requirements text here", "text/plain")}, headers=HX,
    )
    assert resp.status_code == 403


# --------------------------------------------------------------------------- pages render


def test_every_page_renders_for_each_role(client, db):
    pid = project_id(db)
    task = task_by_title(db, "Build product catalog REST API")
    for email, password, pages in [
        ("admin@example.com", "admin123", ["/dashboard", f"/projects/{pid}", "/settings", "/admin/people",
                                           f"/tasks/{task.id}/modal", f"/tasks/{task.id}/edit", f"/projects/{pid}/tasks/new"]),
        ("manager@example.com", "manager123", ["/dashboard", f"/projects/{pid}", f"/tasks/{task.id}/modal"]),
        ("user1@example.com", "user123", ["/dashboard", f"/projects/{pid}", f"/tasks/{task.id}/modal", "/dashboard/my-tasks"]),
    ]:
        client.cookies.clear()
        login(client, email, password)
        for page in pages:
            resp = client.get(page)
            assert resp.status_code == 200, f"{email} {page}: {resp.status_code}"
