from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from stayops.model_gateway import ModelUnavailable, OpenAIGateway
from stayops.token_budget import DailyTokenBudget, daily_usage
from test_stage1 import database, demo


@pytest.mark.scenarios("S13")
def test_budget_reservation_is_atomic_and_resets_at_local_midnight(database, monkeypatch):
    monkeypatch.setenv("STAYOPS_OPENAI_BUDGET_TIMEZONE", "Asia/Jerusalem")
    now = [datetime(2026, 12, 2, 21, 59, 59, tzinfo=UTC)]
    budget = DailyTokenBudget(database, limit=150_000, clock=lambda: now[0])
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(budget.reserve, (100_000, 100_000)))
    assert sum(item is not None for item in results) == 1
    first = next(item for item in results if item)
    budget.settle(first, 60_000)
    restarted = DailyTokenBudget(database, limit=150_000, clock=lambda: now[0])
    assert restarted.reserve(90_001) is None
    assert restarted.reserve(90_000)
    assert not restarted.enough_for(1)
    now[0] += timedelta(seconds=1)
    assert restarted.reserve(150_000)


@pytest.mark.scenarios("S13", "B14")
def test_gateway_counts_both_directions_and_blocks_generation_after_limit(database):
    clock = lambda: datetime(2027, 1, 10, 12, tzinfo=UTC)
    budget = DailyTokenBudget(database, limit=510, clock=clock)
    calls = []

    def forward(request):
        import json

        payload = json.loads(request.content)
        calls.append((request.url.path, payload))
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 100})
        return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 29},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"intent":"knowledge"}'}]}]})

    journal = []
    with httpx.Client(transport=httpx.MockTransport(forward)) as http:
        gateway = OpenAIGateway(http, "test-only", "mock-model", budget)
        assert gateway.route("Parking", journal).intent == "knowledge"
        with pytest.raises(ModelUnavailable):
            gateway.route("Parking", journal)
    assert [path for path, _ in calls] == ["/v1/responses/input_tokens", "/v1/responses"]
    assert calls[1][1] == dict(calls[0][1], store=False, max_output_tokens=384)
    assert journal[-1].disposition == "daily_token_limit"
    with database.connect() as conn:
        assert conn.scalar(select(daily_usage.c.tokens).where(daily_usage.c.day == clock().date())) == 129


@pytest.mark.scenarios("S13")
def test_gateway_retains_reserved_usage_after_transport_failure(database):
    budget = DailyTokenBudget(database, limit=500, clock=lambda: datetime(2027, 2, 11, 12, tzinfo=UTC))

    def forward(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 100})
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    with httpx.Client(transport=httpx.MockTransport(forward)) as http:
        with pytest.raises(ModelUnavailable):
            OpenAIGateway(http, "test-only", "mock-model", budget).route("Parking", [])
    assert budget.enough_for(16) and not budget.enough_for(17)
