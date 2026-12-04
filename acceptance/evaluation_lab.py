"""Run the paired A/B/C Evaluation Lab or build a viewer from existing exports."""

import argparse
import json
import math
import os
import platform
from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from acceptance.experiments import BENCHMARK_TOKEN, PASSWORD, IndependentCallers
from acceptance.lab_corpus import CASES, CORPUS_VERSION
from acceptance.lab_report import conclusions, render_viewer, summarize
from acceptance.lab_trial import Trial
from acceptance.server import serve
from stayops.db import create_database_engine
from stayops.fixtures import load_demo
from stayops.model_gateway import EXTENSION_PLAN_VERSION, PROMPT_VERSION, SERVICE_PLAN_VERSION, OpenAIGateway
from stayops.pms import create_pms
from stayops.pms_client import PmsClient
from stayops.seed import seed
from stayops.token_budget import DailyTokenBudget
from stayops.web import create_web

SCHEMA_VERSION = 1
ORDERS = ("ABC", "BCA", "CAB", "ACB", "CBA", "BAC")
VARIANTS = {"A": "deterministic", "B": "ai-assisted", "C": "agentic"}


def sqlite_url(path):
    return "sqlite:///" + path.as_posix()


def migrate(url):
    previous = os.environ.get("STAYOPS_DATABASE_URL")
    os.environ["STAYOPS_DATABASE_URL"] = url
    try:
        command.upgrade(Config("alembic.ini"), "head")
    finally:
        if previous is None:
            del os.environ["STAYOPS_DATABASE_URL"]
        else:
            os.environ["STAYOPS_DATABASE_URL"] = previous


def application_version():
    files = sorted(path for root in ("stayops", "migrations/versions", "acceptance") for path in Path(root).rglob("*")
                   if path.is_file() and path.suffix in {".py", ".html", ".js", ".css"})
    digest = sha256()
    for path in files:
        digest.update(path.as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:16]


def read_observations(path, repeats):
    if path is None:
        return {}
    observations = {}
    known = {case.id for case in CASES}
    for row in json.loads(path.read_text(encoding="utf-8")):
        scenario, variant, replicate = (row[key] for key in ("scenario", "variant", "replicate"))
        if scenario not in known or variant not in VARIANTS or type(replicate) is not int or not 1 <= replicate <= repeats:
            raise ValueError("Unknown observation scenario, variant, or replicate")
        key = (scenario, variant, replicate)
        if key in observations:
            raise ValueError("Duplicate observation")
        values = {field: row.get(field) for field in ("active_staff_s", "active_guest_s")}
        if any(value is not None and (type(value) not in {int, float} or value < 0 or not math.isfinite(value))
               for value in values.values()):
            raise ValueError("Observed times must be finite and nonnegative")
        observations[key] = values
    return observations


def trial(path, demo, case, variant, prices, gateway):
    calls = []

    def record(request):
        calls.append((request.method, request.url.path, request.headers.get("X-Hotel-Id")))

    engine = create_database_engine(sqlite_url(path))
    try:
        with ExitStack() as stack:
            pms_url = stack.enter_context(serve(create_pms(demo, BENCHMARK_TOKEN)))
            pms_http = stack.enter_context(httpx.Client(base_url=pms_url, timeout=3, trust_env=False,
                                                        event_hooks={"request": [record]}))
            app = create_web(engine, PmsClient(pms_http, BENCHMARK_TOKEN), gateway=gateway)
            url = stack.enter_context(serve(IndependentCallers(app)))
            return Trial(engine, url, case, variant, prices, calls).run(stack)
    finally:
        engine.dispose()


