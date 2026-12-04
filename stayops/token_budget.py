"""Database-backed daily allowance for OpenAI generation."""

import os
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import CheckConstraint, Column, Date, Integer, Table, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from stayops.db import metadata

daily_usage = Table(
    "openai_daily_usage", metadata,
    Column("day", Date, primary_key=True),
    Column("tokens", Integer, nullable=False),
    CheckConstraint("tokens >= 0", name="openai_daily_tokens_nonnegative"),
)


class DailyTokenBudget:
    def __init__(self, engine, limit=None, clock=None):
        self.engine = engine
        self.limit = int(os.getenv("STAYOPS_OPENAI_DAILY_TOKEN_LIMIT", "150000")) if limit is None else limit
        if self.limit <= 0:
            raise ValueError("OpenAI daily token limit must be positive")
        self.timezone = ZoneInfo(os.getenv("STAYOPS_OPENAI_BUDGET_TIMEZONE", "Asia/Jerusalem"))
        self.clock = clock or (lambda: datetime.now(UTC))

    def enough_for(self, minimum):
        day = self.clock().astimezone(self.timezone).date()
        with self.engine.connect() as conn:
            spent = conn.scalar(select(daily_usage.c.tokens).where(daily_usage.c.day == day)) or 0
        return spent + minimum <= self.limit

    def reserve(self, tokens):
        if tokens > self.limit:
            return None
        day = self.clock().astimezone(self.timezone).date()
        insert = postgres_insert if self.engine.dialect.name == "postgresql" else sqlite_insert
        with self.engine.begin() as conn:
            reserved = conn.scalar(insert(daily_usage).values(day=day, tokens=tokens).on_conflict_do_update(
                index_elements=[daily_usage.c.day],
                set_={"tokens": daily_usage.c.tokens + tokens},
                where=daily_usage.c.tokens <= self.limit - tokens,
            ).returning(daily_usage.c.day))
        return (reserved, tokens) if reserved else None

    def settle(self, reservation, used):
        day, reserved = reservation
        with self.engine.begin() as conn:
            conn.execute(update(daily_usage).where(daily_usage.c.day == day)
                         .values(tokens=daily_usage.c.tokens + used - reserved))
