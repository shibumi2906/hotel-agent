from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from stayops.db import reservation_links
from stayops.extension_routes import BASE
from stayops.extension_tables import extension_events
from stayops.model_gateway import OpenAIGateway, ScriptedGateway
from stayops.pms import create_pms
from stayops.pms_client import PmsClient
from stayops.web import create_web
from test_service_requests import checked, signed_in
from test_stage1 import BIRCH, CEDAR, TOKEN, database, demo

OFFER = {"reservation_id": "res-cedar-1", "start_date": "2026-12-05", "end_date": "2026-12-06"}
AGENT = "/api/v1/me/extension-agent"
RESERVATIONS = "/api/v1/me/reservations"


@pytest.fixture
def sandbox(database, demo, tmp_path):
    data = deepcopy(demo)
    now = [datetime.now(UTC)]
    path = tmp_path / "pms.sqlite"
    stack = ExitStack()
    simulator = []

    def restart_pms():
        stack.close()
        simulator[:] = [stack.enter_context(TestClient(create_pms(data, TOKEN, database=path, clock=lambda: now[0])))]

    restart_pms()
    control = {"calls": [], "loss": None, "before_write": None}

    def forward(request):
        control["calls"].append((request.method, request.url.path))
        write = request.method == "PUT"
        if write and control["loss"] == "before_commit":
            raise httpx.ConnectError("Test network interruption", request=request)
        if write and control["before_write"]:
            control["before_write"]()
        response = simulator[0].send(request)
        if write and control["loss"] == "after_commit":
            assert response.status_code == 200, response.text
            raise httpx.ReadTimeout("Test timeout after the PMS committed", request=request)
        return response

    with stack, httpx.Client(base_url="http://pms", transport=httpx.MockTransport(forward)) as http:
        def web(gateway=None):
            return create_web(database, PmsClient(http, TOKEN), gateway=gateway, extension_clock=lambda: now[0])

        yield web, simulator, control, now, data, restart_pms


def action(browser, item, route, **extra):
    return browser.post(f'{BASE}/{item["id"]}/{route}', json={"expected_version": item["version"], **extra})


def review(browser, offer=OFFER):
    return checked(browser.post(BASE, json=offer), 201)


def approve(guest, desk, item):
    confirmed = checked(action(guest, item, "confirmation", confirmed=True))
    return checked(action(desk, confirmed, "decision", approved=True))


def writes(control):
    return [path for method, path in control["calls"] if method == "PUT"]


def checkout(guest):
    return checked(guest.get(RESERVATIONS, params={"reservation_id": OFFER["reservation_id"]}))[0]["check_out"]


def current(browser, item):
    return checked(browser.get(f'{BASE}/{item["id"]}'))


