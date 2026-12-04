import os

from sqlalchemy import (
    BigInteger, CheckConstraint, Column, ForeignKey, ForeignKeyConstraint, MetaData, String,
    Table, Text, create_engine, event, update,
)

metadata = MetaData()
hotels = Table(
    "hotels", metadata,
    Column("id", String(64), primary_key=True),
    Column("name", String(160), nullable=False),
    Column("timezone", String(64), nullable=False),
    Column("currency", String(3), nullable=False),
)
users = Table(
    "users", metadata,
    Column("id", String(64), primary_key=True),
    Column("password_hash", Text(), nullable=False),
)
memberships = Table(
    "hotel_memberships", metadata,
    Column("hotel_id", String(64), ForeignKey("hotels.id"), primary_key=True),
    Column("user_id", String(64), ForeignKey("users.id"), primary_key=True),
    Column("role", String(16), nullable=False),
    CheckConstraint("role IN ('guest', 'reception', 'technician', 'admin')", name="membership_role"),
)
sessions = Table(
    "sessions", metadata,
    Column("token_digest", String(64), primary_key=True),
    Column("hotel_id", String(64), nullable=False),
    Column("user_id", String(64), nullable=False),
    Column("csrf_token", String(64), nullable=False),
    Column("expires_at", BigInteger(), nullable=False),
    Column("revoked_at", BigInteger()),
    ForeignKeyConstraint(
        ["hotel_id", "user_id"], ["hotel_memberships.hotel_id", "hotel_memberships.user_id"]
    ),
)
reservation_links = Table(
    "guest_reservation_links", metadata,
    Column("hotel_id", String(64), primary_key=True),
    Column("user_id", String(64), primary_key=True),
    Column("reservation_id", String(64), primary_key=True),
    ForeignKeyConstraint(
        ["hotel_id", "user_id"], ["hotel_memberships.hotel_id", "hotel_memberships.user_id"]
    ),
)


def create_database_engine(url=None):
    engine = create_engine(url or os.environ["STAYOPS_DATABASE_URL"], pool_pre_ping=True)
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")

    return engine


def lock_hotel(connection, hotel_id):
    # A write acquires SQLite's writer lock before a snapshot is read, and a row lock on PostgreSQL.
    connection.execute(update(hotels).where(hotels.c.id == hotel_id).values(name=hotels.c.name))
