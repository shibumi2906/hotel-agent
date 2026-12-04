"""Bounded planning for service drafts. Confirmation stays on the shared route."""

from dataclasses import asdict
from time import perf_counter

from pydantic import ValidationError

from stayops.dialog import BOOKING_ID, rule_intent, service_category
from stayops.extension_agent import MAX_STEPS, TIME_BUDGET, owned_stays
from stayops.model_gateway import ModelUnavailable, ServiceStep
from stayops.request_schema import DraftCreate
from stayops.service_requests import require_role


class ServiceAgent:
    def __init__(self, accounts, pms, provider, gateway):
        self.accounts = accounts
        self.pms = pms
        self.provider = provider
        self.gateway = gateway

    def draft(self, actor, question):
        require_role(actor, "guest")
        deadline = perf_counter() + TIME_BUDGET
        steps, models = [], []
        stays = None

        def result(state, draft=None):
            return {"state": state, "draft": draft, "steps": steps, "models": [asdict(call) for call in models]}

        if rule_intent(question) in {"blocked", "emergency", "handoff"}:
            return result("clarify")
        bookings = {match.lower() for match in BOOKING_ID.findall(question)}
        if len(bookings) > 1:
            return result("clarify")
        booking = next(iter(bookings), None)
        if booking:
            self.accounts.owned_reservations(actor, booking)
        category = service_category(question)
        for _ in range(MAX_STEPS):
            try:
                step = ServiceStep.model_validate(self.gateway.service_step({
                    "question": question, "reservation_id": booking, "category": category, "stays": stays,
                }, models, deadline))
            except (ModelUnavailable, ValidationError):
                return result("unavailable")
            if perf_counter() >= deadline:
                return result("unavailable")
            if step.tool == "clarify":
                return result("clarify")
            if step.tool == "list_owned_stays":
                if stays is not None or step.reservation_id is not None:
                    return result("clarify")
                steps.append(step.tool)
                stays = owned_stays(self.accounts, self.pms, actor, deadline)
                if perf_counter() >= deadline:
                    return result("unavailable")
                continue
            candidate = booking or (stays[0]["id"] if stays and len(stays) == 1 else None)
            if not candidate or not category or step.reservation_id != candidate:
                return result("clarify")
            steps.append(step.tool)
            draft = self.provider.create_draft(actor, DraftCreate(
                reservation_id=candidate, description=question, category=category, place_id=None,
            ))
            return result("draft", draft)
        return result("clarify")
