from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from stayops.notification_store import attempts, outbox, receipts
from stayops.notification_worker import ChannelUnavailable, InboxChannel, NotificationWorker
from test_service_requests import change, checked, clock, confirm, entity, finish, new_draft, reopen, signed_in
from test_stage1 import BIRCH, CEDAR, database, demo, portal

INBOX = "/api/v1/notifications"


def notices(client, item):
    return [row for row in checked(client.get(INBOX)) if row["url"] == item["url"]]


def history(database, item, rule):
    with database.connect() as conn:
        rows = conn.execute(select(outbox).filter_by(request_id=item["id"], rule=rule)
                            .order_by(outbox.c.occurrence)).mappings().all()
        return [(row, list(conn.scalars(select(attempts.c.outcome).filter_by(key=row["key"])
                                        .order_by(attempts.c.id)))) for row in rows]


def worker_at(database, clock, channel=None):
    return NotificationWorker(database, channel, clock=lambda: clock[0])


@pytest.mark.scenarios("B18", "B20")
def test_sla_notifications_and_repeat_check_use_current_cycle(portal, database, clock):
    app = portal[0].app
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    tech, other = signed_in(app, "tech-cedar"), signed_in(app, "tech-cedar-other")
    item = checked(confirm(guest, new_draft(guest), uuid4().hex), 201)
    worker = worker_at(database, clock)
    start = clock[0]
    clock[0] = start + timedelta(minutes=30, milliseconds=-1)
    worker.tick()
    assert not notices(desk, item)
    clock[0] += timedelta(milliseconds=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: worker_at(database, clock).tick(), range(2)))
    worker.tick()
    assert [row["rule"] for row in notices(desk, item)] == ["overdue_assign"]
    item = checked(change(desk, item, "assign", assignee_id="tech-cedar"))
    clock[0] = start + timedelta(minutes=120)
    worker.tick()
    assert [(row["rule"], row["occurrence"]) for row in notices(tech, item)] == [("overdue_start", 1)]
    clock[0] += timedelta(minutes=30, milliseconds=-1)
    worker.tick()
    assert len(notices(tech, item)) == 1
    clock[0] += timedelta(milliseconds=1)
    item = checked(change(desk, item, "assign", assignee_id="tech-cedar-other"))
    worker.tick()
    assert not notices(tech, item)
    assert [(row["rule"], row["occurrence"]) for row in notices(other, item)] == [("overdue_start", 2)]
    item = checked(change(other, item, "accept"))
    clock[0] = start + timedelta(minutes=240)
    worker.tick()
    assert ("overdue_resolve", 1) in {(row["rule"], row["occurrence"]) for row in notices(other, item)}
    clock[0] += timedelta(minutes=30)
    worker.schedule(CEDAR)
    item = checked(change(other, item, "resolve", result="Cooling restored."))
    worker.tick()
    assert [(row["state"], outcomes) for row, outcomes in history(database, item, "overdue_resolve")] == [
        ("delivered", ["confirmed"]), ("skipped", ["skipped_stale"]),
    ]
    assert [row["rule"] for row in notices(guest, item)] == ["resolved"]
    item = checked(change(desk, item, "reopen", reason="Issue recurred"))
    clock[0] += timedelta(minutes=30)
    worker.tick()
    assert {row["cycle"] for row in notices(desk, item) if row["rule"] == "overdue_assign"} == {1, 2}


