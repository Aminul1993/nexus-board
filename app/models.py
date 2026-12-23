"""ORM models.

Skill category and star rating live on ProjectMember rather than User, so the same person
can hold different roles on different projects, and a manager editing a rating only affects
the projects they manage.
"""

import enum
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    select,
    true,
)
from sqlalchemy.orm import Mapped, column_property, mapped_column, relationship

from app.config import settings
from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def today() -> date:
    """The current date in the team's time zone (APP_TIMEZONE), not the server's."""
    return datetime.now(ZoneInfo(settings.app_timezone)).date()


class Role(enum.StrEnum):
    ADMIN = "admin"
    MANAGER = "manager"
    USER = "user"

    @property
    def label(self) -> str:
        return {"admin": "Admin", "manager": "Manager", "user": "Workforce"}[self.value]


class TaskStatus(enum.StrEnum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"

    @property
    def label(self) -> str:
        return {"todo": "To Do", "in_progress": "In Progress", "done": "Done"}[self.value]


class AssignmentSource(enum.StrEnum):
    AUTO = "auto"
    MANUAL = "manual"


class DocumentStatus(enum.StrEnum):
    PROCESSING = "processing"  # saved before the AI call, so a repeat upload can see it
    PROCESSED = "processed"
    FAILED = "failed"


def _enum(enum_cls: type[enum.Enum], name: str) -> Enum:
    # Stored as VARCHAR + CHECK constraint: portable, and adding a value never needs ALTER TYPE.
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=20,
        values_callable=lambda members: [m.value for m in members],
        validate_strings=True,
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(120))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(_enum(Role, "user_role"), default=Role.USER, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    memberships: Mapped[list["ProjectMember"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    assigned_tasks: Mapped[list["Task"]] = relationship(
        back_populates="assignee", foreign_keys="Task.assignee_id"
    )
    comments: Mapped[list["TaskComment"]] = relationship(back_populates="author")
    skill_ratings: Mapped[list["SkillRatingRecord"]] = relationship(
        back_populates="user", foreign_keys="SkillRatingRecord.user_id", passive_deletes=True
    )

    @property
    def initials(self) -> str:
        parts = [p for p in self.full_name.split() if p]
        if not parts:
            return "?"
        if len(parts) == 1:
            return parts[0][:2].upper()
        return (parts[0][0] + parts[-1][0]).upper()



    def __repr__(self) -> str:
        return f"<User {self.id} {self.email} {self.role}>"


class SkillCategory(Base):
    __tablename__ = "skill_categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    description: Mapped[str] = mapped_column(String(255), default="", server_default="")
    color: Mapped[str] = mapped_column(String(7), default="#64748b", server_default="#64748b")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    tasks: Mapped[list["Task"]] = relationship(back_populates="category")
    members: Mapped[list["ProjectMember"]] = relationship(back_populates="skill_category")

    def __repr__(self) -> str:
        return f"<SkillCategory {self.name}>"


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    deadline: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])
    members: Mapped[list["ProjectMember"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    tasks: Mapped[list["Task"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    documents: Mapped[list["Document"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Document.created_at.desc()",
    )

    def days_to_deadline(self, as_of: date | None = None) -> int | None:
        if self.deadline is None:
            return None
        return (self.deadline - (as_of or today())).days


class ProjectMember(Base):
    __tablename__ = "project_members"
    __table_args__ = (
        UniqueConstraint("project_id", "user_id", name="uq_project_members_project_user"),
        CheckConstraint(
            "skill_rating IS NULL OR (skill_rating BETWEEN 1 AND 5)", name="skill_rating_range"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    skill_category_id: Mapped[int | None] = mapped_column(
        ForeignKey("skill_categories.id", ondelete="SET NULL")
    )
    skill_rating: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped[Project] = relationship(back_populates="members")
    user: Mapped[User] = relationship(back_populates="memberships")
    skill_category: Mapped[SkillCategory | None] = relationship(back_populates="members")

    # Not stored. Set by app.services.skills.apply_effective_ratings(): the MemberRating used for
    # matching (project rating, else the account average for this category), or None.
    effective = None


class SkillRatingRecord(Base):
    """The star rating one project gave a person in one skill category.

    Account-level history: one row per (person, project), mirroring the latest category and
    rating on that membership. It outlives the membership (and the project: project_id becomes
    NULL), so the account's per-category average keeps every past assessment.
    """

    __tablename__ = "skill_rating_records"
    __table_args__ = (
        UniqueConstraint("user_id", "project_id", name="uq_skill_rating_records_user_project"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="rating_range"),
        Index("ix_skill_rating_records_user_category", "user_id", "skill_category_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    skill_category_id: Mapped[int] = mapped_column(
        ForeignKey("skill_categories.id", ondelete="CASCADE")
    )
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    rating: Mapped[int] = mapped_column(Integer)
    rated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    user: Mapped[User] = relationship(back_populates="skill_ratings", foreign_keys=[user_id])
    skill_category: Mapped[SkillCategory] = relationship()
    project: Mapped[Project | None] = relationship()


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    original_filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(120), default="", server_default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    extracted_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    status: Mapped[DocumentStatus] = mapped_column(
        _enum(DocumentStatus, "document_status"), default=DocumentStatus.PROCESSED
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    task_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    project: Mapped[Project] = relationship(back_populates="documents")
    uploaded_by: Mapped[User | None] = relationship()
    tasks: Mapped[list["Task"]] = relationship(back_populates="document")

    def start_processing(self) -> None:
        self.status = DocumentStatus.PROCESSING
        self.error_message = None
        self.processing_started_at = utcnow()

    @property
    def is_busy(self) -> bool:
        """Being processed right now. A "processing" row older than the AI time budget plus a
        margin was interrupted (crash, restart) and counts as failed, so it can be retried."""
        if self.status != DocumentStatus.PROCESSING or self.processing_started_at is None:
            return False
        started = self.processing_started_at
        if started.tzinfo is None:  # SQLite drops the time zone; values are stored in UTC
            started = started.replace(tzinfo=timezone.utc)
        return utcnow() - started < timedelta(seconds=settings.groq_total_seconds + 120)


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint("complexity_rating BETWEEN 1 AND 5", name="complexity_range"),
        CheckConstraint("estimated_hours >= 0", name="hours_non_negative"),
        Index("ix_tasks_project_status", "project_id", "status"),
        Index("ix_tasks_assignee_status", "assignee_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="SET NULL"))
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("skill_categories.id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    complexity_rating: Mapped[int] = mapped_column(Integer, default=3)
    estimated_hours: Mapped[float] = mapped_column(Float, default=0.0)
    due_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[TaskStatus] = mapped_column(
        _enum(TaskStatus, "task_status"), default=TaskStatus.TODO
    )
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    assignment_source: Mapped[AssignmentSource | None] = mapped_column(
        _enum(AssignmentSource, "assignment_source")
    )
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    project: Mapped[Project] = relationship(back_populates="tasks")
    document: Mapped[Document | None] = relationship(back_populates="tasks")
    category: Mapped[SkillCategory | None] = relationship(back_populates="tasks")
    assignee: Mapped[User | None] = relationship(
        back_populates="assigned_tasks", foreign_keys=[assignee_id]
    )
    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])
    comments: Mapped[list["TaskComment"]] = relationship(
        back_populates="task",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="TaskComment.created_at",
    )

    def due_state(self, as_of: date | None = None) -> str:
        """One of: none, done, overdue, soon, ok. 'Soon' means due within the next 48 hours."""
        if self.due_date is None:
            return "none"
        if self.status == TaskStatus.DONE:
            return "done"
        as_of = as_of or today()
        if self.due_date < as_of:
            return "overdue"
        if self.due_date <= as_of + timedelta(days=2):
            return "soon"
        return "ok"

    def set_status(self, status: TaskStatus) -> None:
        if status == self.status:
            return
        self.status = status
        self.completed_at = utcnow() if status == TaskStatus.DONE else None


class TaskComment(Base):
    __tablename__ = "task_comments"
    __table_args__ = (Index("ix_task_comments_task_created", "task_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    task: Mapped[Task] = relationship(back_populates="comments")
    author: Mapped[User] = relationship(back_populates="comments")


# Comment count loaded with every Task query, so Kanban cards need no extra round-trips.
Task.comment_count = column_property(
    select(func.count(TaskComment.id))
    .where(TaskComment.task_id == Task.id)
    .correlate_except(TaskComment)
    .scalar_subquery()
)
