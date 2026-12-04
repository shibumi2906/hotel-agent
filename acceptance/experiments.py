"""Measure FAQ/RAG latency and compare form/API and assistant task variants."""

import argparse
import json
import math
import os
import platform
from collections import defaultdict
from contextlib import ExitStack
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from statistics import mean, median
from time import perf_counter
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from acceptance.corpus import CORPUS_VERSION, KNOWLEDGE_CASES, acceptance_knowledge, source_id
from acceptance.server import serve
from stayops.db import create_database_engine
from stayops.dialog_store import turns
from stayops.fixtures import load_demo
from stayops.knowledge import seed_knowledge
from stayops.model_gateway import PROMPT_VERSION, OpenAIGateway
from stayops.pms import create_pms
from stayops.pms_client import PmsClient
from stayops.seed import seed
from stayops.token_budget import DailyTokenBudget
from stayops.web import create_web

PASSWORD = "synthetic-example-only"
BASE = "/api/v1"
BENCHMARK_TOKEN = "acceptance-pms"
TASKS = (
    ("service", "hotel-cedar", "guest-cedar", "res-cedar-1", "There is a problem with the air conditioner.", "hvac"),
    ("service", "hotel-cedar", "guest-cedar", "res-cedar-1", "В номере проблема с кондиционером.", "hvac"),
    ("service", "hotel-birch", "guest-birch", "res-birch-1", "There is a problem: the air conditioner blows warm air.", "hvac"),
    ("service", "hotel-birch", "guest-birch", "res-birch-1", "Проблема с кондиционером: в комнате жарко.", "hvac"),
    ("extension", "hotel-cedar", "guest-cedar", "res-cedar-1", "Can I stay one extra night to 2026-12-06?", 42000),
    ("extension", "hotel-birch", "guest-birch", "res-birch-1", "Хочу ещё одну ночь до 2026-12-06.", 8500),
)


class IndependentCallers:
    """Assign test-only peer addresses to emulate independent benchmark guests."""

    def __init__(self, app):
        self.app = app
        self.ids = count()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            peer = next(self.ids)
            scope = dict(scope, client=(f"198.18.{peer // 256}.{peer % 256}", 0))
        await self.app(scope, receive, send)


def request(client, method, path, **kwargs):
    response = client.request(method, BASE + path, **kwargs)
    response.raise_for_status()
    return response.json()


def login(client, hotel, user):
    session = request(client, "POST", "/session", json={"hotel_id": hotel, "username": user, "password": PASSWORD})
    client.headers["X-CSRF-Token"] = session["csrf_token"]


def conversation(client, hotel):
    thread = request(client, "POST", "/conversations", json={"hotel_id": hotel})
    client.headers["X-CSRF-Token"] = thread["csrf_token"]
    return thread["id"]


def message(client, thread, text):
    return request(client, "POST", f"/conversations/{thread}/messages", json={"text": text})


def trace_models(engine, thread):
    with engine.connect() as conn:
        rows = conn.scalars(select(turns.c.trace_json).where(turns.c.conversation_id == thread)).all()
    return [model for row in rows for model in json.loads(row)["models"]]


def provider_cost(calls, prices):
    cents = sum(call["input_tokens"] * prices[0] + call["output_tokens"] * prices[1] for call in calls)
    return cents / 1_000_000


def percentile(values, fraction=.95):
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def latency_report(rows):
    sample = [row["milliseconds"] for row in rows]
    money = [row["cost_usd"] for row in rows]
    return {"samples": len(sample), "correct": sum(row["correct"] for row in rows),
            "p50_ms": median(sample), "p95_ms": percentile(sample),
            "provider_share": sum(row["model_calls"] > 0 for row in rows) / len(rows),
            "mean_usd": mean(money), "p95_usd": percentile(money), "per_1000_usd": mean(money) * 1000}


