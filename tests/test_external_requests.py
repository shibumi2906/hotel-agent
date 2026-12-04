import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from stayops.external_request_simulator import create_simulator
from stayops.external_requests import ExternalServiceRequestProvider, ExternalTicketClient
from stayops.notification_worker import NotificationWorker
from stayops.pms import create_pms
from stayops.pms_client import PmsClient
from stayops.request_tables import events, requests
from stayops.web import create_web
from test_knowledge_dialog import ask, thread
from test_notifications import notices
from test_service_requests import BASE, change, checked, confirm, entity, new_draft, signed_in
from test_stage1 import BIRCH, CEDAR, TOKEN, database, demo

SERVICE = "external-service-test"
OPERATOR = "external-operator-test"
REMOTE = "/v1/tickets"


@pytest.fixture()
def external(database, demo, tmp_path):
    clock = [datetime.fromisoformat(demo["clock"])]
    now = lambda: clock[0]
    path = tmp_path / "remote.sqlite"
    simulator = TestClient(create_simulator(path, demo, SERVICE, OPERATOR, clock=now))
    pms = TestClient(create_pms(demo, TOKEN))
    delivery = {"mode": None, "replay": None, "calls": []}

    def forward(request):
        delivery["calls"].append((request.method, request.url.path))
        mode = delivery["mode"]
        if mode == "offline":
            raise httpx.ConnectError("Disconnected", request=request)
        if mode == "before_commit" and request.method == "POST":
            raise httpx.ConnectError("Disconnected before provider accepted", request=request)
        if delivery["replay"] and request.url.path.endswith("/" + delivery["replay"]["id"]):
            return httpx.Response(200, json=delivery["replay"])
        remote = simulator.send(request)
        if mode == "after_commit" and request.method == "POST":
            assert remote.status_code == 201
            raise httpx.ReadTimeout("Provider committed but response was lost", request=request)
        return remote

    with httpx.Client(base_url="http://external", transport=httpx.MockTransport(forward)) as http:
        adapter = ExternalTicketClient(http, SERVICE)
        with httpx.Client(base_url="http://pms", transport=httpx.MockTransport(pms.send)) as pms_http:
            app = create_web(database, PmsClient(pms_http, TOKEN), request_clock=now,
                             external_client=adapter, external_hotels=[CEDAR])
            make_worker = lambda: ExternalServiceRequestProvider(database, None, demo, now, client=adapter)
            yield app, simulator, make_worker, delivery, clock, path


def auth(token=SERVICE, hotel=CEDAR):
    return {"Authorization": f"Bearer {token}", "X-Hotel-Id": hotel}


def remote_change(simulator, snapshot, status, **values):
    return checked(simulator.post(f'{REMOTE}/{snapshot["id"]}/changes', headers=auth(OPERATOR), json={
        "expected_version": snapshot["version"], "status": status, **values,
    }))


def test_lost_response_reconciles_single_registration_after_restart(external, database, demo):
    app, simulator, worker, delivery, clock, path = external
    guest = signed_in(app)
    delivery["mode"] = "after_commit"
    draft = new_draft(guest, category="housekeeping")
    pending = checked(confirm(guest, draft, "lost-confirm"), 202)
    request_id = pending["id"]
    assert pending["status"] == "pending_reconciliation"
    assert pending["idempotency_key"] == "lost-confirm"
    assert pending["synchronization"]["last_confirmed_at"] is None
    assert "Awaiting provider confirmation" in guest.get(pending["url"]).text
    assert request_id in {item["id"] for item in checked(guest.get(
        BASE, params={"status": "pending_reconciliation"}))}
    assert delivery["calls"] == [("GET", f"{REMOTE}/by-operation/{request_id}"), ("POST", REMOTE)]
    with database.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events).filter_by(
            service_request_id=request_id, action="register")) == 0

    # Restart the simulator over its durable database, then simulate worker and API retries.
    restarted = create_simulator(path, demo, SERVICE, OPERATOR)
    remote = checked(TestClient(restarted).get(f"{REMOTE}/by-operation/{request_id}", headers=auth()))
    assert remote["operation_id"] == request_id
    delivery["mode"] = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        polling = pool.submit(worker().tick)
        replay = pool.submit(confirm, guest, draft, "new-client-key")
        assert checked(replay.result())["id"] == request_id
        polling.result()
    assert checked(confirm(guest, draft, "lost-confirm"))["status"] == "new"
    assert delivery["calls"].count(("POST", REMOTE)) == 1
    assert simulator.get(f'{REMOTE}/{remote["id"]}', headers=auth(hotel=BIRCH)).status_code == 404
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 1
    with database.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(requests).filter_by(draft_id=draft["draft_id"])) == 1
        assert conn.scalar(select(func.count()).select_from(events).filter_by(
            service_request_id=request_id, action="register")) == 1


