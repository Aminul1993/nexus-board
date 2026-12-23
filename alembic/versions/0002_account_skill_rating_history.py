"""account skill rating history

One row per (person, project) holding the category and star rating that project gave them.
Rows outlive the membership and the project, so each account keeps a per-category average.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-23
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0002'
down_revision: str | None = '0001'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('skill_rating_records',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('skill_category_id', sa.Integer(), nullable=False),
    sa.Column('project_id', sa.Integer(), nullable=True),
    sa.Column('rating', sa.Integer(), nullable=False),
    sa.Column('rated_by_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint('rating BETWEEN 1 AND 5', name=op.f('ck_skill_rating_records_rating_range')),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], name=op.f('fk_skill_rating_records_project_id_projects'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['rated_by_id'], ['users.id'], name=op.f('fk_skill_rating_records_rated_by_id_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['skill_category_id'], ['skill_categories.id'], name=op.f('fk_skill_rating_records_skill_category_id_skill_categories'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_skill_rating_records_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_skill_rating_records')),
    sa.UniqueConstraint('user_id', 'project_id', name='uq_skill_rating_records_user_project')
    )
    op.create_index('ix_skill_rating_records_user_category', 'skill_rating_records', ['user_id', 'skill_category_id'], unique=False)

    # Backfill from the ratings that already exist on project memberships.
    op.execute(
        """
        INSERT INTO skill_rating_records
            (user_id, skill_category_id, project_id, rating, rated_by_id, created_at, updated_at)
        SELECT user_id, skill_category_id, project_id, skill_rating, NULL, created_at, created_at
        FROM project_members
        WHERE skill_category_id IS NOT NULL AND skill_rating IS NOT NULL
        """
    )



def downgrade() -> None:
    op.drop_index('ix_skill_rating_records_user_category', table_name='skill_rating_records')

    op.drop_table('skill_rating_records')
