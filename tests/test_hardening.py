"""Regression tests for the audit fixes: session secret, HTMX errors, former assignees, team
time zone, AI time budget, BRD processing state, login throttle, category deletion."""

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app import config
from app.auth import LoginThrottle
from app.models import Document, DocumentStatus, Project, ProjectMember, SkillCategory, SkillRatingRecord, Task, User, utcnow
from app.services.groq_service import GroqServiceError, GenerationResult, generate_tasks_from_brd
from app.schemas import GeneratedTask
from tests.test_services import CATEGORIES, FakeGroq, task as fake_task

HX = {"HX-Request": "true"}


# --------------------------------------------------------------------------- 1. session secret


@pytest.mark.parametrize("key", [None, "", "change-me-to-a-long-random-string", "short"])
def test_weak_secret_is_replaced_by_a_random_key_outside_production(key):
    settings = config.Settings(secret_key=key, environment="development")
    secret = config.session_secret(settings)
    assert secret not in config.PLACEHOLDER_SECRETS and len(secret) >= 32
    assert config.session_secret(settings) != secret  # random each time, never a known value


@pytest.mark.parametrize("key", [None, "change-me-to-a-long-random-string", "x" * 31])
def test_weak_secret_stops_a_production_start(key):
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        config.session_secret(config.Settings(secret_key=key, environment="production"))


def test_strong_secret_is_used_as_is():
    key = "k" * 40
    assert config.session_secret(config.Settings(secret_key=key, environment="production")) == key


# --------------------------------------------------------------------------- 2. HTMX errors


def test_htmx_errors_never_swap_into_the_page(as_manager, db):
    task = db.scalar(select(Task).where(Task.title == "Build product catalog REST API"))
    resp = as_manager.post(f"/tasks/{task.id}/comments", data={"content": "   "}, headers=HX)
    assert resp.status_code == 422
    assert resp.headers["HX-Reswap"] == "none"
    toast = json.loads(resp.headers["HX-Trigger"])["showToast"]
    assert toast["level"] == "danger" and "at least 1 character" in toast["message"]


def test_form_validation_422_still_swaps(as_manager, db):
    resp = as_manager.post(f"/projects/{db.scalar(select(Project.id))}/tasks", data={"title": "x"}, headers=HX)
    assert resp.status_code == 422 and "HX-Reswap" not in resp.headers


# --------------------------------------------------------------------------- 3. former assignees


def test_editing_a_task_keeps_an_assignee_who_left(as_manager, db):
    pid = db.scalar(select(Project.id))
    task = db.scalar(select(Task).where(Task.title == "Design responsive checkout wireframes"))  # done, Chen
    chen = task.assignee_id
    member = db.scalar(select(ProjectMember).where(ProjectMember.user_id == chen))
    assert as_manager.delete(f"/projects/{pid}/members/{member.id}", headers=HX).status_code == 200

    form = as_manager.get(f"/tasks/{task.id}/edit", headers=HX).text
    assert "no longer active on this project" in form
    assert f'value="{chen}" selected' in form

    resp = as_manager.post(
        f"/tasks/{task.id}",
        data={"title": "Design responsive checkout wireframes (v2)", "description": "", "category_id": str(task.category_id),
              "complexity_rating": "3", "estimated_hours": "10", "due_date": "", "assignee_id": str(chen), "status": "done"},
        headers=HX,
    )
    assert resp.status_code == 200
    db.expire_all()
    assert db.get(Task, task.id).assignee_id == chen


def test_a_new_assignee_must_still_be_an_active_member(as_manager, db):
    task = db.scalar(select(Task).where(Task.title == "Set up CI/CD pipeline with staging deploys"))
    outsider = User(email="out@example.com", full_name="Out Sider", password_hash="x")
    db.add(outsider)
    db.commit()
    resp = as_manager.post(
        f"/tasks/{task.id}",
        data={"title": task.title, "category_id": str(task.category_id), "complexity_rating": "3",
              "estimated_hours": "8", "assignee_id": str(outsider.id), "status": "todo"},
        headers=HX,
    )
    assert resp.status_code == 422 and "active member" in resp.text