def test_external_assignments_latest_snapshot_and_notifications(external, database):
    app, simulator, worker, delivery, clock, _ = external
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    tech, other_tech = signed_in(app, "tech-cedar"), signed_in(app, "tech-cedar-other")
    birch = signed_in(app, "desk-birch", BIRCH)
    item = checked(confirm(guest, new_draft(guest, category="housekeeping"), "external-lifecycle"), 201)
    assert item["status"] == "new" and item["allowed_actions"] == []
    assert birch.get(entity(item)).status_code == tech.get(entity(item)).status_code == 404
    assert checked(change(desk, item, "assign", assignee_id="tech-cedar"), 409)["code"] == "external_workflow"
    view = checked(desk.get(entity(item)))
    external_id = view["provider_ref"]
    current = checked(simulator.get(f"{REMOTE}/{external_id}", headers=auth()))
    assert simulator.post(f"{REMOTE}/{external_id}/changes", headers=auth(), json={
        "expected_version": 1, "status": "DISPATCHED", "assignee_id": "tech-cedar",
    }).status_code == 401

    clock[0] += timedelta(minutes=1)
    assigned = remote_change(simulator, current, "DISPATCHED", assignee_id="tech-cedar")
    worker().tick()
    accepted = checked(tech.get(entity(item)))
    assert accepted["status"] == "assigned" and accepted["assignee_id"] == "tech-cedar"
    assert "assign" in accepted["milestones"]
    assert other_tech.get(entity(item)).status_code == 404

    clock[0] += timedelta(minutes=1)
    working = remote_change(simulator, assigned, "WORKING", assignee_id="tech-cedar-other")
    worker().tick()
    assert tech.get(entity(item)).status_code == 404
    before = checked(other_tech.get(entity(item)))
    assert before["status"] == "in_progress" and "start" in before["milestones"]
    assert "assignee_id" not in checked(guest.get(entity(item)))

    delivery["replay"] = assigned
    worker().tick()
    delivery["replay"] = None
    worker().tick()
    assert checked(other_tech.get(entity(item))) == before
    assert tech.get(entity(item)).status_code == 404

    clock[0] += timedelta(minutes=1)
    fixed = remote_change(simulator, working, "FIXED", public_comment="Cooling restored.")
    closed = remote_change(simulator, fixed, "ARCHIVED")
    worker().tick()
    worker().tick()
    view = checked(desk.get(entity(item)))
    assert (view["status"], view["provider_version"], view["public_comment"]) == (
        "closed", closed["version"], "Cooling restored.")
    assert view["milestones"]["resolve"] == view["updated_at"]
    with database.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events).filter_by(
            service_request_id=item["id"], action="external_sync")) == 3
    notify = NotificationWorker(database, clock=lambda: clock[0])
    notify.tick()
    notify.tick()
    assert [notice["rule"] for notice in notices(guest, item)] == ["resolved"]

    delivery["mode"] = "offline"
    worker().tick()
    stale = checked(guest.get(entity(item)))
    assert stale["status"] == "closed"
    assert stale["synchronization"] == {"state": "stale", "last_confirmed_at": view["updated_at"]}
    assert "Last confirmed update" in guest.get(item["url"]).text
    assert "Synchronization delayed" in guest.get(item["url"]).text
    clock[0] += timedelta(seconds=5)
    delivery["mode"] = None
    worker().tick()
    assert checked(guest.get(entity(item)))["synchronization"]["state"] == "current"


def test_external_retry_after_missing_operation_and_internal_hotel(external, database):
    app, simulator, worker, delivery, clock, _ = external
    guest = signed_in(app)
    draft = new_draft(guest, category="housekeeping")
    delivery["mode"] = "before_commit"
    item = checked(confirm(guest, draft, "before-commit"), 202)
    assert simulator.get(f'{REMOTE}/by-operation/{item["id"]}', headers=auth()).status_code == 404
    delivery["mode"] = "offline"
    clock[0] += timedelta(minutes=31)
    notify = NotificationWorker(database, clock=lambda: clock[0])
    desk = signed_in(app, "desk-cedar")
    notify.tick()
    assert not notices(desk, item)

    birch = signed_in(app, "guest-birch", BIRCH)
    draft_birch = new_draft(birch, reservation_id="res-birch-1", category="housekeeping")
    ticket = checked(confirm(birch, draft_birch, "internal-birch"), 201)
    birch_desk = signed_in(app, "desk-birch", BIRCH)
    assert "assign" in checked(birch_desk.get(entity(ticket)))["allowed_actions"]
    assert checked(change(birch_desk, ticket, "assign", assignee_id="tech-birch"))["status"] == "assigned"

    delivery["mode"] = None
    worker().tick()
    operation = f'{REMOTE}/by-operation/{item["id"]}'
    created = checked(simulator.get(operation, headers=auth()))
    payload = {name: created[name] for name in ("type", "category", "place_id", "description", "priority",
                                               "owner_kind", "owner_id", "reservation_id")}
    headers = dict(auth(), **{"Idempotency-Key": item["id"]})
    assert checked(simulator.post(REMOTE, headers=headers, json=payload)) == created
    assert simulator.post(REMOTE, headers=headers,
                          json=dict(payload, description="different")).status_code == 409
    assert checked(guest.get(entity(item)))["status"] == "new"
    clock[0] += timedelta(minutes=31)
    notify.tick()
    assert not notices(desk, item)
    worker().tick()
    notify.tick()
    assert [notice["rule"] for notice in notices(desk, item)] == ["overdue_assign"]


def test_external_dialog_handoff_displays_pending_then_status(external):
    app, simulator, worker, delivery, _, _ = external
    guest = signed_in(app)
    conversation, headers = thread(guest)
    delivery["mode"] = "after_commit"
    pending = ask(guest, conversation, headers, "Please connect me to reception.")
    assert "awaiting provider confirmation" in pending["message"]
    item = pending["service_request"]
    delivery["mode"] = None
    worker().tick()
    status = ask(guest, conversation, headers, f'What is the status of {item["number"]}?')
    assert status["service_request"]["status"] == "new"
    assert delivery["calls"].count(("POST", REMOTE)) == 1
