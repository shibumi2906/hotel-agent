"""Create hotels, accounts, memberships, sessions and reservation links."""

import sqlalchemy as sa
from alembic import op

revision = "0001_stage01"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "hotels",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
    )
    op.create_table(
        "hotel_memberships",
        sa.Column("hotel_id", sa.String(64), sa.ForeignKey("hotels.id"), primary_key=True),
        sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.CheckConstraint(
            "role IN ('guest', 'reception', 'technician', 'admin')", name="membership_role"
        ),
    )
    op.create_table(
        "sessions",
        sa.Column("token_digest", sa.String(64), primary_key=True),
        sa.Column("hotel_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("csrf_token", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("revoked_at", sa.BigInteger()),
        sa.ForeignKeyConstraint(
            ["hotel_id", "user_id"], ["hotel_memberships.hotel_id", "hotel_memberships.user_id"]
        ),
    )
    op.create_table(
        "guest_reservation_links",
        sa.Column("hotel_id", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column("reservation_id", sa.String(64), primary_key=True),
        sa.ForeignKeyConstraint(
            ["hotel_id", "user_id"], ["hotel_memberships.hotel_id", "hotel_memberships.user_id"]
        ),
    )


def downgrade():
    for table in ("guest_reservation_links", "sessions", "hotel_memberships", "users", "hotels"):
        op.drop_table(table)

