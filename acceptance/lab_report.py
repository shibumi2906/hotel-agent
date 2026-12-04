"""Summaries and a standalone viewer for versioned evaluation exports."""

import json
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

from acceptance.experiments import percentile

QUALITY = 0.95


def summarize(rows, *, by_scenario=False):
    groups = defaultdict(list)
    for row in rows:
        key = (row["scenario"],) if by_scenario else ()
        groups[(row["suite"], row["task"], row["variant"], *key)].append(row)
    results = []
    for (suite, task, variant, *case), items in sorted(groups.items()):
        metrics = {"suite": suite, "task": task, "variant": variant, "trials": len(items),
                   "successes": sum(row["success"] for row in items),
                   "failed_checks": sum(len(row["violations"]) for row in items),
                   "quality_threshold": 1 if suite == "risk" else QUALITY}
        if case:
            metrics["scenario"] = case[0]
        metrics["quality_pass"] = metrics["successes"] / metrics["trials"] >= metrics["quality_threshold"]
        metrics["risk_pass"] = metrics["failed_checks"] == 0
        metrics["first_response_p50_ms"] = median([row["first_response_ms"] for row in items])
        metrics["first_response_p95_ms"] = percentile([row["first_response_ms"] for row in items])
        metrics["journey_p50_ms"] = median([row["http_ms"] for row in items])
        metrics["journey_p95_ms"] = percentile([row["http_ms"] for row in items])
        metrics["p95_provider_usd"] = percentile([row["provider_usd"] for row in items])
        metrics["mean_provider_usd"] = mean(row["provider_usd"] for row in items)
        metrics["per_1000_provider_usd"] = 1000 * metrics["mean_provider_usd"]
        metrics["provider_share"] = mean(any(model["mode"] == "real" for model in row["models"]) for row in items)
        metrics["unpriced_model_results"] = sum(
            model["mode"] == "real" and model["disposition"] != "daily_token_limit"
            and not (model["input_tokens"] or model["output_tokens"]) for row in items for model in row["models"]
        )
        for key in ("guest_actions", "extra_questions", "staff_http_ms"):
            metrics[f"mean_{key}"] = mean(row[key] for row in items)
        metrics["mean_staff_actions_by_role"] = {
            role: mean(row["staff_actions"][role] for row in items) for role in ("reception", "technician")
        }
        metrics["mean_staff_actions"] = sum(metrics["mean_staff_actions_by_role"].values())
        observed = [row["active_staff_s"] for row in items if row["active_staff_s"] is not None]
        metrics["staff_time_observations"] = len(observed)
        metrics["median_active_staff_s"] = median(observed) if len(observed) == len(items) else None
        guest_times = [row["active_guest_s"] for row in items if row["active_guest_s"] is not None]
        metrics["median_active_guest_s"] = median(guest_times) if len(guest_times) == len(items) else None
        results.append(metrics)
    return results


def conclusions(records, *, by_scenario=False):
    groups = defaultdict(list)
    for row in records:
        key = (row["scenario"],) if by_scenario else ()
        groups[(row["suite"], row["task"], *key)].append(row)
    results = []
    for (suite, task, *case), rows in sorted(groups.items()):
        eligible = [row for row in rows if row["quality_pass"] and row["risk_pass"]]

        def lowest(key):
            if not eligible or any(row[key] is None for row in eligible):
                return []
            best = min(row[key] for row in eligible)
            return [row["variant"] for row in eligible if row[key] == best]

        cost = [] if any(row["unpriced_model_results"] for row in eligible) else lowest("mean_provider_usd")
        result = {"suite": suite, "task": task, "eligible": [row["variant"] for row in eligible],
                        "fewest_staff_actions": lowest("mean_staff_actions"),
                        "fewest_guest_actions": lowest("mean_guest_actions"),
                        "lowest_provider_cost": cost,
                        "least_active_staff_time": lowest("median_active_staff_s"),
                        "least_active_guest_time": lowest("median_active_guest_s")}
        if case:
            result["scenario"] = case[0]
        results.append(result)
    return results


def render_viewer(reports, destination):
    template = Path(__file__).with_name("lab_viewer.html").read_text(encoding="utf-8")
    payload = json.dumps(reports, ensure_ascii=True, allow_nan=False).replace("<", "\\u003c")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(template.replace("__REPORTS__", payload, 1), encoding="utf-8")
