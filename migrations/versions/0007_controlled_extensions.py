"""Persist versioned approvals, extension execution and audit events."""

import sqlalchemy as sa
from alembic import op

revision = "0007_controlled_extensions"
down_revision = "0006_external_requests"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "extension_operations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("hotel_id", sa.String(64), sa.ForeignKey("hotels.id"), nullable=False),
        sa.Column("reservation_id", sa.String(64), nullable=False),
        sa.Column("owner_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("quote", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.Column("guest_version", sa.Integer()),
        sa.Column("guest_agreed", sa.Boolean()),
        sa.Column("decision_version", sa.Integer()),
        sa.Column("decision_by", sa.String(64)),
        sa.Column("approved", sa.Boolean()),
        sa.Column("execution_version", sa.Integer()),
        sa.Column("failure", sa.String(32)),
    )
    op.create_index("extension_operations_scope", "extension_operations", ["hotel_id", "owner_id"])
    op.create_table(
        "extension_events",
        sa.Column("operation_id", sa.String(64), sa.ForeignKey("extension_operations.id"), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("trace_id", sa.String(64), nullable=False),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("failure", sa.String(32)),
    )


def downgrade():
    op.drop_table("extension_events")
    op.drop_table("extension_operations")
