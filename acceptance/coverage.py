"""Join the Stage 0 requirement matrix with independent acceptance results."""

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path


def build(directory):
    source = Path("stage-0/acceptance.md").read_text(encoding="utf-8")
    tests = defaultdict(list)
    for name in ("business", "integrity"):
        report = json.loads((directory / f"{name}-scripted.json").read_text(encoding="utf-8"))
        for case in report["cases"]:
            for scenario in case.get("scenarios", "").split(","):
                tests[scenario].append({"case": case["id"], "suite": name, "result": case["status"]})
    requirements = {}
    for requirement, columns in re.findall(r"^\| (FR-\d\d) \| (.+)$", source, re.MULTILINE):
        scenarios = {}
        for code in re.findall(r"[BS]\d\d", columns):
            evidence = tests[code]
            if not evidence:
                status = "uncovered"
            elif all(row["result"] == "passed" for row in evidence):
                status = "passed"
            else:
                status = "failed"
            scenarios[code] = {"result": status, "tests": evidence}
        requirements[requirement] = {"scenarios": scenarios,
                                     "passed": bool(scenarios) and all(row["result"] == "passed" for row in scenarios.values())}
    passed = len(requirements) == 11 and all(result["passed"] for result in requirements.values())
    return {"passed": passed, "requirements": requirements}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    args = cli.parse_args()
    result = build(args.directory)
    (args.directory / "coverage.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({name: [code for code, scenario in row["scenarios"].items() if scenario["result"] != "passed"]
                      for name, row in result["requirements"].items()}, indent=2))
    return int(not result["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