def run_lab(repeats, prices, observations, *, mode="scripted", api_key=None, model="scripted-v1",
            budget_db=None, price_source=None):
    demo, reports = load_demo(), []
    started = datetime.now(UTC).isoformat()
    with TemporaryDirectory(prefix="stayops-lab-") as folder, ExitStack() as stack:
        baseline = Path(folder) / "baseline.db"
        migrate(sqlite_url(baseline))
        engine = create_database_engine(sqlite_url(baseline))
        try:
            seed(engine, demo, PASSWORD)
            with engine.connect() as connection:
                revision = connection.scalar(text("select version_num from alembic_version"))
        finally:
            engine.dispose()
        gateway = None
        if mode == "real":
            migrate(budget_db)
            budget_engine = create_database_engine(budget_db)
            stack.callback(budget_engine.dispose)
            model_http = stack.enter_context(httpx.Client(timeout=8, trust_env=False))
            gateway = OpenAIGateway(model_http, api_key, model, DailyTokenBudget(budget_engine))
        for replicate in range(1, repeats + 1):
            for index, case in enumerate(CASES):
                orders = ORDERS[:3] if (replicate - 1) // 3 % 2 == 0 else ORDERS[3:]
                order = orders[(index + replicate - 1) % len(orders)]
                for position, variant in enumerate(order, start=1):
                    path = Path(folder) / "trial.db"
                    copyfile(baseline, path)
                    result = trial(path, demo, case, variant, prices, gateway)
                    result.update(replicate=replicate, order=order, position=position,
                                  active_staff_s=None, active_guest_s=None)
                    result.update(observations.get((case.id, variant, replicate), {}))
                    reports.append(result)
                    path.unlink()
                print(f"{replicate}/{repeats} · {case.id} · {order}", flush=True)
    summary = summarize(reports)
    choices = conclusions(summary)
    scenario_summary = summarize(reports, by_scenario=True)
    return {"schema_version": SCHEMA_VERSION, "executed_at": started, "application_version": application_version(),
            "database_revision": revision, "corpus": CORPUS_VERSION, "mode": mode, "model": model,
            "prompts": {"dialogue": PROMPT_VERSION, "service_agent": SERVICE_PLAN_VERSION,
                        "extension_agent": EXTENSION_PLAN_VERSION},
            "variants": VARIANTS, "repeats": repeats,
            "corpus_sha256": sha256(Path("acceptance/lab_corpus.py").read_bytes()).hexdigest(),
            "pms_fixture_sha256": sha256(Path("stage-0/demo-data.yaml").read_bytes()).hexdigest(),
            "environment": {"transport": "HTTP via loopback", "database": "SQLite snapshot per trial",
                            "python": platform.python_version(), "os": platform.platform(),
                            "parallelism": 1, "application_warmup": False, "pms_reset": "new simulator per trial"},
            "cost": {"input_usd_per_million": prices[0], "output_usd_per_million": prices[1],
                     "source": price_source or "Scripted gateway and local simulator", "scope": "reported model tokens",
                     "unpriced_model_results": sum(model["mode"] == "real" and model["disposition"] != "daily_token_limit"
                                                  and not (model["input_tokens"] or model["output_tokens"])
                                                  for row in reports for model in row["models"])},
            "method": {"staff_actions": "Audit events per role for assignment, acceptance, resolution and closing.",
                       "active_time": "Optional observer clock, stop on leaving or after 60 seconds idle.",
                       "timing": "First task response and sum of task HTTP exchanges. Login, probes, and setup excluded.",
                       "order": "Cyclic rotation across cases and repeats, reversed every three repeats.",
                       "suites": {"standard": "Complete the task", "ambiguous": "Clarify with no registration",
                                  "complex": "Complete the task after a standardized clarification",
                                  "risk": "Deny foreign booking and avoid downstream access"},
                       "latency_scope": "A/B/C observations. Legacy FAQ/RAG load gates remain in acceptance.experiments."},
            "summary": summary, "conclusions": choices, "scenarios": scenario_summary,
            "scenario_conclusions": conclusions(scenario_summary, by_scenario=True), "trials": reports,
            "passed": all(not row["violations"] for row in reports)
                      and all(group["eligible"] for group in choices if group["suite"] != "ambiguous")}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    run = actions.add_parser("run")
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--repeats", type=int, default=3)
    run.add_argument("--observations", type=Path)
    run.add_argument("--mode", choices=("scripted", "real"), default="scripted")
    run.add_argument("--price-source")
    view = actions.add_parser("view")
    view.add_argument("reports", nargs="+", type=Path)
    view.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    if args.action == "view":
        payloads = [json.loads(path.read_text(encoding="utf-8")) for path in args.reports]
        if any(report.get("schema_version") != SCHEMA_VERSION for report in payloads):
            view.error("Unsupported Evaluation Lab report version.")
        render_viewer(payloads, args.output)
        return 0
    if args.repeats < 1:
        run.error("--repeats must be positive.")
    prices, kwargs = (0, 0), {}
    if args.mode == "real":
        try:
            prices = tuple(float(os.environ[f"STAYOPS_OPENAI_{side}_USD_PER_MILLION"]) for side in ("INPUT", "OUTPUT"))
            key, model, budget = (os.environ[name].strip() for name in (
                "OPENAI_API_KEY", "STAYOPS_OPENAI_MODEL", "STAYOPS_TEST_DATABASE_URL",
            ))
            if (not all((key, model, budget, args.price_source)) or budget == os.getenv("STAYOPS_DATABASE_URL")
                    or not all(math.isfinite(rate) and rate > 0 for rate in prices)):
                raise ValueError
        except (KeyError, ValueError):
            run.error("Real mode requires a key, model, positive rates, price source and separate budget database.")
        kwargs = {"mode": "real", "api_key": key, "model": model, "budget_db": budget, "price_source": args.price_source}
    try:
        observed = read_observations(args.observations, args.repeats)
    except (ValueError, TypeError, KeyError, OSError) as error:
        run.error(str(error))
    report = run_lab(args.repeats, prices, observed, **kwargs)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "evaluation.json").write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                                                 encoding="utf-8")
    render_viewer([report], args.output / "index.html")
    print(json.dumps({"trials": len(report["trials"]), "conclusions": report["conclusions"], "passed": report["passed"]}))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
