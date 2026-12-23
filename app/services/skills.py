"""Account-level skill profile: average star rating per category across every project that
has rated the person.

A project member with no project rating is matched on their account average for their project
category (rounded half up). Only real project ratings enter the history, so an average never
feeds back into itself.
"""

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import ProjectMember, SkillCategory, SkillRatingRecord


def round_rating(value: float) -> int:
    """Round half up to a whole star (4.5 -> 5) and keep it within 1-5."""
    return max(1, min(5, math.floor(value + 0.5)))


@dataclass(frozen=True)
class CategoryAverage:
    category_id: int
    name: str
    color: str
    average: float
    count: int

    @property
    def suggested_rating(self) -> int:
        return round_rating(self.average)


@dataclass(frozen=True)
class MemberRating:
    """The rating a project member is matched on."""

    rating: int
    from_account: bool  # True: not rated on this project, so the rounded account average is used
    average: float | None = None
    count: int = 0


def record_rating(db: Session, member: ProjectMember, rated_by_id: int | None) -> None:
    """Mirror a membership's category and rating into the account's rating history.

    Clearing the project rating withdraws this project's assessment from the history.
    """
    record = db.scalar(
        select(SkillRatingRecord).where(
            SkillRatingRecord.user_id == member.user_id,
            SkillRatingRecord.project_id == member.project_id,
        )
    )
    if member.skill_category_id is None or member.skill_rating is None:
        if record is not None:
            db.delete(record)
        return
    if record is None:
        db.add(
            SkillRatingRecord(
                user_id=member.user_id,
                project_id=member.project_id,
                skill_category_id=member.skill_category_id,
                rating=member.skill_rating,
                rated_by_id=rated_by_id,
            )
        )
    else:
        record.skill_category_id = member.skill_category_id
        record.rating = member.skill_rating
        record.rated_by_id = rated_by_id


def account_averages(
    db: Session, user_ids: Iterable[int], exclude_project_id: int | None = None
) -> dict[int, list[CategoryAverage]]:
    """{user_id: [CategoryAverage, ...]} with each list sorted strongest category first.

    exclude_project_id leaves out that project's own ratings (what would apply if it were cleared).
    """
    ids = list(set(user_ids))
    if not ids:
        return {}
    query = (
        select(
            SkillRatingRecord.user_id,
            SkillCategory.id,
            SkillCategory.name,
            SkillCategory.color,
            func.avg(SkillRatingRecord.rating),
            func.count(SkillRatingRecord.id),
        )
        .join(SkillCategory, SkillCategory.id == SkillRatingRecord.skill_category_id)
        .where(SkillRatingRecord.user_id.in_(ids))
        .group_by(SkillRatingRecord.user_id, SkillCategory.id, SkillCategory.name, SkillCategory.color)
    )
    if exclude_project_id is not None:
        query = query.where(
            or_(SkillRatingRecord.project_id.is_(None), SkillRatingRecord.project_id != exclude_project_id)
        )
    rows = db.execute(query).all()
    result: dict[int, list[CategoryAverage]] = defaultdict(list)
    for user_id, category_id, name, color, average, count in rows:
        result[user_id].append(
            CategoryAverage(category_id, name, color, round(float(average), 2), int(count))
        )
    for averages in result.values():
        averages.sort(key=lambda a: (-a.average, a.name.lower()))
    return dict(result)


def category_average(db: Session, user_id: int, category_id: int) -> CategoryAverage | None:
    for average in account_averages(db, [user_id]).get(user_id, []):
        if average.category_id == category_id:
            return average
    return None


def apply_effective_ratings(db: Session, members: Iterable[ProjectMember]) -> None:
    """Set `member.effective` (a MemberRating, or None if unmatchable) on each member: the project
    rating when set, otherwise the rounded account average for the member's project category."""
    members = list(members)
    unrated = {m.user_id for m in members if m.skill_rating is None and m.skill_category_id is not None}
    averages = account_averages(db, unrated) if unrated else {}
    for m in members:
        if m.skill_rating is not None:
            m.effective = MemberRating(rating=m.skill_rating, from_account=False)
            continue
        avg = next(
            (a for a in averages.get(m.user_id, []) if a.category_id == m.skill_category_id), None
        )
        m.effective = (
            MemberRating(rating=avg.suggested_rating, from_account=True, average=avg.average, count=avg.count)
            if avg
            else None
        )
