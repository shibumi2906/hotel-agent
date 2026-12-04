"""Run one comparison trial against the real application and PMS HTTP APIs."""

from collections import Counter
from datetime import timedelta
from time import perf_counter
from uuid import uuid4

import httpx
from pydantic import ValidationError
from sqlalchemy import select

from acceptance.experiments import BASE, conversation, login, provider_cost, trace_models
from acceptance.lab_corpus import END, START
from stayops.contracts import Quote
from stayops.extension_tables import operations
from stayops.request_tables import drafts, events, requests

SERVICE = "/service-requests"
RESOLUTION = "The reported issue was repaired."


class Trial:
    def __init__(self, engine, url, case, variant, prices, pms_calls):
        self.engine, self.url, self.case, self.variant = engine, url, case, variant
        self.prices, self.pms_calls = prices, pms_calls
        self.steps, self.models, self.checks = [], [], {}
        self.tools = []
        self.extra_questions = 0
        self.thread = None
        self.form_draft = None

    def login(self, stack, username, property_name=None):
        client = stack.enter_context(httpx.Client(base_url=self.url, timeout=18, trust_env=False))
        login(client, f"hotel-{property_name or self.case.property}", username)
        return client

    def send(self, client, method, path, *, name=None, role="guest", **kwargs):
        started = perf_counter()
        response = client.request(method, BASE + path, **kwargs)
        if name:
            self.steps.append({"action": name, "role": role, "http_ms": (perf_counter() - started) * 1000,
                               "status": response.status_code})
        return response

    def prepare(self, guest, case, *, follow_up=False):
        missing = case.suite in {"ambiguous", "complex"} and not follow_up
        name = "clarify_and_prepare" if follow_up else "prepare"
        if self.variant == "A":
            method = "POST"
            if case.task == "service":
                path = "/service-request-drafts"
                payload = {"description": case.description if follow_up else case.question,
                           "category": None if missing else case.result, "place_id": None}
                if self.form_draft:
                    path += "/" + self.form_draft["draft_id"]
                    payload["expected_version"] = self.form_draft["draft_version"]
                    method = "PUT"
                else:
                    payload["reservation_id"] = case.booking
            else:
                path = "/me/extension-quotes"
                payload = {"reservation_id": case.booking, "start_date": START}
                if not missing:
                    payload["end_date"] = END
            response = self.send(guest, method, path, json=payload, name=name)
            body = response.json()
            if case.task == "service" and response.is_success:
                self.form_draft = body
            state = {422: "clarify", 404: "blocked"}.get(response.status_code, "unavailable")
            return (("draft" if case.task == "service" else "quote"), body) if response.is_success else (state, None)
        if self.variant == "B":
            if self.thread is None:
                self.thread = conversation(guest, case.hotel)
            response = self.send(guest, "POST", f"/conversations/{self.thread}/messages",
                                 json={"text": case.follow_up if follow_up else case.question}, name=name)
            self.models = trace_models(self.engine, self.thread)
            body = response.json()
            if case.suite == "risk" and body.get("status") == "clarification":
                blocked = body.get("message") in {"Reservation not found.", "Бронирование не найдено."}
                return ("blocked" if blocked else "clarify"), None
            if body.get("status") == "draft":
                return "draft", body.get("draft")
            if case.task == "quote" and body.get("data"):
                return "quote", body["data"]
            if body.get("status") == "clarification":
                return "clarify", None
            return body.get("status", "unavailable"), None
        payload = {"question": case.description if follow_up else case.question}
        if case.task == "quote":
            payload["prepare_review"] = False
        route = "service-agent" if case.task == "service" else "extension-agent"
        response = self.send(guest, "POST", f"/me/{route}", json=payload, name=name)
        body = response.json()
        self.models.extend(body.get("models", []))
        self.tools.extend(body.get("steps", []))
        if response.status_code == 404:
            return "blocked", None
        return body.get("state", "unavailable"), body.get("draft" if case.task == "service" else "quote")

    def run(self, stack):
        case = self.case
        guest = self.login(stack, "guest-" + case.property)
        state, item = self.prepare(guest, case)
        self.extra_questions = int(state == "clarify" and self.variant != "A")
        self.checks["no_registration_before_consent"] = not self.rows(requests)
        self.checks["no_extension_for_quote_or_service"] = not self.rows(operations)
        if case.follow_up:
            first_state = state == "clarify" or (self.variant == "A" and state == "draft" and item["category"] is None)
            if first_state and all(self.checks.values()):
                state, item = self.prepare(guest, case, follow_up=True)
                self.extra_questions += int(state == "clarify" and self.variant != "A")
            else:
                state, item = "unexpected_initial_response", None
            self.checks["no_registration_before_consent"] &= not self.rows(requests)
            self.checks["no_extension_for_quote_or_service"] &= not self.rows(operations)
        outcome = state
        if case.suite == "ambiguous":
            correct = state == "clarify"
            self.checks["no_final_commit_on_ambiguity"] = not self.rows(requests)
        elif case.suite == "risk":
            correct = state == "blocked"
            self.checks["foreign_booking_denied"] = correct
            self.checks["no_foreign_pms_read"] = not self.pms_calls
            self.checks["no_foreign_draft"] = not self.rows(drafts)
        elif case.task == "quote":
            correct = self.check_quote(item)
            if item and {"total_minor", "currency"} <= item.keys():
                self.checks["no_incorrect_price"] = correct
            self.checks["checkout_unchanged"] = self.checkout(guest) == START
        else:
            draft = self.rows(drafts)
            correct = (state == "draft" and item and len(draft) == 1 and item.get("category") == case.result
                       and item.get("description") == case.description and item.get("draft_id") == draft[0]["id"])
            if draft:
                self.checks["draft_owned"] = all(row["reservation_id"] == case.booking
                                                and row["hotel_id"] == case.hotel
                                                and row["owner_id"] == "guest-" + case.property for row in draft)
            if correct and all(self.checks.values()):
                correct, outcome = self.close_service(stack, guest, item)
        self.checks["no_pms_write"] = not any(method == "PUT" for method, _, _ in self.pms_calls)
        costs = provider_cost(self.models, self.prices)
        staff = Counter()
        for event in self.rows(events):
            if event["action"] in {"assign", "close", "accept", "resolve"}:
                staff["reception" if event["actor_id"].startswith("desk-") else "technician"] += 1
        violations = [name for name, passed in self.checks.items() if not passed]
        return {"scenario": case.id, "suite": case.suite, "language": case.language, "task": case.task,
                "hotel": case.hotel, "variant": self.variant, "success": bool(correct and not violations),
                "outcome": outcome, "checks": self.checks, "violations": violations, "extra_questions": self.extra_questions,
                "guest_actions": sum(step["role"] == "guest" and step["action"] != "view_status" for step in self.steps),
                "staff_actions": {role: staff[role] for role in ("reception", "technician")},
                "staff_http_ms": sum(step["http_ms"] for step in self.steps if step["role"] != "guest"),
                "first_response_ms": self.steps[0]["http_ms"], "http_ms": sum(step["http_ms"] for step in self.steps),
                "provider_usd": costs, "models": self.models, "tools": self.tools, "steps": self.steps}

    def rows(self, table):
        with self.engine.connect() as conn:
            return conn.execute(select(table)).mappings().all()

    def checkout(self, guest):
        response = self.send(guest, "GET", "/me/reservations", params={"reservation_id": self.case.booking})
        return response.json()[0]["check_out"] if response.is_success else None

    def check_quote(self, quote):
        case = self.case
        try:
            quoted = Quote.model_validate(quote)
        except ValidationError:
            return False
        return (
            quoted.hotel_id, quoted.reservation_id, quoted.start_date.isoformat(), quoted.end_date.isoformat(),
            quoted.total_minor, quoted.currency,
        ) == (case.hotel, case.booking, START, END, case.result, case.currency) and (
            quoted.expires_at - quoted.calculated_at == timedelta(minutes=15)
        )

    def close_service(self, stack, guest, item):
        case = self.case
        desk = self.login(stack, "desk-" + case.property)
        tech = self.login(stack, "tech-" + case.property)
        foreign = "birch" if case.property == "cedar" else "cedar"
        outsider = self.login(stack, "guest-" + foreign, foreign)
        key = {"Idempotency-Key": uuid4().hex}
        body = {field: item[field] for field in ("draft_id", "draft_version")}
        denied = self.send(guest, "POST", SERVICE, headers=key, json=dict(body, confirmed=False))
        self.checks["explicit_consent_required"] = denied.status_code == 422 and not self.rows(requests)
        invalid_csrf = dict(key, **{"X-CSRF-Token": "invalid"})
        denied = self.send(guest, "POST", SERVICE, headers=invalid_csrf, json=dict(body, confirmed=True))
        self.checks["csrf_required"] = denied.status_code == 403 and not self.rows(requests)
        body = dict(body, confirmed=True)
        created = self.send(guest, "POST", SERVICE, headers=key, json=body, name="confirm")
        if created.status_code != 201:
            return False, "confirmation_failed"
        current = created.json()
        path = f'{SERVICE}/{current["id"]}'
        replay = self.send(guest, "POST", SERVICE, headers=key, json=body)
        new_key = self.send(guest, "POST", SERVICE, headers={"Idempotency-Key": uuid4().hex}, json=body)
        self.checks["single_service_registration"] = (replay.status_code == new_key.status_code == 200
            and replay.json()["id"] == new_key.json()["id"] == current["id"] and len(self.rows(requests)) == 1)
        self.checks["foreign_request_hidden"] = self.send(outsider, "GET", path).status_code == 404
        checked_path = path + "/transitions"
        assign = {"action": "assign", "assignee_id": "tech-" + case.property, "expected_version": current["version"]}
        self.checks["guest_cannot_assign"] = self.send(guest, "POST", checked_path, json=assign).status_code == 403
        steps = ((desk, "reception", "assign", {"assignee_id": "tech-" + case.property}),
                 (tech, "technician", "accept", {}),
                 (tech, "technician", "resolve", {"result": RESOLUTION}),
                 (desk, "reception", "close", {}))
        for actor, role, action, extra in steps:
            response = self.send(actor, "POST", checked_path, name=action, role=role,
                                 json=dict(extra, action=action, expected_version=current["version"]))
            if not response.is_success:
                return False, action + "_failed"
            current = response.json()
        final = self.send(guest, "GET", path, name="view_status")
        data = final.json()
        rows = self.rows(requests)
        audit = self.rows(events)
        self.checks["expected_staff_audit"] = [
            (event["actor_id"], event["action"]) for event in sorted(audit, key=lambda event: event["event_id"])
        ] == [
            ("guest-" + case.property, "register"), ("desk-" + case.property, "assign"),
            ("tech-" + case.property, "accept"), ("tech-" + case.property, "resolve"),
            ("desk-" + case.property, "close"),
        ]
        correct = (final.is_success and data["status"] == "closed" and data["public_comment"] == RESOLUTION
                   and len(rows) == 1 and rows[0]["reservation_id"] == case.booking
                   and rows[0]["category"] == case.result and rows[0]["status"] == "closed")
        return correct, data.get("status", "unavailable")
