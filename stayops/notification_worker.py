"""Schedule and deliver notifications to the durable local test inbox."""

import argparse
import logging
import os
from datetime import UTC, datetime
from time import sleep

from sqlalchemy import insert, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from stayops.db import create_database_engine, hotels, lock_hotel, memberships
from stayops.external_request_contract import FRESHNESS_MS, is_fresh
from stayops.notification_store import attempts, enqueue, outbox, receipts
from stayops.request_tables import external_requests, requests
from stayops.sla import ACTIVE, MINUTE, overdue_milestones

REPEAT_AFTER = 30 * MINUTE
RETRY_AFTER = MINUTE
SLA_PREFIX = "overdue_"
LOGGER = logging.getLogger(__name__)


class ChannelUnavailable(Exception):
    pass


class InboxChannel:
    def __init__(self, unavailable=False):
        self.unavailable = unavailable

    def deliver(self, conn, key, hotel_id, now, recipient, payload):
        if self.unavailable:
            raise ChannelUnavailable
        role, user = recipient
        conn.execute(insert(receipts).values(key=key, hotel_id=hotel_id, received_at=now,
                                            recipient_role=role, recipient_user=user, payload=payload))
        return key


class NotificationWorker:
    def __init__(self, engine, channel=None, clock=None):
        self.engine = engine
        self.channel = channel if channel is not None else InboxChannel()
        self.clock = clock if clock is not None else lambda: datetime.now(UTC)

    def now(self):
        return int(self.clock().timestamp() * 1000)

    def tick(self):
        with self.engine.connect() as conn:
            hotel_ids = list(conn.scalars(select(hotels.c.id).order_by(hotels.c.id)))
        for hotel_id in hotel_ids:
            self.schedule(hotel_id)
            with self.engine.connect() as conn:
                now = self.now()
                ready = list(conn.scalars(select(outbox.c.key).outerjoin(
                    external_requests, external_requests.c.request_id == outbox.c.request_id,
                ).where(
                    outbox.c.hotel_id == hotel_id, outbox.c.state == "pending", outbox.c.available_at <= now,
                    or_(~outbox.c.rule.startswith(SLA_PREFIX, autoescape=True),
                        external_requests.c.request_id.is_(None), external_requests.c.checked_at > now - FRESHNESS_MS),
                ).order_by(outbox.c.available_at, outbox.c.key).limit(100)))
            for key in ready:
                self.deliver(hotel_id, key)

    def schedule(self, hotel_id):
        with self.engine.begin() as conn:
            lock_hotel(conn, hotel_id)
            now = self.now()
            active = conn.execute(select(requests, external_requests.c.request_id.label("external_request_id"),
                                         external_requests.c.checked_at).outerjoin(
                external_requests, external_requests.c.request_id == requests.c.id,
            ).where(
                requests.c.hotel_id == hotel_id, requests.c.status.in_(ACTIVE),
            )).mappings().all()
            history = conn.execute(select(outbox).join(requests, outbox.c.request_id == requests.c.id).where(
                outbox.c.hotel_id == hotel_id, requests.c.status.in_(ACTIVE), outbox.c.cycle == requests.c.cycle,
                outbox.c.rule.startswith(SLA_PREFIX, autoescape=True),
            ).order_by(outbox.c.occurrence)).mappings()
            latest_notice = {(row["request_id"], row["cycle"], row["rule"]): row for row in history}
            for row in active:
                if row["external_request_id"] and not is_fresh(row["checked_at"], now):
                    continue
                for milestone in overdue_milestones(row, now):
                    rule = SLA_PREFIX + milestone
                    prior = latest_notice.get((row["id"], row["cycle"], rule))
                    self.schedule_notice(conn, row, rule, prior, now)

    def schedule_notice(self, conn, row, rule, prior, now):
        if prior is None:
            enqueue(conn, row, rule, now)
        elif prior["state"] == "skipped":
            # An SLA change can make the same milestone overdue again within its original cycle.
            conn.execute(update(outbox).where(outbox.c.key == prior["key"])
                         .values(state="pending", available_at=now))
        elif (rule != "overdue_assign" and prior["state"] == "delivered"
              and now >= prior["delivered_at"] + REPEAT_AFTER):
            enqueue(conn, row, rule, now, occurrence=prior["occurrence"] + 1)

    def deliver(self, hotel_id, key):
        with self.engine.begin() as conn:
            lock_hotel(conn, hotel_id)
            notice = conn.execute(select(outbox).filter_by(hotel_id=hotel_id, key=key, state="pending")
                                  ).mappings().one_or_none()
            now = self.now()
            if notice is None or notice["available_at"] > now:
                return
            received_at = conn.scalar(select(receipts.c.received_at).where(receipts.c.key == key))
            if received_at is not None:
                self.record(conn, key, now, "confirmed", state="delivered", delivered_at=received_at)
                return
            row = conn.execute(select(requests).filter_by(id=notice["request_id"], hotel_id=hotel_id)).mappings().one()
            if notice["rule"].startswith(SLA_PREFIX):
                external = conn.execute(select(external_requests.c.checked_at).filter_by(
                    request_id=row["id"], hotel_id=hotel_id,
                )).one_or_none()
                if external is not None and not is_fresh(external.checked_at, now):
                    return
            recipient = self.recipient(conn, notice, row, now)
            if recipient is None:
                self.record(conn, key, now, "skipped_stale", state="skipped")
                return
            payload = dict(rule=notice["rule"], occurrence=notice["occurrence"], cycle=notice["cycle"],
                           number=row["number"], url=f'/requests/{row["id"]}')
            if notice["group_id"]:
                payload["group_id"] = notice["group_id"]
            try:
                if self.channel.deliver(conn, key, hotel_id, now, recipient, payload) != key:
                    raise ChannelUnavailable
            except ChannelUnavailable:
                self.record(conn, key, now, "retry", available_at=now + RETRY_AFTER)
                return
            self.record(conn, key, now, "confirmed", state="delivered", delivered_at=now)

    def recipient(self, conn, notice, row, now):
        rule = notice["rule"]
        if rule.startswith(SLA_PREFIX):
            if notice["cycle"] != row["cycle"] or rule.removeprefix(SLA_PREFIX) not in overdue_milestones(row, now):
                return None
            if rule != "overdue_assign" and row["assignee_id"]:
                role = conn.scalar(select(memberships.c.role).filter_by(
                    hotel_id=row["hotel_id"], user_id=row["assignee_id"],
                ))
                if role in {"technician", "reception"}:
                    return role, row["assignee_id"]
        elif rule == "resolved":
            return "guest", row["owner_id"]
        return "reception", None

    def record(self, conn, key, now, outcome, **changes):
        conn.execute(insert(attempts).values(key=key, at=now, outcome=outcome))
        conn.execute(update(outbox).where(outbox.c.key == key).values(**changes))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--once", action="store_true", help="Run one scan and delivery pass")
    cli.add_argument("--interval", type=int, default=os.getenv("STAYOPS_NOTIFICATION_POLL_SECONDS", "15"))
    args = cli.parse_args()
    if args.interval < 1:
        cli.error("--interval must be positive")
    logging.basicConfig(level=logging.INFO)
    engine = create_database_engine()
    unavailable = os.getenv("STAYOPS_NOTIFICATION_CHANNEL_UNAVAILABLE", "false").lower() == "true"
    worker = NotificationWorker(engine, InboxChannel(unavailable))
    try:
        while True:
            try:
                worker.tick()
            except SQLAlchemyError:
                if args.once:
                    raise
                LOGGER.warning("Notification database temporarily unavailable; retrying on the next poll")
            if args.once:
                return
            sleep(args.interval)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
