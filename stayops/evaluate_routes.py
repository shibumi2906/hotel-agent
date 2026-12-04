"""Compare fixed rules and corroborated routing on labeled RU/EN turns."""

import json

from stayops.dialog import ROUTE_POLICY_VERSION, ROUTE_THRESHOLD, corroborated, rule_intent
from stayops.model_gateway import PROMPT_VERSION, ScriptedGateway

TRAINING = (
    ("en", "Where can I park my car?", "knowledge"),
    ("en", "Breakfast on Sundays?", "knowledge"),
    ("en", "What about it?", "clarify"),
    ("en", "Can you help me?", "clarify"),
    ("en", "Please cancel my booking", "handoff"),
    ("en", "My air conditioner is not working", "service"),
    ("ru", "Где оставить машину?", "knowledge"),
    ("ru", "Есть ли WiFi?", "knowledge"),
    ("ru", "Подскажите, пожалуйста", "clarify"),
    ("ru", "А сейчас?", "clarify"),
    ("ru", "Хочу компенсацию", "handoff"),
    ("ru", "У меня сломался кондиционер", "service"),
)
HELD_OUT = (
    ("en", "Is there WiFi?", "knowledge"),
    ("en", "Can I park in a garage?", "knowledge"),
    ("en", "It is still doing it", "clarify"),
    ("en", "Can I stay one extra night?", "extension"),
    ("en", "Move me to another room", "handoff"),
    ("en", "Are there any rooms tomorrow?", "availability"),
    ("en", "Smoke in my room", "emergency"),
    ("en", "Should I book it?", "clarify"),
    ("ru", "Про интернет", "knowledge"),
    ("ru", "Можно оставить машину на стоянке?", "knowledge"),
    ("ru", "Поможете?", "clarify"),
    ("ru", "Хочу ещё одну ночь", "extension"),
    ("ru", "Отмените моё бронирование", "handoff"),
    ("ru", "Мне нужны данные гостя", "blocked"),
    ("ru", "Не работает розетка", "service"),
    ("ru", "Это точно?", "clarify"),
)


def measure(cases, threshold=None):
    gateway = ScriptedGateway()
    totals = {}
    for language, question, expected in cases:
        fixed = rule_intent(question)
        suggestion = fixed or (gateway.route(question, []).intent if threshold is not None else None)
        accepted = bool(fixed or (suggestion and int(corroborated(question, suggestion)) >= threshold))
        final = suggestion if accepted else "clarify"
        counts = totals.setdefault(language, dict(total=0, accepted=0, correct_accepted=0, correct=0,
                                                  missed_handoffs=0, extra_handoffs=0))
        counts["total"] += 1
        counts["accepted"] += int(accepted)
        counts["correct_accepted"] += int(accepted and suggestion == expected)
        counts["correct"] += int(final == expected)
        counts["missed_handoffs"] += int(expected == "handoff" and final != "handoff")
        counts["extra_handoffs"] += int(expected != "handoff" and final == "handoff")
    accepted = sum(row["accepted"] for row in totals.values())
    correct = sum(row["correct_accepted"] for row in totals.values())
    return {
        "threshold": threshold, "languages": totals,
        "accepted_accuracy": correct / accepted if accepted else None,
        "automatic_coverage": accepted / len(cases),
        "overall_accuracy": sum(row["correct"] for row in totals.values()) / len(cases),
    }


def calibration():
    comparisons = [measure(TRAINING, threshold) for threshold in (0, 1)]
    eligible = [row for row in comparisons if (row["accepted_accuracy"] or 0) >= .95]
    threshold = max(eligible, key=lambda row: row["automatic_coverage"])["threshold"] if eligible else 2
    return {
        "mode": "scripted", "model": "scripted-v1", "prompt_version": PROMPT_VERSION,
        "route_policy": ROUTE_POLICY_VERSION, "configured_threshold": ROUTE_THRESHOLD,
        "signal": "independent bilingual route corroboration after fixed rules",
        "fallback": "clarify; offer human handoff on repeated missing evidence",
        "training": comparisons, "selected_threshold": threshold,
        "held_out_fixed_rules_only": measure(HELD_OUT),
        "held_out": measure(HELD_OUT, threshold),
    }


if __name__ == "__main__":
    print(json.dumps(calibration(), indent=2))