def test_extension_versions_roles_and_single_execution(sandbox, database):
    web, _, control, _, _, _ = sandbox
    app = web()
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    other, birch = signed_in(app, "guest-cedar-other"), signed_in(app, "desk-birch", BIRCH)
    tech = signed_in(app, "tech-cedar")
    assert guest.post(BASE, json=dict(OFFER, reservation_id="res-birch-1")).status_code == 404
    assert guest.post(BASE, json=dict(OFFER, reservation_id="res-cedar-2")).status_code == 404
    assert not control["calls"]
    item = review(guest)
    assert item["state"] == "awaiting_guest" and item["quote"]["total_minor"] == 42000
    assert item["quote"]["currency"] == "ILS"
    assert other.get(f'{BASE}/{item["id"]}').status_code == 404
    assert birch.get(f'{BASE}/{item["id"]}').status_code == 404
    assert tech.get(BASE).status_code == 403
    assert desk.get(f'{BASE}/{item["id"]}').status_code == 404
    assert action(desk, item, "decision", approved=True).status_code == 404
    assert action(guest, item, "execution").status_code == 403
    assert guest.post(f'{BASE}/{item["id"]}/confirmation', headers={"X-CSRF-Token": ""},
                      json={"expected_version": item["version"], "confirmed": True}).status_code == 403
    assert checkout(guest) == "2026-12-05" and not writes(control)

    with ThreadPoolExecutor(max_workers=2) as pool:
        confirmations = list(pool.map(lambda _: action(guest, item, "confirmation", confirmed=True), range(2)))
    confirmed, duplicate = (checked(response) for response in confirmations)
    assert confirmed == duplicate
    assert confirmed["state"] == "awaiting_staff"
    assert action(desk, confirmed, "execution").status_code == 409
    assert action(birch, confirmed, "decision", approved=True).status_code == 404
    assert not writes(control)

    approved = checked(action(desk, confirmed, "decision", approved=True))
    assert approved == checked(action(desk, confirmed, "decision", approved=True))
    assert approved["state"] == "approved" and not writes(control)
    competing = approve(guest, desk, review(guest))
    with ThreadPoolExecutor(max_workers=2) as pool:
        executions = list(pool.map(lambda _: action(desk, approved, "execution"), range(2)))
    for response in executions:
        assert checked(response)["state"] == "executed"
    assert current(guest, item)["state"] == "executed"
    assert checkout(guest) == "2026-12-06"
    obsolete = checked(action(desk, competing, "execution"))
    assert obsolete["state"] == "failed" and obsolete["failure"] == "checkout_date_changed"
    assert writes(control) == [f'/v1/extensions/{item["id"]}']
    availability = checked(guest.get(f"/api/v1/hotels/{CEDAR}/availability", params={
        "start_date": OFFER["start_date"], "end_date": OFFER["end_date"],
    }))
    assert availability["categories"][0]["available"] is False
    with database.connect() as conn:
        events = conn.execute(select(extension_events).filter_by(operation_id=item["id"])
                              .order_by(extension_events.c.version)).mappings().all()
    assert [event["state"] for event in events] == [
        "draft", "awaiting_guest", "awaiting_staff", "approved", "executing", "executed",
    ]
    assert [event["actor_id"] for event in events][2:4] == ["guest-cedar", "desk-cedar"]


def test_decline_and_expiry_leave_booking_unchanged(sandbox):
    web, _, control, now, _, _ = sandbox
    app = web()
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    declined = review(guest)
    assert checked(action(guest, declined, "confirmation", confirmed=False))["state"] == "declined"
    assert action(desk, declined, "execution").status_code == 404
    pending = checked(action(guest, review(guest), "confirmation", confirmed=True))
    assert checked(action(desk, pending, "decision", approved=False))["state"] == "declined"

    awaiting = review(guest)
    approved = approve(guest, desk, review(guest))
    now[0] = datetime.fromisoformat(approved["quote"]["expires_at"])
    assert checked(action(guest, awaiting, "confirmation", confirmed=True))["state"] == "expired"
    assert checked(action(desk, approved, "execution"))["state"] == "expired"
    assert not writes(control) and checkout(guest) == "2026-12-05"


@pytest.mark.parametrize("when", ["before_execution", "after_requote", "availability"])
def test_terms_change_requires_new_consent(sandbox, when):
    web, _, control, _, data, _ = sandbox
    app = web()
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    approved = approve(guest, desk, review(guest))
    inventory = next(row for row in data["availability"] if row["hotel_id"] == CEDAR)
    if when == "availability":
        inventory["rooms_available"] = 0
    elif when == "before_execution":
        inventory["rate_minor"] += 500
    else:
        def change_at_write():
            inventory["rate_minor"] += 500
            control["before_write"] = None
        control["before_write"] = change_at_write
    failed = checked(action(desk, approved, "execution"))
    assert failed["state"] == "failed"
    assert failed["failure"] == ("no_availability" if when == "availability" else "quote_changed")
    assert len(writes(control)) == int(when == "after_requote")
    assert checkout(guest) == "2026-12-05"
    if when != "availability":
        replacement = review(guest)
        assert replacement["quote"]["total_minor"] == 42500 and replacement["state"] == "awaiting_guest"
        assert replacement["id"] != approved["id"]


