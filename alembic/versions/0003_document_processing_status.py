"""document processing status

A BRD document is now saved as "processing" before the AI call, so a repeat upload of the same
file can be refused while the first is still running, and an interrupted run can be retried.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-23
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0003'
down_revision: str | None = '0002'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK_NAME = "ck_documents_document_status"


def upgrade() -> None:
    # Batch mode rebuilds the table on SQLite (which cannot alter CHECK constraints) and runs
    # plain ALTER statements elsewhere.
    with op.batch_alter_table("documents") as batch_op:
        batch_op.add_column(sa.Column("processing_started_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.drop_constraint(op.f(CHECK_NAME), type_="check")
        batch_op.create_check_constraint(
            op.f(CHECK_NAME), "status IN ('processing', 'processed', 'failed')"
        )


def downgrade() -> None:
    op.execute("UPDATE documents SET status = 'failed' WHERE status = 'processing'")
    with op.batch_alter_table("documents") as batch_op:
        batch_op.drop_constraint(op.f(CHECK_NAME), type_="check")
        batch_op.create_check_constraint(op.f(CHECK_NAME), "status IN ('processed', 'failed')")
        batch_op.drop_column("processing_started_at")
