"""Add the notification outbox, attempt history and local test inbox."""

import sqlalchemy as sa
from alembic import op

revision = "0005_notification_outbox"
down_revision = "0004_openai_daily_usage"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "notification_outbox",
        sa.Column("key", sa.String(180), primary_key=True),
        sa.Column("hotel_id", sa.String(64), sa.ForeignKey("hotels.id"), nullable=False),
        sa.Column("request_id", sa.String(64), sa.ForeignKey("service_requests.id"), nullable=False),
        sa.Column("group_id", sa.String(64), sa.ForeignKey("complaint_groups.id")),
        sa.Column("cycle", sa.Integer()),
        sa.Column("rule", sa.String(32), nullable=False),
        sa.Column("occurrence", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("available_at", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("delivered_at", sa.BigInteger()),
    )
    op.create_index("notification_outbox_ready", "notification_outbox", ["hotel_id", "state", "available_at"])
    op.create_index("notification_outbox_request_cycle", "notification_outbox", ["request_id", "cycle", "rule", "occurrence"])
    op.create_table(
        "notification_attempts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("key", sa.String(180), sa.ForeignKey("notification_outbox.key"), nullable=False),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("outcome", sa.String(24), nullable=False),
    )
    op.create_index("ix_notification_attempts_key", "notification_attempts", ["key"])
    op.create_table(
        "notification_receipts",
        sa.Column("key", sa.String(180), sa.ForeignKey("notification_outbox.key"), primary_key=True),
        sa.Column("hotel_id", sa.String(64), sa.ForeignKey("hotels.id"), nullable=False),
        sa.Column("recipient_role", sa.String(16), nullable=False),
        sa.Column("recipient_user", sa.String(64)),
        sa.Column("received_at", sa.BigInteger(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_index("notification_receipts_inbox", "notification_receipts",
                    ["hotel_id", "recipient_role", "recipient_user", "received_at"])


def downgrade():
    op.drop_table("notification_receipts")
    op.drop_table("notification_attempts")
    op.drop_table("notification_outbox")
