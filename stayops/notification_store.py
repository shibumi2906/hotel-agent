from datetime import UTC, datetime

from sqlalchemy import BigInteger, Column, ForeignKey, Index, Integer, JSON, String, Table, func, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from stayops.db import metadata
from stayops.request_tables import requests

GROUP_THRESHOLD = 3

outbox = Table(
    "notification_outbox", metadata,
    Column("key", String(180), primary_key=True),
    Column("hotel_id", String(64), ForeignKey("hotels.id"), nullable=False),
    Column("request_id", String(64), ForeignKey("service_requests.id"), nullable=False),
    Column("group_id", String(64), ForeignKey("complaint_groups.id")),
    Column("cycle", Integer),
    Column("rule", String(32), nullable=False),
    Column("occurrence", Integer, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("available_at", BigInteger, nullable=False),
    Column("state", String(16), nullable=False),
    Column("delivered_at", BigInteger),
    Index("notification_outbox_ready", "hotel_id", "state", "available_at"),
    Index("notification_outbox_request_cycle", "request_id", "cycle", "rule", "occurrence"),
)
attempts = Table(
    "notification_attempts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("key", String(180), ForeignKey("notification_outbox.key"), nullable=False, index=True),
    Column("at", BigInteger, nullable=False),
    Column("outcome", String(24), nullable=False),
)
receipts = Table(
    "notification_receipts", metadata,
    Column("key", String(180), ForeignKey("notification_outbox.key"), primary_key=True),
    Column("hotel_id", String(64), ForeignKey("hotels.id"), nullable=False),
    Column("recipient_role", String(16), nullable=False),
    Column("recipient_user", String(64)),
    Column("received_at", BigInteger, nullable=False),
    Column("payload", JSON, nullable=False),
    Index("notification_receipts_inbox", "hotel_id", "recipient_role", "recipient_user", "received_at"),
)


def enqueue(conn, row, rule, now, occurrence=1, group_id=None):
    cycle = None if group_id else row["cycle"]
    scope = f"group:{group_id}" if group_id else f'request:{row["id"]}:{cycle}'
    key = f"{scope}:{rule}:{occurrence}"
    upsert = postgres_insert if conn.dialect.name == "postgresql" else sqlite_insert
    return conn.scalar(upsert(outbox).values(
        key=key, hotel_id=row["hotel_id"], request_id=row["id"], group_id=group_id, cycle=cycle,
        rule=rule, occurrence=occurrence, created_at=now, available_at=now, state="pending",
    ).on_conflict_do_nothing(index_elements=[outbox.c.key]).returning(outbox.c.key))


def enqueue_group_threshold(conn, row, now):
    group = row["group_id"]
    if not group:
        return
    count = conn.scalar(select(func.count()).select_from(requests).where(
        requests.c.group_id == group, requests.c.hotel_id == row["hotel_id"],
    ))
    if count >= GROUP_THRESHOLD:
        enqueue(conn, row, "repeat_complaints", now, occurrence=GROUP_THRESHOLD, group_id=group)


def inbox(conn, actor):
    query = select(receipts).where(
        receipts.c.hotel_id == actor["hotel_id"], receipts.c.recipient_role == actor["role"],
        (receipts.c.recipient_user.is_(None) | (receipts.c.recipient_user == actor["user_id"])),
    )
    if actor["role"] == "technician":
        query = query.join(outbox, receipts.c.key == outbox.c.key).join(
            requests, outbox.c.request_id == requests.c.id,
        ).where(requests.c.assignee_id == actor["user_id"])
    query = query.order_by(receipts.c.received_at.desc(), receipts.c.key).limit(100)
    return [dict(row["payload"], id=row["key"],
                 received_at=datetime.fromtimestamp(row["received_at"] / 1000, UTC).isoformat())
            for row in conn.execute(query).mappings()]
