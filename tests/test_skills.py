"""Account-level rating history and the averages used when people join new projects."""

import json
import re

import pytest
from sqlalchemy import select

from app.models import Project, ProjectMember, SkillCategory, SkillRatingRecord, Task, User
from app.services.skills import account_averages, round_rating
from tests.conftest import login

HX = {"HX-Request": "true"}


def user_id(db, email):
    return db.scalar(select(User.id).where(User.email == email))


def category_id(db, name):
    return db.scalar(select(SkillCategory.id).where(SkillCategory.name == name))


def averages_by_name(db, email):
    uid = user_id(db, email)
    return {a.name: (a.average, a.count) for a in account_averages(db, [uid]).get(uid, [])}


@pytest.fixture
def new_project(db):
    """A second project managed by the demo manager, with nobody else on it yet."""
    project = Project(name="Mobile App")
    db.add(project)
    db.flush()
    db.add(ProjectMember(project_id=project.id, user_id=user_id(db, "manager@example.com")))
    db.commit()
    return project.id


@pytest.mark.parametrize(("value", "expected"), [(4.5, 5), (2.5, 3), (2.49, 2), (1.0, 1), (0.2, 1), (5.0, 5)])
def test_round_rating_half_up_within_range(value, expected):
    assert round_rating(value) == expected


def test_seeded_history_produces_per_category_averages(db):
    # Current project rated Aisha Backend 5; an earlier project rated her Backend 4 and DevOps 3.
    assert averages_by_name(db, "user1@example.com") == {"Backend": (4.5, 2), "DevOps": (3.0, 1)}
    assert averages_by_name(db, "user4@example.com") == {"QA": (2.5, 2)}


def test_rating_change_updates_the_projects_record_in_place(as_manager, db):
    member = db.scalar(select(ProjectMember).where(ProjectMember.user_id == user_id(db, "user4@example.com")))
    resp = as_manager.post(
        f"/projects/{member.project_id}/members/{member.id}",
        data={"skill_category_id": str(category_id(db, "QA")), "skill_rating": "5"}, headers=HX,
    )
    assert resp.status_code == 200
    # Still one record for this project, now 5; with the earlier 3 the average is 4.0.
    assert averages_by_name(db, "user4@example.com") == {"QA": (4.0, 2)}


def test_clearing_a_rating_withdraws_it_and_falls_back_to_the_rest_of_the_history(as_manager, db):
    diego = user_id(db, "user4@example.com")
    member = db.scalar(select(ProjectMember).where(ProjectMember.user_id == diego))
    resp = as_manager.post(
        f"/projects/{member.project_id}/members/{member.id}",
        data={"skill_category_id": str(category_id(db, "QA")), "skill_rating": ""}, headers=HX,
    )
    assert resp.status_code == 200
    assert "using account average 3★" in json.loads(resp.headers["HX-Trigger"])["showToast"]["message"]
    # This project's 2★ is withdrawn; the earlier project's 3★ is what remains.
    assert averages_by_name(db, "user4@example.com") == {"QA": (3.0, 1)}
    k = as_manager.get(f"/api/projects/{member.project_id}/analytics").json()["kpis"]
    assert k["match_rate"] == 100.0  # Diego now counts as 3★ on the 3★ regression task


def test_clearing_is_refused_without_other_history(as_manager, db):
    chen = user_id(db, "user3@example.com")
    member = db.scalar(select(ProjectMember).where(ProjectMember.user_id == chen))
    resp = as_manager.post(
        f"/projects/{member.project_id}/members/{member.id}",
        data={"skill_category_id": str(category_id(db, "UI/UX")), "skill_rating": ""}, headers=HX,
    )
    assert resp.status_code == 422
    db.expire_all()
    assert db.get(ProjectMember, member.id).skill_rating == 4
    assert averages_by_name(db, "user3@example.com") == {"UI/UX": (4.0, 1)}


def test_category_change_moves_the_projects_rating(as_manager, db):
    member = db.scalar(select(ProjectMember).where(ProjectMember.user_id == user_id(db, "user3@example.com")))
    as_manager.post(
        f"/projects/{member.project_id}/members/{member.id}",
        data={"skill_category_id": str(category_id(db, "Frontend")), "skill_rating": "4"}, headers=HX,
    )
    assert averages_by_name(db, "user3@example.com") == {"Frontend": (4.0, 1)}


def test_history_survives_removal_and_project_deletion(as_admin, db):
    pid = db.scalar(select(Project.id))
    member = db.scalar(select(ProjectMember).where(ProjectMember.user_id == user_id(db, "user1@example.com")))
    assert as_admin.delete(f"/projects/{pid}/members/{member.id}", headers=HX).status_code == 200
    assert averages_by_name(db, "user1@example.com")["Backend"] == (4.5, 2)

    as_admin.post(f"/projects/{pid}/delete", follow_redirects=False)
    db.expire_all()
    records = db.scalars(select(SkillRatingRecord)).all()
    assert records and all(r.project_id is None for r in records)
    assert averages_by_name(db, "user1@example.com")["Backend"] == (4.5, 2)


