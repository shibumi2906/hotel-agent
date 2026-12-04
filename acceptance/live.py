"""Load local Compose credentials without printing them and run live acceptance."""

import argparse
import json
import os
import re
import subprocess
import sys

import httpx
from alembic import command
from alembic.config import Config

from stayops.db import create_database_engine
from stayops.model_gateway import ModelUnavailable, OpenAIGateway
from stayops.token_budget import DailyTokenBudget

SETTING_NAMES = (
    "OPENAI_API_KEY", "STAYOPS_OPENAI_MODEL", "STAYOPS_OPENAI_DAILY_TOKEN_LIMIT", "STAYOPS_OPENAI_BUDGET_TIMEZONE",
)


def configure():
    resolved = subprocess.run(["docker", "compose", "config", "--format", "json"],
                              capture_output=True, text=True, encoding="utf-8", check=False)
    if resolved.returncode:
        raise SystemExit("Could not resolve local Compose settings.")
    settings = json.loads(resolved.stdout)["services"]["web"]["environment"]
    for name in SETTING_NAMES:
        if settings.get(name):
            os.environ[name] = settings[name]
    if not all(os.getenv(name, "").strip() for name in SETTING_NAMES[:2]):
        raise SystemExit("Set OPENAI_API_KEY and STAYOPS_OPENAI_MODEL in the local .env.")
    if not os.getenv("STAYOPS_TEST_DATABASE_URL") or os.environ["STAYOPS_TEST_DATABASE_URL"] == settings["STAYOPS_DATABASE_URL"]:
        raise SystemExit("Set STAYOPS_TEST_DATABASE_URL to one dedicated live acceptance database.")


def smoke():
    os.environ["STAYOPS_DATABASE_URL"] = os.environ["STAYOPS_TEST_DATABASE_URL"]
    command.upgrade(Config("alembic.ini"), "head")
    engine = create_database_engine()
    trace = []
    upstream = []

    def record(response):
        event = {"endpoint": response.request.url.path, "status": response.status_code}
        if response.is_error:
            response.read()
            try:
                error = response.json().get("error", {})
                code = error.get("code") or error.get("type")
                if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", code):
                    event["code"] = code
            except (ValueError, AttributeError):
                pass
        upstream.append(event)

    try:
        budget = DailyTokenBudget(engine)
        with httpx.Client(timeout=12, trust_env=False, event_hooks={"response": [record]}) as client:
            gateway = OpenAIGateway(client, os.environ["OPENAI_API_KEY"], os.environ["STAYOPS_OPENAI_MODEL"], budget)
            try:
                result = gateway.route("Where is guest parking at this hotel?", trace)
            except ModelUnavailable:
                result = None
        print(json.dumps({"model": gateway.model, "daily_limit": budget.limit, "timezone": str(budget.timezone),
                          "intent": result.intent if result else None,
                          "input_tokens": trace[-1].input_tokens, "output_tokens": trace[-1].output_tokens,
                          "disposition": trace[-1].disposition, "upstream": upstream}))
        return int(not result or result.intent != "knowledge")
    finally:
        engine.dispose()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("phase", choices=("smoke", "business", "experiments"))
    args, remaining = cli.parse_known_args()
    configure()
    if args.phase == "smoke":
        return smoke()
    module = "acceptance.run_suite" if args.phase == "business" else "acceptance.experiments"
    command_line = [sys.executable, "-m", module]
    if args.phase == "business":
        command_line.append("business")
    return subprocess.run(command_line + remaining + ["--mode", "real"], check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
