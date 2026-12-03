"""add composite index for stable history pagination

Revision ID: d0a1c2e3f4b5
Revises: c79742664bb5
Create Date: 2026-12-01
"""

from typing import Sequence, Union

from alembic import op


revision: str = "d0a1c2e3f4b5"
down_revision: Union[str, Sequence[str], None] = "d8912ef54321"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_analysis_results_created_at_id",
        "analysis_results",
        ["created_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_analysis_results_created_at_id",
        table_name="analysis_results",
    )
