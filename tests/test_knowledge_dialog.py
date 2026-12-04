from datetime import UTC, datetime

import httpx
from fastapi.testclient import TestClient

from stayops.knowledge import Knowledge
from stayops.model_gateway import ModelUnavailable, OpenAIGateway
from stayops.pms_client import PmsClient
from stayops.web import create_web
from test_stage1 import BIRCH, CEDAR, database, demo, login, portal


def thread(browser, hotel=CEDAR, csrf=None):
    response = browser.post("/api/v1/conversations", json={"hotel_id": hotel},
                            headers={"X-CSRF-Token": csrf} if csrf else {})
    assert response.status_code == 201, response.text
    data = response.json()
    return f'/api/v1/conversations/{data["id"]}/messages', {"X-CSRF-Token": data["csrf_token"]}


def ask(browser, path, headers, question):
    response = browser.post(path, headers=headers, json={"text": question})
    assert response.status_code == 200, response.text
    return response.json()


def test_public_exact_faq_cites_and_guest_login_isolates_history(portal):
    browser, calls, _failure = portal
    path, headers = thread(browser)
    assert browser.post(path, json={"text": "What time is breakfast?"}).status_code == 403
    result = ask(browser, path, headers, "Во сколько завтрак?")
    assert result["status"] == "answered"
    assert result["message"].startswith("С 07:00")
    assert result["sources"] == [
        {"id": "breakfast-cedar-v1-ru", "version": 1, "url": "/knowledge/breakfast-cedar-v1-ru"},
    ]
    assert browser.get(result["sources"][0]["url"]).status_code == 200
    assert browser.get("/knowledge/parking-cedar-v1-en-policy").status_code == 404
    assert browser.get(path).json()[0]["question"] == "Во сколько завтрак?"
    assert not calls
    assert login(browser).status_code == 200
    assert browser.get(path).status_code == 404


def test_guest_retrieval_and_cross_hotel_source_filtering(portal):
    browser, _, _ = portal
    identity = login(browser).json()
    path, headers = thread(browser, csrf=identity["csrf_token"])
    result = ask(browser, path, headers, "Where can I park my car?")
    assert result["status"] == "answered"
    assert "north lot" in result["message"]
    assert all("birch" not in ref["id"] for ref in result["sources"])
    assert browser.get("/knowledge/parking-birch-v1-en-policy").status_code == 404
    ru = ask(browser, path, headers, "Где оставить машину?")
    assert "Северная" in ru["message"]
    assert ru["sources"][0]["id"] == "parking-cedar-v1-ru-policy"


def test_lexical_and_hybrid_are_queryable_independently(database):
    search = Knowledge(database)
    today = datetime.now(UTC).date()
    lexical = search.search(CEDAR, "guest", "parking", "en", today, mode="lexical")
    hybrid = search.search(CEDAR, "guest", "Где оставить машину?", "ru", today, mode="hybrid")
    assert any(row["id"] == "parking-cedar-v1-en-policy" for row in lexical)
    assert any(row["id"] == "parking-cedar-v1-ru-policy" for row in hybrid)
    assert not search.search(CEDAR, "visitor", "parking", "en", today)


def test_publication_validate_preview_replace_withdraw_and_hotel_scope(portal):
    browser, _, _ = portal
    csrf = {"X-CSRF-Token": login(browser, username="admin-cedar").json()["csrf_token"]}
    upload = "/api/v1/knowledge/imports"
    params = {"kind": "faq_csv", "language": "en", "visibility": "public", "source_key": "breakfast-cedar"}
    valid = {"file": ("breakfast.csv", b"question,answer\nWhat time is breakfast?,08:00 to 10:00\n")}
    preview = browser.post(upload, headers=csrf, data=params, files=valid)
    assert preview.status_code == 201, preview.text
    version = preview.json()
    assert (version["version"], version["status"]) == (2, "preview")
    assert browser.get("/knowledge/breakfast-cedar-v1-en").status_code == 200
    assert browser.get(f'/knowledge/{version["id"]}-1').status_code == 404
    assert browser.post(upload, headers=csrf, data=params, files={
        "file": ("invalid.csv", b"wrong,fields\nx,y")
    }).status_code == 422
    publish = f'/api/v1/knowledge/versions/{version["id"]}/publish'
    birch = login(browser, BIRCH, "admin-birch").json()
    assert browser.post(publish, headers={"X-CSRF-Token": birch["csrf_token"]}).status_code == 404
    cedar = login(browser, username="admin-cedar").json()
    csrf = {"X-CSRF-Token": cedar["csrf_token"]}
    assert browser.post(publish, headers=csrf).status_code == 200
    assert browser.get("/knowledge/breakfast-cedar-v1-en").status_code == 404
    assert browser.get(f'/knowledge/{version["id"]}-1').status_code == 200
    withdraw = f'/api/v1/knowledge/versions/{version["id"]}/withdraw'
    assert browser.post(withdraw, headers=csrf).json()["status"] == "withdrawn"
    assert browser.get(f'/knowledge/{version["id"]}-1').status_code == 404
    guest = login(browser).json()
    assert browser.post(upload, headers={"X-CSRF-Token": guest["csrf_token"]},
                        data=params, files=valid).status_code == 403


