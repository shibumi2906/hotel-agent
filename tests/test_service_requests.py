from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from stayops.service_requests import ServiceRequestProvider
from test_knowledge_dialog import ask, thread
from test_stage1 import BIRCH, CEDAR, database, demo, login, portal

BASE = "/api/v1/service-requests"
DRAFTS = "/api/v1/service-request-drafts"
DETAILS = {"category": "hvac", "place_id": None, "description": "The room is warm."}


def signed_in(app, user="guest-cedar", hotel=CEDAR):
    browser = TestClient(app)
    response = login(browser, hotel, user)
    assert response.status_code == 200, response.text
    browser.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return browser


def checked(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def new_draft(guest, **overrides):
    return checked(guest.post(DRAFTS, json={"reservation_id": "res-cedar-1", **DETAILS, **overrides}), 201)


def confirm(guest, draft, key, **overrides):
    return guest.post(BASE, headers={"Idempotency-Key": key}, json={
        "draft_id": draft["draft_id"], "draft_version": draft["draft_version"], "confirmed": True, **overrides,
    })


def change(browser, item, action, **extra):
    return browser.post(BASE + f'/{item["id"]}/transitions', json={
        "action": action, "expected_version": item["version"], **extra,
    })


def finish(desk, tech, item, close=False):
    item = checked(change(desk, item, "assign", assignee_id="tech-cedar"))
    item = checked(change(tech, item, "accept"))
    item = checked(change(tech, item, "comment", staff_comment="Internal inspection detail"))
    item = checked(change(tech, item, "resolve", result="Cooling restored."))
    return checked(change(desk, item, "close")) if close else item


def reopen(guest, item, key, comment="The room is warm again."):
    return guest.post(BASE + f'/{item["id"]}/reopen-requests', headers={"Idempotency-Key": key},
                      json={"cycle": item["cycle"], "comment": comment})


def entity(item):
    return BASE + "/" + item["id"]


def decision_path(item, reopen_item):
    return entity(item) + "/reopen-requests/" + reopen_item["id"] + "/decision"


@pytest.fixture
def clock(monkeypatch):
    now = [datetime.fromisoformat("2026-12-02T23:55:00+00:00")]
    monkeypatch.setattr(ServiceRequestProvider, "now", lambda _provider: int(now[0].timestamp() * 1000))
    return now


def test_fr05_draft_version_expiry_active_scope_and_retry(portal, clock):
    app = portal[0].app
    guest = signed_in(app)
    other = signed_in(app, "guest-cedar-other")
    assert guest.get("/").status_code == 200
    assert guest.post(DRAFTS, json={"reservation_id": "res-birch-1", **DETAILS}).status_code == 404
    assert other.post(DRAFTS, json={"reservation_id": "res-cedar-2", **DETAILS}).status_code == 409
    first = new_draft(guest)
    path = DRAFTS + "/" + first["draft_id"]
    assert first["place_id"] == "room-302"
    clock[0] += timedelta(minutes=1)
    assert checked(guest.get(path)) == first
    assert checked(guest.put(path, json={**DETAILS, "expected_version": 1})) == first
    assert confirm(guest, first, "absent-consent", confirmed=False).status_code == 422
    assert guest.post(BASE, headers={"X-CSRF-Token": "", "Idempotency-Key": "missing-csrf"}, json={
        "draft_id": first["draft_id"], "draft_version": 1, "confirmed": True,
    }).status_code == 403
    second = checked(guest.put(path, json={**DETAILS, "expected_version": 1, "description": "Hot air."}))
    assert second["draft_version"] == 2 and second["expires_at"] != first["expires_at"]
    assert confirm(guest, first, "stale-first").status_code == 409
    assert confirm(other, second, "foreign-draft").status_code == 404
    clock[0] = datetime.fromisoformat(second["expires_at"])
    assert checked(confirm(guest, second, "expired"), 409)["code"] == "draft_expired"
    third = checked(guest.put(path, json={**DETAILS, "expected_version": 2, "description": "Hot air."}))
    assert third["draft_version"] == 3
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda key: confirm(guest, third, key), ["concurrent-a", "concurrent-b"]))
    assert sorted(response.status_code for response in results) == [200, 201]
    assert results[0].json() == results[1].json()
    item = results[0].json()
    assert guest.get(item["url"]).status_code == 200
    clock[0] += timedelta(hours=2)
    assert checked(confirm(guest, third, "concurrent-a")) == item
    assert checked(confirm(guest, third, "brand-new-key"))["id"] == item["id"]
    assert checked(confirm(guest, first, "concurrent-a"), 409)["code"] == "idempotency_conflict"
    admin = signed_in(app, "admin-cedar")
    events = checked(admin.get("/api/v1/request-events"))["events"]
    assert [event["action"] for event in events if event["service_request_id"] == item["id"]] == ["register"]


