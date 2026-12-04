"""Add OIDC identities and authenticated submission ownership.

Revision ID: 20261129_oidc
Revises: c79742664bb5
"""
from alembic import op
import sqlalchemy as sa

revision = "20261129_oidc"
down_revision = "d8912ef54321"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing records remain ownerless; do not infer or backfill an owner.
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("oidc_issuer", sa.String(length=512), nullable=True))
        batch_op.add_column(sa.Column("oidc_subject", sa.String(length=255), nullable=True))
        batch_op.drop_index("ix_users_email")
        batch_op.create_index("ix_users_email", ["email"], unique=False)
        batch_op.create_unique_constraint("uq_users_oidc_identity", ["oidc_issuer", "oidc_subject"])

    with op.batch_alter_table("code_submissions") as batch_op:
        batch_op.add_column(sa.Column("user_id", sa.String(length=36), nullable=True))
        batch_op.create_index("ix_code_submissions_user_id", ["user_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_code_submissions_user_id_users", "users", ["user_id"], ["id"], ondelete="CASCADE"
        )


def downgrade() -> None:
    with op.batch_alter_table("code_submissions") as batch_op:
        batch_op.drop_constraint("fk_code_submissions_user_id_users", type_="foreignkey")
        batch_op.drop_index("ix_code_submissions_user_id")
        batch_op.drop_column("user_id")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint("uq_users_oidc_identity", type_="unique")
        batch_op.drop_index("ix_users_email")
        batch_op.create_index("ix_users_email", ["email"], unique=True)
        batch_op.drop_column("oidc_subject")
        batch_op.drop_column("oidc_issuer")