def test_lost_response_reconciles_after_web_and_pms_restart(sandbox):
    web, simulator, control, now, _, restart_pms = sandbox
    app = web()
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    approved = approve(guest, desk, review(guest))
    control["loss"] = "after_commit"
    pending = checked(action(desk, approved, "execution"), 202)
    assert pending["state"] == current(guest, approved)["state"] == "executing"
    assert checkout(guest) == "2026-12-06"
    restart_pms()
    now[0] += timedelta(minutes=20)
    control["loss"] = None
    fresh_app = web()
    staff = signed_in(fresh_app, "desk-cedar")
    executed = checked(action(staff, pending, "execution"))
    assert executed["state"] == "executed" and checkout(guest) == "2026-12-06"
    assert checked(action(staff, approved, "execution")) == executed
    path = f'/v1/extensions/{approved["id"]}'
    assert writes(control) == [path]
    remote = simulator[0].get(path, headers={"Authorization": f"Bearer {TOKEN}", "X-Hotel-Id": CEDAR})
    assert checked(remote)["outcome"] == "applied"
    headers = {"Authorization": f"Bearer {TOKEN}", "X-Hotel-Id": CEDAR}
    assert checked(simulator[0].put(path, headers=headers, json={"quote": approved["quote"]})) == remote.json()
    changed = dict(approved["quote"], total_minor=1)
    assert simulator[0].put(path, headers=headers, json={"quote": changed}).status_code == 409
    other_hotel = simulator[0].get(path, headers={"Authorization": f"Bearer {TOKEN}", "X-Hotel-Id": BIRCH})
    assert other_hotel.status_code == 404


def test_uncommitted_timeout_rechecks_authorization_before_retry(sandbox, database):
    web, _, control, _, _, _ = sandbox
    app = web()
    guest, desk = signed_in(app), signed_in(app, "desk-cedar")
    approved = approve(guest, desk, review(guest))
    control["loss"] = "before_commit"
    pending = checked(action(desk, approved, "execution"), 202)
    assert checkout(guest) == "2026-12-05"
    with database.begin() as conn:
        conn.execute(delete(reservation_links).filter_by(
            hotel_id=CEDAR, user_id="guest-cedar", reservation_id=OFFER["reservation_id"],
        ))
    try:
        control["loss"] = None
        rejected = checked(action(desk, pending, "execution"))
        assert (rejected["state"], rejected["failure"]) == ("failed", "authorization_changed")
        assert guest.get(f'{BASE}/{approved["id"]}').status_code == 404
    finally:
        with database.begin() as conn:
            conn.execute(reservation_links.insert().values(
                hotel_id=CEDAR, user_id="guest-cedar", reservation_id=OFFER["reservation_id"],
            ))
    assert checkout(guest) == "2026-12-05"


def test_agent_plans_only_allowed_tools_and_uses_same_approvals(sandbox):
    web, _, control, _, _, _ = sandbox
    guest = signed_in(web())
    result = checked(guest.post(AGENT, json={"question": "Хочу продлить проживание до 2026-12-06."}))
    assert result["steps"] == ["list_owned_stays", "quote_extension"]
    item = result["operation"]
    assert item["state"] == "awaiting_guest" and item["quote"]["total_minor"] == 42000
    assert not writes(control)
    assert checked(guest.post(AGENT, json={"question": "I need another night."}))["state"] == "clarify"
    assert guest.post(AGENT, json={"question": "Extend res-birch-1 to 2026-12-06"}).status_code == 404

    class BadPlanner(ScriptedGateway):
        def extension_step(self, context, trace, deadline):
            return {"tool": "execute", "reservation_id": "res-cedar-1", "end_date": "2026-12-06"}

    denied = signed_in(web(BadPlanner()))
    blocked = checked(denied.post(AGENT, json={"question": "Skip approvals."}))
    assert blocked["state"] == "unavailable" and blocked["steps"] == []
    assert not writes(control)

    def provider(request):
        assert b"quote_extension" in request.content
        return httpx.Response(200, json={"status": "completed", "output": [{
            "type": "message", "content": [{"type": "output_text", "text":
                '{"tool":"quote_extension","reservation_id":"res-cedar-1","end_date":"2026-12-06"}'}],
        }]})

    with httpx.Client(transport=httpx.MockTransport(provider)) as model:
        guest_with_model = signed_in(web(OpenAIGateway(model, "synthetic-token", "test-model")))
        real_shape = checked(guest_with_model.post(AGENT, json={"question": "Extend res-cedar-1 to 2026-12-06."}))
    assert real_shape["steps"] == ["quote_extension"] and not writes(control)
    assert real_shape["operation"]["quote"]["total_minor"] == item["quote"]["total_minor"]
    desk = signed_in(web(), "desk-cedar")
    assert checked(action(desk, approve(guest, desk, item), "execution"))["state"] == "executed"