def test_confirmation_rolls_back_if_event_fails(portal, monkeypatch):
    guest = signed_in(portal[0].app)
    draft = new_draft(guest, description="Rollback verification")
    original = ServiceRequestProvider.event

    def fail(*_args, **_kwargs):
        raise RuntimeError("test failure while recording the event")

    monkeypatch.setattr(ServiceRequestProvider, "event", fail)
    with pytest.raises(RuntimeError, match="test failure"):
        confirm(guest, draft, "rollback-test")
    assert all(row["description"] != "Rollback verification" for row in checked(guest.get(BASE)))
    monkeypatch.setattr(ServiceRequestProvider, "event", original)
    item = checked(confirm(guest, draft, "rollback-test"), 201)
    assert checked(confirm(guest, draft, "rollback-test")) == item


def test_fr07_lifecycle_concurrent_assignment_and_projections(portal):
    app = portal[0].app
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    tech, other_tech = signed_in(app, "tech-cedar"), signed_in(app, "tech-cedar-other")
    other_desk = signed_in(app, "desk-birch", BIRCH)
    item = checked(confirm(guest, new_draft(guest), "fr07"), 201)
    assert other_tech.get(entity(item)).status_code == other_desk.get(entity(item)).status_code == 404
    assert change(guest, item, "assign", assignee_id="tech-cedar").status_code == 403
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: change(desk, item, "assign", assignee_id="tech-cedar"), range(2)))
    assert sorted(response.status_code for response in results) == [200, 409]
    assigned = next(response.json() for response in results if response.status_code == 200)
    assert change(tech, assigned, "comment", public_comment="Not allowed").status_code == 403
    assert desk.get(item["url"]).status_code == 200
    done = finish(desk, tech, assigned, close=True)
    visible = checked(guest.get(entity(item)))
    assert visible["status"] == "closed" and visible["public_comment"] == "Cooling restored."
    assert "staff_comments" not in visible and "related_request_ids" not in visible
    assert done["staff_comments"] == ["Internal inspection detail"]


@pytest.mark.parametrize("priority, assignment, start, resolve", [
    ("normal", 30, 120, 240), ("high", 15, 45, 120), ("urgent", 5, 15, 60),
])
def test_fr11_sla_boundary_all_priorities(portal, clock, priority, assignment, start, resolve):
    app = portal[0].app
    guest, desk, tech = signed_in(app), signed_in(app, "desk-cedar"), signed_in(app, "tech-cedar")
    origin = clock[0]
    item = checked(confirm(guest, new_draft(guest), "sla-" + priority), 201)
    item = checked(change(desk, item, "change_priority", priority=priority, reason="SLA verification"))

    def boundary(name, delta):
        clock[0] = origin + timedelta(minutes=delta, milliseconds=-1)
        assert name not in checked(desk.get(entity(item)))["overdue"]
        clock[0] += timedelta(milliseconds=1)
        assert name in checked(desk.get(entity(item)))["overdue"]
        assert item["id"] in {row["id"] for row in checked(desk.get(BASE, params={"overdue": name}))}

    boundary("assign", assignment)
    item = checked(change(desk, item, "assign", assignee_id="tech-cedar"))
    boundary("start", start)
    item = checked(change(desk, item, "assign", assignee_id="tech-cedar-other"))
    assert "start" in item["overdue"]
    assert tech.get(entity(item)).status_code == 404
    item = checked(change(desk, item, "assign", assignee_id="tech-cedar"))
    item = checked(change(tech, item, "accept"))
    boundary("resolve", resolve)
    original_deadlines, first_events = item["deadlines"], item["milestones"]
    item = checked(change(desk, item, "assign", assignee_id="tech-cedar-other"))
    assert item["deadlines"] == original_deadlines and item["milestones"] == first_events
    assert item["overdue"] == ["resolve"]
    item = checked(change(desk, item, "change_priority", priority="normal", reason="Reassessment"))
    assert item["deadlines"]["start"] == original_deadlines["start"]
    assert item["deadlines"]["assign"] == original_deadlines["assign"]
    assert datetime.fromisoformat(item["deadlines"]["resolve"]) == origin + timedelta(minutes=240)


