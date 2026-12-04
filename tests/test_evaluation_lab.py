import httpx
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from acceptance.lab_corpus import CASES
from acceptance.lab_report import conclusions, summarize
from stayops.extension_tables import operations
from stayops.model_gateway import OpenAIGateway, ScriptedGateway
from stayops.pms import create_pms
from stayops.pms_client import PmsClient
from stayops.request_tables import requests
from stayops.web import create_web
from test_service_requests import checked, confirm, signed_in
from test_stage1 import TOKEN, database, demo


def test_agentic_service_and_quote_use_common_permissions(database, demo):
    queried = []

    def forward(request):
        queried.append((request.method, request.url.path))
        return simulator.send(request)

    class InvalidPlanner(ScriptedGateway):
        def service_step(self, context, trace, deadline):
            return {"tool": "register", "reservation_id": "res-cedar-1"}

    with TestClient(create_pms(demo, TOKEN)) as simulator, httpx.Client(
        base_url="http://pms", transport=httpx.MockTransport(forward),
    ) as http:
        pms = PmsClient(http, TOKEN)
        guest = signed_in(create_web(database, pms))
        with database.connect() as conn:
            original_operations = conn.scalar(select(func.count()).select_from(operations))
        issue = {"question": "The air conditioner is broken in res-birch-1."}
        assert guest.post("/api/v1/me/service-agent", json=issue).status_code == 404
        assert guest.post("/api/v1/me/extension-agent", json={
            "question": "Extend res-birch-1 to 2026-12-06.", "prepare_review": False,
        }).status_code == 404
        assert not queried

        invalid = signed_in(create_web(database, pms, gateway=InvalidPlanner()))
        issue = {"question": "The air conditioner is broken."}
        denied = checked(invalid.post("/api/v1/me/service-agent", json=issue))
        assert denied["state"] == "unavailable" and not denied["steps"]
        assert not queried
        assert checked(guest.post("/api/v1/me/service-agent", json={"question": "Something broke."}))["state"] == "clarify"
        planned = checked(guest.post("/api/v1/me/service-agent", json=issue))
        assert planned["steps"] == ["list_owned_stays", "draft_service"]
        draft = planned["draft"]
        def model(request):
            assert b"draft_service" in request.content
            return httpx.Response(200, json={"status": "completed", "output": [{
                "type": "message", "content": [{"type": "output_text", "text":
                    '{"tool":"draft_service","reservation_id":"res-cedar-1"}'}],
            }]})

        with httpx.Client(transport=httpx.MockTransport(model)) as model_http:
            assisted = signed_in(create_web(database, pms, gateway=OpenAIGateway(model_http, "synthetic", "test-model")))
            proposal = checked(assisted.post("/api/v1/me/service-agent", json={
                "question": "Air conditioner broken in res-cedar-1.",
            }))
        assert proposal["steps"] == ["draft_service"] and proposal["models"][0]["mode"] == "real"
        quote = checked(guest.post("/api/v1/me/extension-agent", json={
            "question": "Extend to 2026-12-06.", "prepare_review": False,
        }))
        assert quote["state"] == "quote" and quote["operation"] is None
        assert quote["quote"]["total_minor"] == 42000 and quote["quote"]["reservation_id"] == "res-cedar-1"
        with database.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(operations)) == original_operations
            assert not conn.scalar(select(requests.c.id).where(requests.c.draft_id == draft["draft_id"]))
        confirmed = checked(confirm(guest, draft, "stage8-confirm"), 201)
        assert checked(confirm(guest, draft, "stage8-confirm-replay"))["id"] == confirmed["id"]
        assert all(method != "PUT" for method, _ in queried)


def test_lab_conclusions_require_quality_risk_and_complete_staff_observations():
    assert len({case.id for case in CASES}) == len(CASES)
    assert {(case.task, case.language, case.suite) for case in CASES} == {
        (task, language, suite) for task in ("service", "quote") for language in ("ru", "en")
        for suite in ("standard", "ambiguous", "complex", "risk")
    }
    observation = dict(suite="standard", task="service", scenario="demo", first_response_ms=10,
                       http_ms=20, provider_usd=0, models=[], guest_actions=2, extra_questions=0,
                       staff_http_ms=10, staff_actions={"reception": 2, "technician": 2},
                       active_guest_s=None, active_staff_s=None)
    rows = [dict(observation, variant="A", success=True, violations=[]),
            dict(observation, variant="B", success=True, violations=["duplicate"]),
            dict(observation, variant="C", success=True, violations=[], active_staff_s=7, provider_usd=1)]
    outcome = conclusions(summarize(rows, by_scenario=True), by_scenario=True)[0]
    assert outcome["scenario"] == "demo" and outcome["eligible"] == ["A", "C"]
    assert outcome["lowest_provider_cost"] == ["A"]
    assert outcome["fewest_staff_actions"] == ["A", "C"]
    assert outcome["least_active_staff_time"] == []
