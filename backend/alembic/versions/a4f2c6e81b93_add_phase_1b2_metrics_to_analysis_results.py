"""add phase 1b.2 metrics to analysis_results

Revision ID: a4f2c6e81b93
Revises: d8912ef54321
Create Date: 2026-12-08 12:00:00.000000

Adds versioned persistence for Phase 1B.2 metrics. All three columns are
nullable and no data is backfilled: existing rows keep
metrics_contract_version NULL and are reported as legacy records whose
metrics are unavailable. Their comparison_snapshot is left untouched.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a4f2c6e81b93'
down_revision: Union[str, Sequence[str], None] = 'd8912ef54321'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable Phase 1B.2 metric columns to analysis_results."""
    op.add_column('analysis_results', sa.Column('scope_metrics', sa.JSON(), nullable=True))
    op.add_column('analysis_results', sa.Column('project_metrics', sa.JSON(), nullable=True))
    op.add_column('analysis_results', sa.Column('metrics_contract_version', sa.String(length=32), nullable=True))


def downgrade() -> None:
    """Drop the Phase 1B.2 metric columns from analysis_results."""
    op.drop_column('analysis_results', 'metrics_contract_version')
    op.drop_column('analysis_results', 'project_metrics')
    op.drop_column('analysis_results', 'scope_metrics')