def test_fr11_grouping_utc_boundary_and_reopen_decisions(portal, clock):
    app = portal[0].app
    guest, desk, tech = signed_in(app), signed_in(app, "desk-cedar"), signed_in(app, "tech-cedar")
    birch = signed_in(app, "guest-birch", BIRCH)
    first = checked(confirm(guest, new_draft(guest), "group-first"), 201)
    clock[0] = clock[0].replace(minute=59, second=59)
    second = checked(confirm(guest, new_draft(guest, category=None), "group-second"), 201)
    isolated = checked(confirm(birch, new_draft(birch, reservation_id="res-birch-1"), "group-birch"), 201)
    clock[0] += timedelta(seconds=1)
    next_day = checked(confirm(guest, new_draft(guest), "group-next"), 201)
    assert checked(desk.get(entity(second)))["related_request_ids"] == []
    grouped = checked(change(desk, second, "classify", category="hvac"))
    assert first["id"] in grouped["related_request_ids"]
    assert next_day["id"] not in grouped["related_request_ids"] and isolated["id"] not in grouped["related_request_ids"]
    assert desk.get(entity(isolated)).status_code == 404
    finished = finish(desk, tech, grouped, close=True)
    pending = checked(reopen(guest, finished, "group-reopen"), 201)
    assert checked(reopen(guest, finished, "group-reopen")) == pending
    conflict = reopen(guest, finished, "group-new-key")
    assert checked(conflict, 409)["url"].endswith(pending["id"])
    path = decision_path(finished, pending)
    assert desk.post(path, json={"expected_version": 1, "decision": "reject"}).status_code == 422
    rejected = checked(desk.post(path, json={"expected_version": 1, "decision": "reject", "public_reason": "Room changed."}))
    assert rejected["status"] == "rejected" and checked(guest.get(entity(finished)))["status"] == "closed"
    assert desk.post(path, json={"expected_version": 2, "decision": "accept"}).status_code == 409
    assert checked(guest.get(path.removesuffix("/decision")))["public_reason"] == "Room changed."
    first = finish(desk, tech, first)
    related_before = checked(desk.get(entity(first)))["related_request_ids"]
    pending = checked(reopen(guest, first, "first-reopen"), 201)
    path = decision_path(first, pending)
    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = list(pool.map(lambda _: desk.post(path, json={"expected_version": 1, "decision": "accept"}), range(2)))
    assert sorted(response.status_code for response in decisions) == [200, 409]
    second_cycle = checked(desk.get(entity(first)))
    assert second_cycle["cycle"] == 2 and second_cycle["assignee_id"] is None
    assert second_cycle["related_request_ids"] == related_before
    assert grouped["id"] in second_cycle["related_request_ids"]
    finished = finish(desk, tech, second_cycle)
    pending = checked(reopen(guest, finished, "cycle2-reopen"), 201)
    direct = checked(change(desk, finished, "reopen", reason="Issue recurred"))
    assert direct["cycle"] == 3 and direct["reopen_requests"][-1]["status"] == "accepted"
    assert checked(guest.get(decision_path(finished, pending).removesuffix("/decision")))["status"] == "accepted"


