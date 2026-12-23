from sqlalchemy import select

from app.models import AssignmentSource, Project, ProjectMember, Role, SkillCategory, Task, TaskStatus, User
from app.services.assigner import Candidate, assign_tasks, choose_assignee, reassign_project

BACKEND, FRONTEND = 1, 2


def cand(uid, rating, category=BACKEND):
    return Candidate(user_id=uid, name=f"u{uid}", category_id=category, rating=rating)


def test_prefers_qualified_member_with_lowest_workload():
    pool = [cand(1, 4), cand(2, 5), cand(3, 3)]
    chosen = choose_assignee(BACKEND, 3, pool, {1: 30, 2: 10, 3: 20})
    assert chosen.user_id == 2


def test_never_picks_underqualified_when_someone_qualifies():
    pool = [cand(1, 2), cand(2, 4)]
    chosen = choose_assignee(BACKEND, 3, pool, {1: 0, 2: 80})
    assert chosen.user_id == 2


def test_falls_back_to_highest_rated_when_nobody_qualifies():
    pool = [cand(1, 2), cand(2, 3), cand(3, 1)]
    chosen = choose_assignee(BACKEND, 5, pool, {})
    assert chosen.user_id == 2


def test_tie_on_workload_goes_to_smallest_rating_surplus():
    pool = [cand(1, 5), cand(2, 3)]
    chosen = choose_assignee(BACKEND, 3, pool, {1: 8, 2: 8})
    assert chosen.user_id == 2


def test_only_matching_category_is_considered():
    pool = [cand(1, 5, category=FRONTEND)]
    assert choose_assignee(BACKEND, 1, pool, {}) is None
    assert choose_assignee(None, 1, pool, {}) is None


def _project(db):
    return db.scalar(select(Project))


def _category(db, name):
    return db.scalar(select(SkillCategory).where(SkillCategory.name == name))


def test_assign_tasks_balances_workload_between_members(db):
    project = _project(db)
    backend = _category(db, "Backend")
    newcomer = User(email="new@example.com", full_name="New Backend", password_hash="x", role=Role.USER)
    db.add(newcomer)
    db.flush()
    db.add(ProjectMember(project_id=project.id, user_id=newcomer.id, skill_category_id=backend.id, skill_rating=4))
    tasks = [
        Task(project_id=project.id, title=f"API {i}", category_id=backend.id, complexity_rating=3,
             estimated_hours=10, status=TaskStatus.TODO)
        for i in range(3)
    ]
    db.add_all(tasks)
    db.flush()

    result = assign_tasks(db, project, tasks)

    assert result.assigned == 3 and result.unassigned == 0
    # Aisha already holds 40 open hours, so the newcomer (0h) takes all three 10h tasks.
    assert {t.assignee_id for t in tasks} == {newcomer.id}
    assert all(t.assignment_source == AssignmentSource.AUTO for t in tasks)


def test_assign_counts_stretch_and_unassigned(db):
    project = _project(db)
    qa, devops = _category(db, "QA"), _category(db, "DevOps")
    hard_qa = Task(project_id=project.id, title="Perf testing", category_id=qa.id, complexity_rating=5,
                   estimated_hours=6, status=TaskStatus.TODO)
    infra = Task(project_id=project.id, title="Terraform", category_id=devops.id, complexity_rating=2,
                 estimated_hours=6, status=TaskStatus.TODO)
    db.add_all([hard_qa, infra])
    db.flush()

    result = assign_tasks(db, project, [hard_qa, infra])

    diego = db.scalar(select(User).where(User.email == "user4@example.com"))
    assert hard_qa.assignee_id == diego.id  # only QA member, rated 2 < 5: fallback rule
    assert infra.assignee_id is None  # nobody on the project does DevOps
    assert (result.assigned, result.stretch, result.unassigned) == (1, 1, 1)


def test_reassign_leaves_manual_overrides_and_in_progress_alone(db):
    project = _project(db)
    tasks = {t.title: t for t in db.scalars(select(Task))}
    checkout = tasks["Implement cart and checkout UI"]
    checkout.assignee_id = db.scalar(select(User.id).where(User.email == "user3@example.com"))
    checkout.assignment_source = AssignmentSource.MANUAL
    in_progress = tasks["Build product catalog REST API"]
    original_in_progress_assignee = in_progress.assignee_id
    db.flush()

    reassign_project(db, project)

    assert checkout.assignee_id == db.scalar(select(User.id).where(User.email == "user3@example.com"))
    assert checkout.assignment_source == AssignmentSource.MANUAL
    assert in_progress.assignee_id == original_in_progress_assignee