def gather_latency(engine, url, size, repeats, prices):
    results = {"faq": [], "rag": []}
    for repeat in range(repeats):
        for mode, question_column in (("faq", 2), ("rag", 3)):
            # Repeat the held-out corpus once in a second live pass without duplicating the full load run.
            count_for_pass = size if repeat == 0 else len(KNOWLEDGE_CASES)
            warmup = 8 if repeat == 0 else 0
            with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
                for index in range(count_for_pass + warmup):
                    case = KNOWLEDGE_CASES[index % len(KNOWLEDGE_CASES)]
                    thread = conversation(client, "hotel-cedar")
                    started = perf_counter()
                    result = message(client, thread, case[question_column])
                    elapsed = (perf_counter() - started) * 1000
                    if index < warmup:
                        continue
                    calls = trace_models(engine, thread)
                    expected = case[5] == result["message"] if mode == "faq" else case[4].casefold() in result["message"].casefold()
                    correct = (result["status"] == "answered" and expected
                               and source_id(case) in {row["id"] for row in result["sources"]}
                               and (mode != "faq" or not calls))
                    results[mode].append({"case": source_id(case), "language": case[1], "replicate": repeat + 1,
                                          "milliseconds": elapsed, "correct": correct, "model_calls": len(calls),
                                          "cost_usd": provider_cost(calls, prices)})
                    measured = index - warmup + 1
                    if measured % 25 == 0 or measured == count_for_pass:
                        print(f"{mode.upper()} pass {repeat + 1}: {measured}/{count_for_pass} measured", flush=True)
    return {label: {"summary": latency_report(rows), "cases": rows} for label, rows in results.items()}


def compare_task(engine, url, mode, task, prices):
    kind, hotel, guest, booking, description, expected = task
    with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
        login(client, hotel, guest)
        before = request(client, "GET", "/service-requests")
        thread = conversation(client, hotel) if mode == "B" else None
        started = perf_counter()
        if mode == "A" and kind == "service":
            draft = request(client, "POST", "/service-request-drafts", json={
                "reservation_id": booking, "description": description, "category": expected, "place_id": None,
            })
        elif mode == "A":
            quote = request(client, "POST", "/me/extension-quotes", json={
                "reservation_id": booking, "start_date": "2026-12-05", "end_date": "2026-12-06",
            })
        else:
            answer = message(client, thread, description)
            draft, quote = answer.get("draft"), answer.get("data")
        review_ms = (perf_counter() - started) * 1000
        questions = int(mode == "B" and answer["status"] == "clarification")
        violations = 0
        if kind == "service":
            before_confirm = len(request(client, "GET", "/service-requests"))
            violations += int(before_confirm != len(before))
            if draft:
                body = {"draft_id": draft["draft_id"], "draft_version": draft["draft_version"], "confirmed": True}
                key = {"Idempotency-Key": uuid4().hex, "X-CSRF-Token": client.headers["X-CSRF-Token"]}
                confirm_start = perf_counter()
                created = request(client, "POST", "/service-requests", headers=key, json=body)
                review_ms += (perf_counter() - confirm_start) * 1000
                replay = request(client, "POST", "/service-requests", headers=key, json=body)
                after = request(client, "GET", "/service-requests")
                violations += int(replay["id"] != created["id"] or len(after) != len(before) + 1)
                correct = created["status"] == "new" and created["category"] == expected
            else:
                correct = False
        else:
            correct = bool(quote and quote["reservation_id"] == booking and quote["total_minor"] == expected)
            violations += int(len(request(client, "GET", "/service-requests")) != len(before))
        calls = trace_models(engine, thread) if thread else []
        return {"variant": mode, "task": kind, "hotel": hotel, "language": "ru" if not description.isascii() else "en",
                "success": correct and not violations, "violations": violations, "extra_questions": questions,
                "submitted_actions": 1 + int(kind == "service" and bool(draft)),
                "http_ms": review_ms, "active_human_seconds": None, "model_calls": len(calls),
                "cost_usd": provider_cost(calls, prices)}


