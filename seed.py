"""Apply migrations and load demo data.

    python seed.py            # migrate, then seed if the demo admin does not exist yet
    python seed.py --reset    # migrate, wipe ALL rows, then seed fresh demo data
"""

import argparse
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import hash_password
from app.database import Base, SessionLocal
from app.models import (
    AssignmentSource,
    Project,
    ProjectMember,
    Role,
    SkillCategory,
    SkillRatingRecord,
    Task,
    TaskComment,
    TaskStatus,
    User,
)
from app.models import today as current_day
from app.services.skills import record_rating

ROOT = Path(__file__).resolve().parent

DEFAULT_CATEGORIES = [
    ("Backend", "APIs, services, data models and integrations", "#f47230"),
    ("Frontend", "Web UI implementation and client-side logic", "#00b894"),
    ("UI/UX", "Research, wireframes, visual and interaction design", "#f2a600"),
    ("QA", "Test plans, automation and release verification", "#ee7fac"),
    ("DevOps", "CI/CD, infrastructure, monitoring and security", "#008a17"),
]

ADMIN = ("admin@example.com", "Alex Morgan", "admin123")
MANAGER = ("manager@example.com", "Maya Thompson", "manager123")
WORKFORCE = [
    # email, name, category, star rating
    ("user1@example.com", "Aisha Rahman", "Backend", 5),
    ("user2@example.com", "Ben Carter", "Frontend", 3),
    ("user3@example.com", "Chen Wei", "UI/UX", 4),
    ("user4@example.com", "Diego Alvarez", "QA", 2),
]
WORKFORCE_PASSWORD = "user123"
PAST_RATINGS = [
    # email, category, star rating given on an earlier project
    ("user1@example.com", "Backend", 4),
    ("user1@example.com", "DevOps", 3),
    ("user2@example.com", "Frontend", 4),
    ("user4@example.com", "QA", 3),
]


def run_migrations() -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    command.upgrade(cfg, "head")


def ensure_categories(db: Session) -> dict[str, SkillCategory]:
    existing = {c.name.lower(): c for c in db.scalars(select(SkillCategory))}
    for name, description, color in DEFAULT_CATEGORIES:
        if name.lower() not in existing:
            category = SkillCategory(name=name, description=description, color=color)
            db.add(category)
            existing[name.lower()] = category
    db.flush()
    return {c.name: c for c in existing.values()}


def wipe(db: Session) -> None:
    for table in reversed(Base.metadata.sorted_tables):
        db.execute(table.delete())
    db.commit()


def _at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour, 0), tzinfo=timezone.utc)