# --------------------------------------------------------------------------- 4. team time zone


def test_today_follows_app_timezone(monkeypatch):
    from app.models import today

    # 25 hours apart, so these two zones are never on the same date.
    monkeypatch.setattr(config.settings, "app_timezone", "Pacific/Kiritimati")
    east = today()
    monkeypatch.setattr(config.settings, "app_timezone", "Pacific/Pago_Pago")
    west = today()
    assert east - west >= timedelta(days=1)


def test_unknown_timezone_is_rejected_at_startup():
    with pytest.raises(ValueError, match="Unknown time zone"):
        config.Settings(app_timezone="Mars/Olympus_Mons")


# --------------------------------------------------------------------------- 6/7. AI time budget


class SteppingClock:
    def __init__(self, step):
        self.now, self.step = 0.0, step

    def __call__(self):
        self.now += self.step
        return self.now


def test_generation_stops_at_the_time_budget(monkeypatch):
    monkeypatch.setattr(config.settings, "groq_total_seconds", 100.0)
    fake = FakeGroq(*[{"tasks": [fake_task(category_name="Nope")]}] * 3)
    with pytest.raises(GroqServiceError, match="time limit"):
        # Each clock read advances 60 s: the budget is gone before a second call can start.
        generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake, clock=SteppingClock(60))
    assert len(fake.calls) == 1
    assert fake.calls[0]["timeout"] <= 100


def test_transient_errors_are_retried_within_the_budget():
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    import groq

    fake = FakeGroq(groq.APIConnectionError(request=request), {"tasks": [fake_task()]})
    result = generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake)
    assert result.attempts == 2 and len(result.tasks) == 1


def test_retired_model_gets_a_clear_message():
    import groq

    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    gone = groq.NotFoundError("model_not_found", response=httpx.Response(404, request=request), body=None)
    fake = FakeGroq(gone)
    with pytest.raises(GroqServiceError, match="Set GROQ_MODEL"):
        generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake)
    assert len(fake.calls) == 1


def test_reply_cut_off_at_token_cap_fails_fast():
    fake = FakeGroq(('{"tasks": [{"title": "Build lo', "length"), {"tasks": [fake_task()]})
    with pytest.raises(GroqServiceError, match="more tasks than fit"):
        generate_tasks_from_brd("BRD", CATEGORIES, project_name="P", client=fake)
    assert len(fake.calls) == 1  # no pointless retries with the same cap


# --------------------------------------------------------------------------- 6. BRD processing state


BRD = b"Customers want a wishlist so they can save products and buy them later."


def _upload(client, pid, name="wishlist.txt", body=BRD):
    return client.post(f"/projects/{pid}/documents", files={"file": (name, body, "text/plain")},
                       data={"auto_assign": "true"}, headers=HX)


def test_document_is_committed_as_processing_before_the_ai_call(as_manager, db, monkeypatch):
    from app.database import SessionLocal

    seen = {}

    def fake_generate(text, categories, **kwargs):
        with SessionLocal() as other:  # a separate connection sees only committed data
            doc = other.scalar(select(Document))
            seen["status"] = doc.status if doc else None
        return GenerationResult(tasks=[GeneratedTask(title="Wishlist API", category_name="Backend",
                                                     complexity_rating=3, estimated_hours=8,
                                                     suggested_days_to_complete=5)], attempts=1)

    monkeypatch.setattr("app.routers.projects.generate_tasks_from_brd", fake_generate)
    assert _upload(as_manager, db.scalar(select(Project.id))).status_code == 200
    assert seen["status"] == DocumentStatus.PROCESSING
    db.expire_all()
    assert db.scalar(select(Document)).status == DocumentStatus.PROCESSED