@pytest.mark.scenarios("B20", "S09", "S11")
def test_retry_restart_lost_confirmation_and_authorized_inbox(portal, database, clock):
    app = portal[0].app
    guest, desk, tech = signed_in(app), signed_in(app, "desk-cedar"), signed_in(app, "tech-cedar")
    foreign = signed_in(app, "desk-birch", BIRCH)
    another_guest = signed_in(app, "guest-cedar-other")
    item = checked(confirm(guest, new_draft(guest), uuid4().hex), 201)
    item = finish(desk, tech, item)
    request_key = uuid4().hex
    pending = checked(reopen(guest, item, request_key), 201)
    assert checked(reopen(guest, item, request_key))["id"] == pending["id"]
    assert not notices(guest, item) and not notices(desk, item)

    worker_at(database, clock, InboxChannel(unavailable=True)).tick()
    for rule in ("resolved", "reopen_requested"):
        [(notice, outcomes)] = history(database, item, rule)
        assert notice["state"] == "pending" and notice["delivered_at"] is None and outcomes == ["retry"]

    class LostConfirmation(InboxChannel):
        def deliver(self, *args):
            super().deliver(*args)
            raise ChannelUnavailable

    clock[0] += timedelta(minutes=1)
    worker_at(database, clock, LostConfirmation()).tick()
    assert [row["rule"] for row in notices(guest, item)] == ["resolved"]
    assert [row["rule"] for row in notices(desk, item)] == ["reopen_requested"]
    assert not notices(foreign, item) and not notices(another_guest, item)
    assert portal[0].get(INBOX).status_code == 401
    clock[0] += timedelta(minutes=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: worker_at(database, clock).tick(), range(2)))
    for rule in ("resolved", "reopen_requested"):
        [(notice, outcomes)] = history(database, item, rule)
        assert notice["state"] == "delivered" and outcomes == ["retry", "retry", "confirmed"]
        assert notice["delivered_at"] == int((clock[0] - timedelta(minutes=1)).timestamp() * 1000)
        with database.connect() as conn:
            assert len(conn.execute(select(receipts).filter_by(key=notice["key"])).all()) == 1


@pytest.mark.scenarios("B19", "S14")
def test_group_notification_is_once_per_utc_window_and_hotel(portal, database, clock):
    app = portal[0].app
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    birch = signed_in(app, "guest-birch", BIRCH)
    clock[0] += timedelta(days=10)
    first = checked(confirm(guest, new_draft(guest), uuid4().hex), 201)
    checked(confirm(guest, new_draft(guest), uuid4().hex), 201)
    third = checked(confirm(guest, new_draft(guest, category=None), uuid4().hex), 201)
    fourth = checked(confirm(guest, new_draft(guest, category=None), uuid4().hex), 201)
    foreign = checked(confirm(birch, new_draft(birch, reservation_id="res-birch-1"), uuid4().hex), 201)
    clock[0] += timedelta(minutes=5)
    next_day = checked(confirm(guest, new_draft(guest), uuid4().hex), 201)
    tracked = {item["url"] for item in (first, third, foreign, next_day)}
    worker = worker_at(database, clock)
    worker.tick()
    assert not any(row["rule"] == "repeat_complaints" and row["url"] in tracked for row in checked(desk.get(INBOX)))
    checked(change(desk, third, "classify", category="hvac"))
    worker.tick()
    checked(change(desk, fourth, "classify", category="hvac"))
    worker.tick()
    assert [row["rule"] for row in notices(desk, third)] == ["repeat_complaints"]
    assert not notices(guest, third)
    [(notice, outcomes)] = history(database, third, "repeat_complaints")
    assert notice["cycle"] is None and notice["occurrence"] == 3 and outcomes == ["confirmed"]
    assert sum(row["rule"] == "repeat_complaints" and row.get("group_id") == notice["group_id"]
               for row in checked(desk.get(INBOX))) == 1


@pytest.mark.scenarios("S11")
def test_resolve_and_notification_roll_back_together(portal, database, monkeypatch):
    app = portal[0].app
    guest, desk, tech = signed_in(app), signed_in(app, "desk-cedar"), signed_in(app, "tech-cedar")
    item = checked(confirm(guest, new_draft(guest), uuid4().hex), 201)
    item = checked(change(desk, item, "assign", assignee_id="tech-cedar"))
    item = checked(change(tech, item, "accept"))
    from stayops.service_requests import enqueue

    def fail_after_enqueue(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise RuntimeError("synthetic transaction failure")

    with monkeypatch.context() as patch:
        patch.setattr("stayops.service_requests.enqueue", fail_after_enqueue)
        with pytest.raises(RuntimeError, match="synthetic transaction failure"):
            change(tech, item, "resolve", result="Cooling restored.")
    assert not history(database, item, "resolved")
    assert checked(desk.get(entity(item)))["status"] == "in_progress"
    assert checked(change(tech, item, "resolve", result="Cooling restored."))["status"] == "resolved"
    assert history(database, item, "resolved")[0][0]["state"] == "pending"