def test_pms_owner_outage_and_request_handoff_without_claiming_creation(portal):
    browser, calls, failure = portal
    identity = login(browser).json()
    path, headers = thread(browser, csrf=identity["csrf_token"])
    foreign = ask(browser, path, headers, "Show my reservation res-birch-1")
    absent = ask(browser, path, headers, "Show my reservation res-missing")
    assert foreign["message"] == absent["message"]
    assert not calls
    quote = ask(browser, path, headers, "Can I extend to 2026-12-06?")
    assert quote["data"]["total_minor"] == 42000
    assert quote["data"]["reservation_id"] == "res-cedar-1"
    failure["mode"] = "status"
    assert ask(browser, path, headers, "Show my booking")["status"] == "unavailable"
    service = ask(browser, path, headers, "The air conditioner is broken.")
    assert service["next_action"] == "offer_handoff"
    assert "data" not in service


def test_real_gateway_config_does_not_grant_tools():
    def reply(request):
        import json

        body = json.loads(request.content)
        assert body["store"] is False
        assert "tools" not in body
        assert body["text"]["format"]["strict"] is True
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": '{"intent":"handoff"}'}]}
        ], "usage": {"input_tokens": 10, "output_tokens": 4}})

    trace = []
    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        created = OpenAIGateway(http, "test-only", "synthetic-test").route("Contact reception", trace)
    assert created.intent == "handoff"
    assert trace[0].input_tokens == 10


def test_model_outage_does_not_disable_exact_faq(database):
    class UnavailableGateway:
        def route(self, *_args):
            raise ModelUnavailable

    def no_pms(_request):
        raise AssertionError("Knowledge routes should not query PMS")

    with httpx.Client(base_url="http://pms", transport=httpx.MockTransport(no_pms)) as http:
        with TestClient(create_web(database, PmsClient(http, "test"), gateway=UnavailableGateway())) as browser:
            path, headers = thread(browser)
            exact = ask(browser, path, headers, "Во сколько завтрак?")
            assert exact["status"] == "answered"
            assert exact["sources"][0]["id"] == "breakfast-cedar-v1-ru"
            degraded = ask(browser, path, headers, "What are the hotel services?")
            assert (degraded["status"], degraded["next_action"]) == ("unavailable", "offer_handoff")


def test_real_gateway_grounding_and_outage_with_mock_transport(database):
    import json

    outcome = "valid"

    def response(request):
        if outcome == "outage":
            return httpx.Response(503)
        body = json.loads(request.content)
        assert "tools" not in body and body["store"] is False
        if body["text"]["format"]["name"] == "RouteProposal":
            content = {"intent": "knowledge"}
        else:
            data = json.loads(body["input"])
            permitted = {row["id"] for row in data["sources"]}
            assert "parking-birch-v1-en-policy" not in permitted
            assert "parking-cedar-v1-en-policy" in permitted
            source = "parking-cedar-v1-en-policy" if outcome == "valid" else "parking-birch-v1-en-policy"
            content = {"message": "The north lot is free for registered guests.", "sources": [source], "uncertainty": "none"}
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(content)}]},
        ]})

    with httpx.Client(transport=httpx.MockTransport(response)) as model:
        with TestClient(create_web(database, None, gateway=OpenAIGateway(model, "test-only", "synthetic-test"))) as browser:
            guest = login(browser).json()
            path, headers = thread(browser, csrf=guest["csrf_token"])
            question = "Where can I park my car?"
            assert ask(browser, path, headers, question)["sources"][0]["id"] == "parking-cedar-v1-en-policy"
            outcome = "foreign_citation"
            assert not ask(browser, path, headers, question)["sources"]
            outcome = "outage"
            assert ask(browser, path, headers, question)["status"] == "unavailable"
            assert ask(browser, path, headers, "Во сколько завтрак?")["status"] == "answered"


def test_conflicting_published_policies_offer_handoff(portal):
    browser, _, _ = portal
    admin = login(browser, username="admin-cedar").json()
    headers = {"X-CSRF-Token": admin["csrf_token"]}
    for source, text in (("garage-policy-one", "Garage parking is free."),
                         ("garage-policy-two", "Garage parking costs 100 ILS.")):
        response = browser.post("/api/v1/knowledge/imports", headers=headers, data={
            "kind": "document_markdown", "language": "en", "visibility": "guest", "source_key": source,
        }, files={"file": ("policy.md", ("# Garage parking\n" + text).encode())})
        assert response.status_code == 201, response.text
        assert browser.post(f'/api/v1/knowledge/versions/{response.json()["id"]}/publish', headers=headers).status_code == 200
    identity = login(browser).json()
    path, headers = thread(browser, csrf=identity["csrf_token"])
    answer = ask(browser, path, headers, "What are the garage parking fees?")
    assert answer["next_action"] == "offer_handoff" and not answer["sources"]