def test_same_file_is_refused_while_it_is_still_processing(as_manager, db):
    pid = db.scalar(select(Project.id))
    doc = Document(project_id=pid, original_filename="wishlist.txt", size_bytes=len(BRD), extracted_text="x")
    doc.start_processing()
    db.add(doc)
    db.commit()
    resp = _upload(as_manager, pid)
    assert resp.status_code == 409 and resp.headers["HX-Reswap"] == "none"
    assert db.scalar(select(Document.id).where(Document.id != doc.id)) is None  # nothing new stored


def test_interrupted_processing_can_be_retried(as_manager, db, monkeypatch):
    pid = db.scalar(select(Project.id))
    doc = Document(project_id=pid, original_filename="spec.txt", size_bytes=10, extracted_text="A long enough spec.")
    doc.start_processing()
    doc.processing_started_at = utcnow() - timedelta(hours=1)  # the worker died mid-call
    db.add(doc)
    db.commit()
    assert not doc.is_busy
    html = as_manager.get(f"/projects/{pid}/documents", headers=HX).text
    assert "Interrupted before it finished" in html and "/retry" in html

    monkeypatch.setattr("app.routers.projects.generate_tasks_from_brd",
                        lambda *a, **k: GenerationResult(tasks=[], attempts=1))
    resp = as_manager.post(f"/projects/{pid}/documents/{doc.id}/retry", headers=HX)
    assert resp.status_code == 200
    db.expire_all()
    assert db.get(Document, doc.id).status == DocumentStatus.PROCESSED


# --------------------------------------------------------------------------- 8. login throttle


def test_password_spraying_from_one_ip_is_blocked():
    throttle = LoginThrottle(max_per_account=10, max_per_ip=50, window_seconds=900)
    for i in range(50):
        throttle.record_failure("1.2.3.4", f"user{i}@example.com")
    assert throttle.is_blocked("1.2.3.4", "fresh@example.com")
    assert not throttle.is_blocked("5.6.7.8", "fresh@example.com")


def test_successful_login_does_not_reset_the_per_ip_count():
    throttle = LoginThrottle(max_per_account=10, max_per_ip=3, window_seconds=900)
    for email in ("a@x.io", "b@x.io", "c@x.io"):
        throttle.record_failure("1.2.3.4", email)
    throttle.reset("1.2.3.4", "a@x.io")
    assert throttle.is_blocked("1.2.3.4", "d@x.io")


def test_expired_entries_are_pruned():
    clock = SteppingClock(0)
    throttle = LoginThrottle(max_per_account=10, max_per_ip=10**9, window_seconds=10, clock=clock)
    throttle.PRUNE_ABOVE_KEYS = 100
    for i in range(200):
        throttle.record_failure(f"10.0.{i // 250}.{i % 250}", f"u{i}@x.io")
    clock.now += 3600  # all of those are long expired
    throttle.record_failure("9.9.9.9", "late@x.io")
    assert len(throttle._failures) == 2  # only the fresh account + IP keys remain


def test_login_endpoint_blocks_spraying(client):
    from app.config import settings
    from tests.conftest import csrf_from

    token = csrf_from(client.get("/login").text)
    for i in range(settings.login_max_attempts_per_ip):
        client.post("/login", data={"email": f"guess{i}@example.com", "password": "Winter2026!", "csrf_token": token})
    blocked = client.post("/login", data={"email": "admin@example.com", "password": "admin123", "csrf_token": token})
    assert blocked.status_code == 429


# --------------------------------------------------------------------------- 9. category deletion


def test_category_with_only_rating_history_cannot_be_deleted(as_admin, db):
    data = SkillCategory(name="Mobile", color="#6a4ce2")
    db.add(data)
    db.flush()
    worker = db.scalar(select(User).where(User.email == "user2@example.com"))
    db.add(SkillRatingRecord(user_id=worker.id, skill_category_id=data.id, project_id=None, rating=4))
    db.commit()
    resp = as_admin.delete(f"/settings/categories/{data.id}", headers=HX)
    assert resp.status_code == 409 and "rating history" in json.loads(resp.headers["HX-Trigger"])["showToast"]["message"]
    assert db.scalar(select(SkillRatingRecord.id).where(SkillRatingRecord.skill_category_id == data.id))
