import os
from datetime import datetime, timedelta

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from stayops.db import create_database_engine, hotels, memberships, reservation_links, users
from stayops.fixtures import load_demo
from stayops.pms import create_pms
from stayops.pms_client import PmsClient
from stayops.seed import seed
from stayops.web import create_web

PASSWORD = "synthetic-example-only"
TOKEN = "pms-test-token"
CEDAR = "hotel-cedar"
BIRCH = "hotel-birch"
DATES = {"start_date": "2026-12-05", "end_date": "2026-12-06"}


@pytest.fixture(scope="module")
def demo():
    return load_demo()


@pytest.fixture(scope="module")
def database(tmp_path_factory, demo):
    url = os.getenv("STAYOPS_TEST_DATABASE_URL")
    if url is None:
        path = tmp_path_factory.mktemp("db") / "stage1.db"
        url = "sqlite:///" + path.as_posix()
    engine = create_database_engine(url)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("STAYOPS_DATABASE_URL", url)
        command.upgrade(Config("alembic.ini"), "head")
        command.upgrade(Config("alembic.ini"), "head")
    seed(engine, demo, PASSWORD)
    with engine.connect() as connection:
        original_hash = connection.scalar(select(users.c.password_hash).where(users.c.id == "guest-cedar"))
    seed(engine, demo, "seed-must-not-replace-existing-passwords")
    with engine.connect() as connection:
        assert connection.scalar(select(users.c.password_hash).where(users.c.id == "guest-cedar")) == original_hash
        for table, expected_count in ((hotels, 2), (users, 10), (memberships, 10), (reservation_links, 3)):
            assert connection.scalar(select(func.count()).select_from(table)) == expected_count
    yield engine
    engine.dispose()


@pytest.fixture()
def portal(database, demo):
    with TestClient(create_pms(demo, TOKEN)) as simulator:
        calls = []
        failure = {"mode": None}

        def forward(request):
            calls.append((request.method, request.url.path, request.headers["X-Hotel-Id"]))
            if failure["mode"] == "transport":
                raise httpx.ConnectError("test transport failure", request=request)
            if failure["mode"] == "status":
                return httpx.Response(503)
            if failure["mode"] == "wrong_hotel":
                request.headers["X-Hotel-Id"] = BIRCH
            return simulator.send(request)

        with httpx.Client(base_url="http://pms", transport=httpx.MockTransport(forward)) as http:
            with TestClient(create_web(database, PmsClient(http, TOKEN))) as browser:
                yield browser, calls, failure


def login(browser, hotel=CEDAR, username="guest-cedar"):
    return browser.post("/api/v1/session", json={
        "hotel_id": hotel, "username": username, "password": PASSWORD,
    })


def test_session_rotation_logout_csrf_and_roles(portal):
    browser, calls, _ = portal
    assert browser.get("/api/v1/me/reservations").status_code == 401
    assert login(browser, BIRCH).status_code == 401
    first = login(browser)
    assert first.status_code == 200
    assert "HttpOnly" in first.headers["Set-Cookie"]
    assert "SameSite=lax" in first.headers["Set-Cookie"]
    old_cookie = browser.cookies["stayops_session"]
    second = login(browser)
    token = browser.cookies["stayops_session"]
    assert old_cookie != token
    assert browser.get("/api/v1/me/reservations", headers={
        "Cookie": f"stayops_session={old_cookie}"
    }).status_code == 401
    assert browser.delete("/api/v1/session").status_code == 403
    assert browser.delete("/api/v1/session", headers={
        "X-CSRF-Token": second.json()["csrf_token"]
    }).status_code == 204
    assert browser.get("/api/v1/me/reservations", headers={
        "Cookie": f"stayops_session={token}"
    }).status_code == 401
    assert login(browser, username="desk-cedar").json()["role"] == "reception"
    assert browser.get("/api/v1/me/reservations").status_code == 403
    assert not calls


def test_owned_reservations_checked_before_pms_and_cross_hotel(portal):
    browser, calls, _ = portal
    login(browser)
    for reservation in ("res-cedar-2", "res-birch-1", "missing"):
        response = browser.get("/api/v1/me/reservations", params={"reservation_id": reservation})
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"
    assert not calls
    response = browser.get("/api/v1/me/reservations", headers={"X-Hotel-Id": BIRCH})
    assert [row["id"] for row in response.json()] == ["res-cedar-1"]
    assert calls == [("GET", "/v1/reservations/res-cedar-1", CEDAR)]
    login(browser, BIRCH, "guest-birch")
    assert [row["id"] for row in browser.get("/api/v1/me/reservations").json()] == ["res-birch-1"]


