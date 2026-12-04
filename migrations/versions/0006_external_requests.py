"""Persist external creation intents and confirmed provider references."""

import sqlalchemy as sa
from alembic import op

revision = "0006_external_requests"
down_revision = "0005_notification_outbox"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "external_service_requests",
        sa.Column("request_id", sa.String(64), sa.ForeignKey("service_requests.id"), primary_key=True),
        sa.Column("hotel_id", sa.String(64), sa.ForeignKey("hotels.id"), nullable=False),
        sa.Column("confirmation_key", sa.String(128), nullable=False),
        sa.Column("trace_id", sa.String(64), nullable=False),
        sa.Column("external_id", sa.String(64)),
        sa.Column("external_version", sa.Integer()),
        sa.Column("checked_at", sa.BigInteger()),
        sa.UniqueConstraint("hotel_id", "external_id", name="hotel_external_service_request"),
    )
    op.create_index("external_service_requests_hotel", "external_service_requests", ["hotel_id"])


def downgrade():
    op.drop_table("external_service_requests")
