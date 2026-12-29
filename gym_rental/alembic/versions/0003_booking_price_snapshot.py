"""Сохраняет дневную цену в бронировании и фиксирует её на момент создания."""

from alembic import op
import sqlalchemy as sa

revision = "0003_booking_price_snapshot"
down_revision = "0002_catalog_rhinestones"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "booking",
        sa.Column("price_per_day", sa.Float(), nullable=False, server_default=sa.text("0")),
    )
    # Старые суммы были рассчитаны по включительному количеству календарных дней.
    # Восстанавливаем дневную цену так, чтобы total_price исторических броней не менялся.
    op.execute(
        """
        UPDATE booking
        SET price_per_day = total_price /
            CASE
                WHEN julianday(data_finish) - julianday(data_start) + 1 > 0
                THEN julianday(data_finish) - julianday(data_start) + 1
                ELSE 1
            END
        """
    )


def downgrade() -> None:
    with op.batch_alter_table("booking") as batch_op:
        batch_op.drop_column("price_per_day")
