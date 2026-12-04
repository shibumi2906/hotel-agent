from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Index, Integer, JSON, String, Table

from stayops.db import metadata

operations = Table(
    "extension_operations", metadata,
    Column("id", String(64), primary_key=True),
    Column("hotel_id", String(64), ForeignKey("hotels.id"), nullable=False),
    Column("reservation_id", String(64), nullable=False),
    Column("owner_id", String(64), ForeignKey("users.id"), nullable=False),
    Column("quote", JSON, nullable=False),
    Column("state", String(24), nullable=False),
    Column("version", Integer, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    Column("guest_version", Integer),
    Column("guest_agreed", Boolean),
    Column("decision_version", Integer),
    Column("decision_by", String(64)),
    Column("approved", Boolean),
    Column("execution_version", Integer),
    Column("failure", String(32)),
    Index("extension_operations_scope", "hotel_id", "owner_id"),
)

extension_events = Table(
    "extension_events", metadata,
    Column("operation_id", String(64), ForeignKey("extension_operations.id"), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("state", String(24), nullable=False),
    Column("actor_id", String(64), nullable=False),
    Column("trace_id", String(64), nullable=False),
    Column("at", BigInteger, nullable=False),
    Column("failure", String(32)),
)