def test_joining_without_rating_leaves_project_rating_empty_and_history_untouched(as_manager, db, new_project):
    resp = as_manager.post(
        f"/projects/{new_project}/members",
        data={"email": "user1@example.com", "skill_category_id": str(category_id(db, "Backend")), "skill_rating": ""},
        headers=HX,
    )
    assert resp.status_code == 200, resp.text
    assert "using their 4.5★ account average" in json.loads(resp.headers["HX-Trigger"])["showToast"]["message"]
    member = db.scalar(select(ProjectMember).where(
        ProjectMember.project_id == new_project, ProjectMember.user_id == user_id(db, "user1@example.com")))
    assert member.skill_rating is None
    # No self-reinforcing record: the average is unchanged until this project really rates her.
    assert averages_by_name(db, "user1@example.com")["Backend"] == (4.5, 2)


def test_auto_assign_matches_unrated_member_on_account_average(as_manager, db, new_project):
    backend = category_id(db, "Backend")
    as_manager.post(f"/projects/{new_project}/members",
                    data={"email": "user1@example.com", "skill_category_id": str(backend), "skill_rating": ""}, headers=HX)
    resp = as_manager.post(
        f"/projects/{new_project}/tasks",
        data={"title": "Card tokenisation service", "category_id": str(backend), "complexity_rating": "5",
              "estimated_hours": "16", "assignee_id": "auto", "status": "todo"},
        headers=HX,
    )
    assert resp.status_code == 200
    task = db.scalar(select(Task).where(Task.title == "Card tokenisation service"))
    assert task.assignee_id == user_id(db, "user1@example.com")
    # 4.5 average rounds to 5★, so the 5★ task counts as a match, flagged as account-based.
    assert "account average 4.5★" in resp.text and "exceeds" not in resp.text

    summary = json.loads(as_manager.post(f"/projects/{new_project}/reassign", headers=HX).headers["HX-Trigger"])
    assert "1 matched on account averages" in summary["showToast"]["message"]

    data = as_manager.get(f"/api/projects/{new_project}/analytics").json()
    aisha = next(m for m in data["workload"]["members"] if m["name"] == "Aisha Rahman")
    assert (aisha["rating"], aisha["rating_source"]) == (5, "account")
    assert data["kpis"]["match_rate"] == 100.0


def test_member_without_rating_or_history_is_not_a_candidate(db):
    from app.services.assigner import project_candidates

    pid = db.scalar(select(Project.id))
    chen = user_id(db, "user3@example.com")
    member = db.scalar(select(ProjectMember).where(ProjectMember.user_id == chen))
    member.skill_rating = None
    db.execute(SkillRatingRecord.__table__.delete().where(SkillRatingRecord.user_id == chen))
    db.flush()
    assert chen not in {c.user_id for c in project_candidates(db, pid)}


def test_explicit_rating_wins_and_is_recorded(as_manager, db, new_project):
    as_manager.post(
        f"/projects/{new_project}/members",
        data={"email": "user4@example.com", "skill_category_id": str(category_id(db, "QA")), "skill_rating": "4"},
        headers=HX,
    )
    assert averages_by_name(db, "user4@example.com") == {"QA": (3.0, 3)}


def test_rating_required_when_there_is_no_history(as_manager, db, new_project):
    resp = as_manager.post(
        f"/projects/{new_project}/members",
        data={"email": "user3@example.com", "skill_category_id": str(category_id(db, "QA")), "skill_rating": ""},
        headers=HX,
    )
    assert resp.status_code == 422 and "no QA rating history" in resp.text


def test_suggest_defaults_to_account_average(as_manager, db, new_project):
    resp = as_manager.get(
        f"/projects/{new_project}/members/suggest",
        params={"email": "USER1@example.com", "skill_category_id": category_id(db, "Backend"), "skill_rating": "2"},
        headers=HX,
    )
    assert resp.status_code == 200
    assert "Aisha Rahman" in resp.text and "4.5★" in resp.text and "3.0★" in resp.text
    select_html = re.search(r'<select[^>]*id="wm-rating"[^>]*hx-swap-oob="true".*?</select>', resp.text, re.S).group(0)
    assert re.search(r'<option value=""\s+selected>Account avg 4.5★ \(★★★★★\)</option>', select_html)


def test_suggest_keeps_manual_rating_without_history_and_flags_problems(as_manager, db, new_project):
    no_history = as_manager.get(
        f"/projects/{new_project}/members/suggest",
        params={"email": "user3@example.com", "skill_category_id": category_id(db, "QA"), "skill_rating": "2"},
    )
    assert "No history in this category" in no_history.text
    assert re.search(r'<option value="2"\s+selected>', no_history.text)

    manager = as_manager.get(f"/projects/{new_project}/members/suggest", params={"email": "admin@example.com"})
    assert "admin account" in manager.text

    unknown = as_manager.get(f"/projects/{new_project}/members/suggest", params={"email": "nobody@example.com"})
    assert "New account" in unknown.text


def test_suggest_is_manager_only(client, db):
    login(client, "user1@example.com", "user123")
    pid = db.scalar(select(Project.id))
    assert client.get(f"/projects/{pid}/members/suggest", params={"email": "user2@example.com"}, headers=HX).status_code == 403


def test_averages_shown_on_team_tab_and_people_page(as_admin, db):
    pid = db.scalar(select(Project.id))
    team = as_admin.get(f"/projects/{pid}/members", headers=HX).text
    assert "Account avg" in team and "4.5★" in team
    people = as_admin.get("/admin/people").text
    assert "Account averages" in people and "2.5★" in people
