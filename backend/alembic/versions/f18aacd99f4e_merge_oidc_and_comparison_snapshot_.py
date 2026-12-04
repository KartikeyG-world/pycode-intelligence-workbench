"""merge oidc and comparison snapshot migrations

Revision ID: f18aacd99f4e
Revises: 20261129_oidc, d8912ef54321
Create Date: 2026-11-30 14:33:15.724841

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f18aacd99f4e'
down_revision: Union[str, Sequence[str], None] = ('20261129_oidc', 'd8912ef54321')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