def test_dialog_draft_assignee_status_and_reopen(portal, clock):
    app = portal[0].app
    guest, desk, tech = signed_in(app), signed_in(app, "desk-cedar"), signed_in(app, "tech-cedar")
    path, headers = thread(guest, csrf=guest.headers["X-CSRF-Token"])
    clarify = ask(guest, path, headers, "В номере что-то не работает")
    assert clarify["status"] == "clarification"
    draft = ask(guest, path, headers, "Кондиционер")["draft"]
    assert draft["category"] == "hvac" and draft["place_id"] == "room-302"
    revised = ask(guest, path, headers, "Уточнение: кондиционер дует тёплым воздухом")["draft"]
    assert revised["draft_id"] == draft["draft_id"] and revised["draft_version"] == 2
    assert confirm(guest, draft, "dialog-old").status_code == 409
    item = checked(confirm(guest, revised, "dialog-new"), 201)
    assert checked(confirm(guest, revised, "dialog-new")) == item
    assert sum(turn["result"].get("service_request", {}).get("id") == item["id"]
               for turn in checked(guest.get(path))) == 1
    same_day = ask(guest, path, headers, "Кондиционер снова не работает")
    related = checked(confirm(guest, same_day["draft"], "same-day-repeat"), 201)
    assert related["id"] in checked(desk.get(entity(item)))["related_request_ids"]
    clock[0] += timedelta(minutes=30)
    assert "assign" in checked(desk.get(entity(item)))["overdue"]
    reported_again = ask(guest, path, headers, "Кондиционер не работает")
    # The repeated complaint in the next UTC window belongs to its own group.
    next_item = checked(confirm(guest, reported_again["draft"], "reported-again"), 201)
    assert next_item["id"] not in checked(desk.get(entity(item)))["related_request_ids"]
    item = finish(desk, tech, item)
    status = ask(guest, path, headers, f'Какой статус заявки {item["number"]}?')
    assert status["service_request"]["public_comment"] == "Cooling restored."
    pending = checked(reopen(guest, item, "dialog-reopen"), 201)
    checked(desk.post(decision_path(item, pending), json={"expected_version": 1, "decision": "accept"}))
    assert checked(guest.get(entity(item)))["cycle"] == 2


def test_visitor_handoff_emergency_retry_and_manual_dialog(portal):
    app = portal[0].app
    visitor, stranger = TestClient(app), TestClient(app)
    desk, foreign = signed_in(app, "desk-cedar"), signed_in(app, "desk-birch", BIRCH)
    path, headers = thread(visitor)
    offer = ask(visitor, path, headers, "There's a fire and smoke.")
    assert offer["urgent"] and "102" in offer["message"] and "extension 0" in offer["message"]
    route = path.removesuffix("/messages") + "/handoffs"
    body = {"reason": "Fire and smoke", "confirmed": True}
    key = dict(headers, **{"Idempotency-Key": "visitor-fire"})
    assert stranger.post(route, json=body, headers=key).status_code == 401
    assert visitor.post(route, json=body, headers={"Idempotency-Key": "visitor-fire"}).status_code == 403
    item = checked(visitor.post(route, json=body, headers=key), 201)
    assert item["type"] == "escalation" and item["priority"] == "urgent"
    assert checked(visitor.post(route, json=body, headers=key)) == item
    staff_view = checked(desk.get(entity(item)))
    assert staff_view["handoff"]["original_question"] == "There's a fire and smoke."
    assert "handoff" not in item and foreign.get(entity(item) + "/conversation").status_code == 404
    assert visitor.get(item["url"]).status_code == 200
    item = checked(change(desk, staff_view, "assign", assignee_id="desk-cedar"))
    item = checked(change(desk, item, "accept"))
    checked(desk.post(entity(item) + "/conversation/takeover"))
    assert ask(visitor, path, headers, "Во сколько завтрак?")["status"] == "staff_handling"
    checked(desk.post(entity(item) + "/conversation-replies", json={"text": "Reception has your message."}))
    assert checked(visitor.get(path))[-1]["result"]["author"] == "reception"
    checked(desk.post(entity(item) + "/conversation/resume"))
    assert ask(visitor, path, headers, "Во сколько завтрак?")["status"] == "answered"