def test_fr01_faq_ambiguity_and_fr02_weak_match(portal):
    browser, _, _ = portal
    identity = login(browser, username="admin-cedar").json()
    headers = {"X-CSRF-Token": identity["csrf_token"]}
    options = (b"question,answer\nWhen is breakfast at the terrace?,08:00 local time.\n"
               b"When is breakfast at the restaurant?,07:00 local time.\n")
    response = browser.post("/api/v1/knowledge/imports", headers=headers, data={
        "kind": "faq_csv", "language": "en", "visibility": "public", "source_key": "breakfast-options-test",
    }, files={"file": ("options.csv", options)})
    assert response.status_code == 201, response.text
    assert browser.post(f'/api/v1/knowledge/versions/{response.json()["id"]}/publish', headers=headers).status_code == 200
    visitor = TestClient(browser.app)
    path, headers = thread(visitor)
    ambiguous = ask(visitor, path, headers, "When is breakfast?")
    assert ambiguous["status"] == "clarification" and len(ambiguous["faq_options"]) == 2
    picked = ask(visitor, path, headers, "2")
    assert picked["message"] == "08:00 local time." and len(picked["sources"]) == 1
    parking = ask(visitor, path, headers, "Where is guest parking?")
    assert parking["status"] == "clarification" and "directions" in parking["message"]
    assert ask(visitor, path, headers, "How do I get a parking code?")["next_action"] == "offer_handoff"


def test_fr03_choose_owned_reservation_and_fr06_cancellation_handoff(portal, database):
    from sqlalchemy import delete, insert
    from stayops.db import reservation_links

    browser, calls, _ = portal
    context = login(browser).json()
    path, headers = thread(browser, csrf=context["csrf_token"])
    second = {"hotel_id": CEDAR, "user_id": "guest-cedar", "reservation_id": "res-cedar-2"}
    with database.begin() as conn:
        conn.execute(insert(reservation_links).values(**second))
    try:
        choices = ask(browser, path, headers, "What are the cancellation terms for my reservation?")
        assert choices["next_action"] == "choose_reservation" and "res-cedar-2" in choices["message"] and not calls
        picked = ask(browser, path, headers, "res-cedar-2")
        assert picked["data"]["id"] == "res-cedar-2" and "18:00:00+02:00" in picked["message"]
        offer = ask(browser, path, headers, "Please cancel my booking res-cedar-2")
        assert offer["next_action"] == "offer_handoff"
        sent = ask(browser, path, headers, "Yes, please")
        item = sent["service_request"]
        assert item["type"] == "escalation"
        route = path.removesuffix("/messages") + "/handoffs"
        retry = browser.post(route, headers=dict(headers, **{"Idempotency-Key": "offer-" + offer["request_id"]}),
                             json={"reason": "Please cancel my booking res-cedar-2", "confirmed": True})
        assert retry.status_code == 200 and retry.json()["id"] == item["id"]
        assert login(browser, username="desk-cedar").status_code == 200
        staff = browser.get("/api/v1/service-requests/" + item["id"]).json()
        assert staff["handoff"]["facts"]["reservation_id"] == "res-cedar-2"
    finally:
        with database.begin() as conn:
            conn.execute(delete(reservation_links).filter_by(**second))


def test_fr04_hotel_local_tomorrow_and_fresh_quote(database, demo, monkeypatch):
    from stayops.pms import create_pms
    from test_stage1 import TOKEN

    monkeypatch.setattr("stayops.web.load_demo", lambda: dict(demo, clock="2026-12-03T22:30:00Z"))
    with TestClient(create_pms(demo, TOKEN)) as simulator:
        outage = False

        def forward(request):
            return httpx.Response(503) if outage else simulator.send(request)

        with httpx.Client(base_url="http://pms", transport=httpx.MockTransport(forward)) as http:
            with TestClient(create_web(database, PmsClient(http, TOKEN))) as browser:
                path, headers = thread(browser)
                available = ask(browser, path, headers, "Есть ли номер завтра?")
                assert available["data"]["start_date"] == "2026-12-05"
                assert available["data"]["categories"][0]["available"] is True
                guest = login(browser).json()
                path, headers = thread(browser, csrf=guest["csrf_token"])
                data = ask(browser, path, headers, "Can I extend to 2026-12-06?")["data"]
                assert data["currency"] == "ILS" and data["calculated_at"] < data["expires_at"]
                assert "data" not in ask(browser, path, headers, "Is that estimate still valid?")
                outage = True
                unavailable = ask(browser, path, headers, "Can I extend to 2026-12-06?")
                assert unavailable["status"] == "unavailable" and "data" not in unavailable