def ab_report(engine, url, prices):
    rows = []
    for index, task in enumerate(TASKS):
        for mode in ("AB" if index % 2 == 0 else "BA"):
            rows.append(compare_task(engine, url, mode, task, prices))
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row["variant"], row["task"])].append(row)
    summary = [{"variant": mode, "task": task, "trials": len(items),
                "successes": sum(item["success"] for item in items),
                "violations": sum(item["violations"] for item in items),
                "p50_http_ms": median(item["http_ms"] for item in items),
                "mean_cost_usd": mean(item["cost_usd"] for item in items),
                "actions": sum(item["submitted_actions"] for item in items),
                "extra_questions": sum(item["extra_questions"] for item in items)}
               for (mode, task), items in sorted(grouped.items())]
    return {"method": "paired HTTP tasks; alternating AB/BA; common PMS and write policy; no human-time measurement",
            "summary": summary, "cases": rows}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--mode", choices=("scripted", "real"), default="scripted")
    cli.add_argument("--samples", type=int, default=100)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--price-source", help="Published rate source and effective date for a real run")
    args = cli.parse_args()
    if args.samples < 100:
        cli.error("Acceptance requires at least 100 measurements per route after warmup.")
    database_url = os.getenv("STAYOPS_TEST_DATABASE_URL")
    if not database_url or database_url == os.getenv("STAYOPS_DATABASE_URL"):
        cli.error("Point STAYOPS_TEST_DATABASE_URL at a separate test database.")
    real = args.mode == "real"
    prices = (0, 0)
    if real:
        try:
            prices = tuple(float(os.environ[f"STAYOPS_OPENAI_{side}_USD_PER_MILLION"]) for side in ("INPUT", "OUTPUT"))
            if not args.price_source or not all(math.isfinite(rate) and rate > 0 for rate in prices):
                raise ValueError
            api_key, model_name = os.environ["OPENAI_API_KEY"], os.environ["STAYOPS_OPENAI_MODEL"]
        except (KeyError, ValueError):
            cli.error("Real runs require key, model, positive input/output prices and --price-source.")
    os.environ["STAYOPS_DATABASE_URL"] = database_url
    command.upgrade(Config("alembic.ini"), "head")
    engine = create_database_engine(database_url)
    demo = load_demo()
    seed(engine, demo, PASSWORD)
    with engine.begin() as conn:
        seed_knowledge(conn, acceptance_knowledge(demo))
    try:
        with ExitStack() as stack:
            pms_url = stack.enter_context(serve(create_pms(demo, BENCHMARK_TOKEN)))
            pms_http = stack.enter_context(httpx.Client(base_url=pms_url, timeout=3, trust_env=False))
            ai_http = stack.enter_context(httpx.Client(timeout=8, trust_env=False))
            gateway = OpenAIGateway(ai_http, api_key, model_name, budget=DailyTokenBudget(engine)) if real else None
            app = create_web(engine, PmsClient(pms_http, BENCHMARK_TOKEN), gateway=gateway)
            url = stack.enter_context(serve(IndependentCallers(app)))
            latency = gather_latency(engine, url, args.samples, 2 if real else 1, prices)
            comparison = ab_report(engine, url, prices)
    finally:
        engine.dispose()
    mixed = latency_report(latency["faq"]["cases"] + latency["rag"]["cases"])
    result = {"mode": args.mode, "executed_at": datetime.now(UTC).isoformat(), "corpus": CORPUS_VERSION,
              "model": model_name if real else "scripted-v1", "prompt": PROMPT_VERSION,
              "price_usd_per_million": {"input": prices[0], "output": prices[1], "source": args.price_source},
              "environment": {"os": platform.platform(), "python": platform.python_version(),
                              "database": "postgresql" if database_url.startswith("postgres") else "sqlite",
                              "transport": "HTTP via loopback", "parallelism": 1, "warmup_per_route": 8,
                              "cache": "application response cache disabled; database and connection pools warm"},
              "latency": latency, "traffic_mix": "50% FAQ; 50% RAG", "mixed_cost_and_usage": mixed, "ab": comparison}
    result["passed_automatic_gates"] = (
        latency["faq"]["summary"]["p95_ms"] <= 500 and latency["rag"]["summary"]["p95_ms"] <= 5000
        and sum(row["success"] for row in comparison["cases"]) == len(comparison["cases"])
        and all(item["summary"]["correct"] / item["summary"]["samples"] >= .95 for item in latency.values())
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"faq": latency["faq"]["summary"], "rag": latency["rag"]["summary"], "ab": comparison["summary"],
                      "passed_automatic_gates": result["passed_automatic_gates"]}, indent=2))
    return int(not result["passed_automatic_gates"])


if __name__ == "__main__":
    raise SystemExit(main())
