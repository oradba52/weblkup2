"""Добавляет признак наличия страз в каталог."""

from alembic import op
import sqlalchemy as sa

revision = "0002_catalog_rhinestones"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "catalog",
        sa.Column("has_rhinestones", sa.Boolean(), nullable=False, server_default=sa.text("1")),
    )


def downgrade() -> None:
    with op.batch_alter_table("catalog") as batch_op:
        batch_op.drop_column("has_rhinestones")