def test_extension_does_not_mutate_booking_and_unavailable_dates(portal):
    browser, calls, _ = portal
    csrf = {"X-CSRF-Token": login(browser).json()["csrf_token"]}
    path = "/api/v1/me/extension-quotes"
    request = {"reservation_id": "res-cedar-1", **DATES}
    assert browser.post(path, json=request).status_code == 403
    assert browser.post(path, json={**request, "reservation_id": "res-birch-1"}, headers=csrf).status_code == 404
    assert not calls
    first = browser.get("/api/v1/me/reservations").json()
    quote = browser.post(path, json=request, headers=csrf)
    assert quote.status_code == 200
    data = quote.json()
    assert (data["total_minor"], data["currency"]) == (42000, "ILS")
    assert datetime.fromisoformat(data["expires_at"]) - datetime.fromisoformat(data["calculated_at"]) == timedelta(minutes=15)
    assert browser.get("/api/v1/me/reservations").json() == first
    assert browser.post(path, json={**request, "end_date": "2026-12-07"}, headers=csrf).json()["code"] == "no_availability"
    assert browser.post(path, json={**request, "start_date": "2026-12-04"}, headers=csrf).json()["code"] == "checkout_date_changed"


def test_pms_outage_and_wrong_object_are_fail_closed(portal):
    browser, _, failure = portal
    csrf = {"X-CSRF-Token": login(browser).json()["csrf_token"]}
    assert browser.get("/api/v1/me/reservations").status_code == 200
    for mode in ("status", "transport", "wrong_hotel"):
        failure["mode"] = mode
        result = browser.get("/api/v1/me/reservations")
        assert result.status_code == 503
        assert result.json()["code"] == "pms_unavailable"
    failure["mode"] = "status"
    quote = browser.post("/api/v1/me/extension-quotes", headers=csrf, json={
        "reservation_id": "res-cedar-1", **DATES,
    })
    assert quote.status_code == 503
    assert "total_minor" not in quote.json()


def test_public_availability_and_portal(portal):
    browser, _, _ = portal
    assert "Guest sign-in" in browser.get("/").text
    assert browser.get("/static/site.js").status_code == 200
    url = f"/api/v1/hotels/{CEDAR}/availability"
    assert browser.get(url, params=DATES).json()["categories"][0]["available"]
    assert not browser.get(url, params={**DATES, "end_date": "2026-12-07"}).json()["categories"][0]["available"]
    response = browser.get(url, params={**DATES, "end_date": DATES["start_date"]})
    assert response.status_code == 422
    login(browser)
    assert "Estimate an extension" in browser.get("/").text


def test_simulator_contract_and_outage_switch(demo):
    headers = {"Authorization": f"Bearer {TOKEN}", "X-Hotel-Id": BIRCH}
    with TestClient(create_pms(demo, TOKEN)) as pms:
        assert pms.get("/v1/reservations/res-birch-1", headers={"X-Hotel-Id": BIRCH}).status_code == 401
        assert pms.get("/v1/reservations/res-cedar-1", headers=headers).status_code == 404
        assert pms.get("/v1/reservations/res-birch-1", headers=headers).json()["currency"] == "EUR"
        result = pms.post("/v1/extension-quotes", headers=headers, json={
            "reservation_id": "res-birch-1", **DATES,
        }).json()
        assert (result["total_minor"], result["currency"]) == (8500, "EUR")
    with TestClient(create_pms(demo, TOKEN, unavailable=True)) as pms:
        assert pms.get("/v1/reservations/res-birch-1", headers=headers).status_code == 503


def test_login_rate_limit(portal):
    browser, _, _ = portal
    # Skip to the limit with a fresh process-local counter if the minute changes during hashing.
    from unittest.mock import patch

    with patch("stayops.accounts.monotonic", return_value=120):
        for _ in range(20):
            assert login(browser, username="missing-user").status_code == 401
        response = login(browser)
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "60"
