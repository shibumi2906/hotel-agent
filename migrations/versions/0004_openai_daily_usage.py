"""Persist daily OpenAI token reservations and usage."""

import sqlalchemy as sa
from alembic import op

revision = "0004_openai_daily_usage"
down_revision = "0003_service_requests"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "openai_daily_usage",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.CheckConstraint("tokens >= 0", name="openai_daily_tokens_nonnegative"),
    )


def downgrade():
    op.drop_table("openai_daily_usage")