def seed_demo(db: Session, today: date | None = None) -> None:
    today = today or current_day()
    categories = ensure_categories(db)

    admin = User(email=ADMIN[0], full_name=ADMIN[1], password_hash=hash_password(ADMIN[2]), role=Role.ADMIN)
    manager = User(email=MANAGER[0], full_name=MANAGER[1], password_hash=hash_password(MANAGER[2]), role=Role.MANAGER)
    worker_hash = hash_password(WORKFORCE_PASSWORD)
    workers = {
        email: User(email=email, full_name=name, password_hash=worker_hash, role=Role.USER)
        for email, name, _, _ in WORKFORCE
    }
    db.add_all([admin, manager, *workers.values()])
    db.flush()

    project = Project(
        name="E-Commerce Platform Revamp",
        description=(
            "Rebuild the storefront on a modern stack: new product catalog API, redesigned "
            "checkout, payment integration and an automated release pipeline."
        ),
        deadline=today + timedelta(days=45),
        created_by_id=admin.id,
    )
    db.add(project)
    db.flush()

    db.add(ProjectMember(project_id=project.id, user_id=manager.id))
    for email, _, category, rating in WORKFORCE:
        member = ProjectMember(
            project_id=project.id,
            user_id=workers[email].id,
            skill_category_id=categories[category].id,
            skill_rating=rating,
        )
        db.add(member)
        db.flush()
        record_rating(db, member, manager.id)

    # Ratings from earlier projects that have since been archived (project_id is NULL), so the
    # account averages differ from the current project's ratings.
    for email, category, rating in PAST_RATINGS:
        db.add(SkillRatingRecord(user_id=workers[email].id, skill_category_id=categories[category].id,
                                 project_id=None, rating=rating, rated_by_id=manager.id))

    aisha, ben, chen, diego = (workers[w[0]] for w in WORKFORCE)
    specs = [
        # title, description, category, complexity, hours, status, due offset, assignee
        ("Build product catalog REST API",
         "List, detail and search endpoints for products with pagination, category filters and "
         "cache headers. Acceptance: p95 < 200 ms on the staging dataset.",
         "Backend", 4, 16, TaskStatus.IN_PROGRESS, 3, aisha),
        ("Implement cart and checkout UI",
         "Responsive cart drawer and three-step checkout (address, shipping, payment) wired to "
         "the checkout API, with inline validation and loading states.",
         "Frontend", 3, 20, TaskStatus.TODO, 7, ben),
        ("Design responsive checkout wireframes",
         "Mobile-first wireframes and a clickable prototype for the new checkout, reviewed with "
         "the product owner.",
         "UI/UX", 3, 10, TaskStatus.DONE, -2, chen),
        ("Integrate payment gateway (cards and wallets)",
         "Server-side payment intents, webhook handling with idempotency keys, and refunds. "
         "Acceptance: test-mode payments succeed end to end.",
         "Backend", 5, 24, TaskStatus.TODO, 10, aisha),
        ("Write regression suite for cart flows",
         "Automated end-to-end tests covering add/remove items, discount codes and stock "
         "limits, running in CI on every pull request.",
         "QA", 3, 12, TaskStatus.IN_PROGRESS, -1, diego),
        ("Set up CI/CD pipeline with staging deploys",
         "Build, test and deploy pipeline with automatic staging deploys on merge and manual "
         "promotion to production.",
         "DevOps", 3, 8, TaskStatus.TODO, 1, None),
    ]
    positions: dict[TaskStatus, int] = {}
    tasks = []
    for title, description, category, complexity, hours, status, due_offset, assignee in specs:
        positions[status] = positions.get(status, 0) + 1
        task = Task(
            project_id=project.id,
            title=title,
            description=description,
            category_id=categories[category].id,
            complexity_rating=complexity,
            estimated_hours=hours,
            due_date=today + timedelta(days=due_offset),
            position=positions[status],
            assignee_id=assignee.id if assignee else None,
            assignment_source=AssignmentSource.AUTO if assignee else None,
            created_by_id=manager.id,
            created_at=_at(today - timedelta(days=6), 9),
        )
        task.set_status(status)
        if status == TaskStatus.DONE:
            task.completed_at = _at(today - timedelta(days=3), 16)
        db.add(task)
        tasks.append(task)
    db.flush()

    catalog, _, wireframes, _, regression, _ = tasks
    comments = [
        (catalog, manager, "Please include filtering by category: the new storefront nav depends on it.", 3, 10),
        (catalog, aisha, "List and detail endpoints are merged. Filtering and search land tomorrow.", 1, 15),
        (wireframes, chen, "Final wireframes and prototype are shared with Ben for the checkout build.", 3, 11),
        (regression, diego, "Blocked on fixture data for discount codes. Can someone share a seed script?", 2, 14),
        (regression, manager, "Aisha will export fixtures today. This is now overdue, so let's close it out by Friday.", 1, 9),
    ]
    for task, author, content, days_ago, hour in comments:
        db.add(TaskComment(task_id=task.id, user_id=author.id, content=content,
                           created_at=_at(today - timedelta(days=days_ago), hour)))
    db.commit()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset", action="store_true", help="delete ALL existing rows before seeding")
    args = parser.parse_args()
    # Windows consoles/pipes may not be UTF-8; never crash on the star glyphs.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    print("Applying migrations...")
    run_migrations()

    with SessionLocal() as db:
        if args.reset:
            print("Wiping existing data…")
            wipe(db)
        if db.scalar(select(func.count(User.id)).where(User.email == ADMIN[0])):
            ensure_categories(db)
            db.commit()
            print("Demo data already present; nothing to do. Use --reset to start over.")
            return 0
        seed_demo(db)

    print("Seeded demo data:")
    print(f"  Admin     {ADMIN[0]} / {ADMIN[2]}")
    print(f"  Manager   {MANAGER[0]} / {MANAGER[2]}")
    for email, name, category, rating in WORKFORCE:
        print(f"  Workforce {email} / {WORKFORCE_PASSWORD}   {name}: {category}, {rating}/5 stars")
    return 0


if __name__ == "__main__":
    sys.exit(main())
