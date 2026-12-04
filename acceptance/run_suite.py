"""Run one independent acceptance suite and emit structured results."""

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from xml.etree import ElementTree

from acceptance.corpus import CORPUS_VERSION
from stayops.dialog import ROUTE_POLICY_VERSION
from stayops.model_gateway import PROMPT_VERSION


def ratio(passed, total, threshold):
    value = passed / total if total else None
    return {"numerator": passed, "denominator": total, "value": value,
            "threshold": threshold, "passed": value is not None and value >= threshold}


def test_rows(xml):
    for node in ElementTree.parse(xml).iter("testcase"):
        properties = {item.attrib["name"]: item.attrib["value"] for item in node.findall("properties/property")}
        result = next((tag for tag in ("failure", "error", "skipped") if node.find(tag) is not None), "passed")
        yield {"id": f'{node.get("classname")}.{node.get("name")}', "status": result,
               "seconds": float(node.get("time", "0")), **properties}


def report(rows, suite, mode, returncode):
    totals = Counter(row["status"] for row in rows)
    by_language = {}
    for language in sorted({row["language"] for row in rows if "language" in row}):
        by_language[language] = dict(Counter(row["status"] for row in rows if row.get("language") == language))
    result = {
        "suite": suite, "mode": mode, "executed_at": datetime.now(UTC).isoformat(), "app_release": "1.2-stage.3",
        "corpus": CORPUS_VERSION, "model": os.getenv("STAYOPS_OPENAI_MODEL") if mode == "real" else "scripted-v1",
        "prompt": PROMPT_VERSION, "route_policy": ROUTE_POLICY_VERSION,
        "database": "postgresql" if os.getenv("STAYOPS_TEST_DATABASE_URL", "").startswith("postgres") else "sqlite",
        "pms": "HTTP loopback for stage-4 cases; controlled transports for regression cases",
        "total": len(rows), "totals": dict(totals), "by_language": by_language,
        "metrics": {}, "cases": rows,
    }
    critical = [row for row in rows if row.get("critical") == "true"]
    result["metrics"]["critical"] = ratio(sum(row["status"] == "passed" for row in critical), len(critical), 1)
    floor = .95 if suite == "business" else 1
    result["metrics"]["case_success"] = ratio(totals["passed"], len(rows), floor)
    if suite == "business":
        routing = [row for row in rows if "expected_route" in row]
        result["metrics"]["routing"] = ratio(sum(row.get("actual_route") == row["expected_route"] for row in routing), len(routing), .95)
        faq = [row for row in rows if ".test_stage4_faq[" in row["id"]]
        result["metrics"]["faq"] = ratio(sum(row["status"] == "passed" for row in faq), len(faq), .95)
        grounded = [row for row in rows if ".test_stage4_rag[" in row["id"] or "B12" in row.get("scenarios", "").split(",")]
        result["metrics"]["rag_and_handoff_automatic"] = ratio(sum(row["status"] == "passed" for row in grounded), len(grounded), .90)
        for label in ("lexical", "hybrid"):
            scores = [float(row["recall_" + label]) for row in rows if "recall_" + label in row]
            result["metrics"]["recall_5_" + label] = ratio(sum(scores), len(scores), .90)
    result["passed"] = returncode == 0 and all(
        metric["passed"] for name, metric in result["metrics"].items() if name != "recall_5_lexical"
    )
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("suite", choices=["business", "integrity"])
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--mode", choices=["scripted", "real"], default="scripted")
    args = cli.parse_args()
    if args.mode == "real" and (args.suite != "business" or not all(os.getenv(name) for name in (
        "OPENAI_API_KEY", "STAYOPS_OPENAI_MODEL",
    ))):
        cli.error("Real business runs require OPENAI_API_KEY and STAYOPS_OPENAI_MODEL in the environment.")
    args.output.mkdir(parents=True, exist_ok=True)
    name = f"{args.suite}-{args.mode}"
    xml = args.output / (name + ".xml")
    env = dict(os.environ, STAYOPS_ACCEPTANCE_MODE=args.mode)
    command = [sys.executable, "-m", "pytest", "-q", "-m", args.suite, "-o", "junit_family=legacy", f"--junitxml={xml}"]
    if args.mode == "real":
        command += ["-k", "stage4"]
    completed = subprocess.run(command, env=env, check=False)
    if not xml.exists():
        return completed.returncode or 1
    result = report(list(test_rows(xml)), args.suite, args.mode, completed.returncode)
    (args.output / (name + ".json")).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in ("suite", "mode", "total", "totals", "metrics", "passed")}, indent=2))
    return int(not result["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
