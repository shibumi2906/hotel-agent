"""Experimental model planner with a closed list of estimate tools."""

from dataclasses import asdict
from time import perf_counter

from pydantic import ValidationError

from stayops.contracts import ExtensionRequest
from stayops.dialog import BOOKING_ID, ISO_DATE
from stayops.model_gateway import ExtensionStep, ModelUnavailable
from stayops.service_requests import require_role

MAX_STEPS = 3
TIME_BUDGET = 10


class ExtensionAgent:
    def __init__(self, extensions, gateway):
        self.extensions = extensions
        self.gateway = gateway

    def estimate(self, actor, question, trace_id, *, prepare_review=True):
        require_role(actor, "guest")
        deadline = perf_counter() + TIME_BUDGET
        steps, models = [], []
        stays = None

        def result(state, operation=None, quote=None):
            return {"state": state, "operation": operation, "quote": quote,
                    "steps": steps, "models": [asdict(call) for call in models]}

        bookings = {match.lower() for match in BOOKING_ID.findall(question)}
        if len(bookings) > 1 or len(set(ISO_DATE.findall(question))) > 1:
            return result("clarify")
        explicit = next(iter(bookings), None)
        if explicit:
            self.extensions.accounts.owned_reservations(actor, explicit)

        for _ in range(MAX_STEPS):
            try:
                step = ExtensionStep.model_validate(self.gateway.extension_step(
                    {"question": question, "stays": stays}, models, deadline,
                ))
            except (ModelUnavailable, ValidationError):
                return result("unavailable")
            if perf_counter() >= deadline:
                return result("unavailable")
            if step.tool == "clarify":
                return result("clarify")
            if step.tool == "list_owned_stays":
                if stays is not None or step.reservation_id is not None or step.end_date is not None:
                    return result("clarify")
                steps.append(step.tool)
                stays = owned_stays(self.extensions.accounts, self.extensions.pms, actor, deadline)
                if perf_counter() >= deadline:
                    return result("unavailable")
                continue
            if not step.reservation_id or not step.end_date or (explicit and step.reservation_id != explicit):
                return result("clarify")
            steps.append(step.tool)
            self.extensions.accounts.owned_reservations(actor, step.reservation_id)
            if perf_counter() >= deadline:
                return result("unavailable")
            reservation = self.extensions.pms.reservation(
                actor["hotel_id"], step.reservation_id, timeout=remaining(deadline),
            )
            if perf_counter() >= deadline:
                return result("unavailable")
            quote = self.extensions.quote(actor, ExtensionRequest(
                reservation_id=reservation.id, start_date=reservation.check_out, end_date=step.end_date,
            ), timeout=remaining(deadline))
            if perf_counter() >= deadline:
                return result("unavailable")
            if prepare_review:
                return result("review", self.extensions.review(actor, quote, trace_id))
            return result("quote", quote=quote)
        return result("clarify")

def owned_stays(accounts, pms, actor, deadline):
    ids = accounts.owned_reservations(actor)
    stays = []
    for reservation_id in ids:
        if perf_counter() >= deadline:
            break
        booking = pms.reservation(actor["hotel_id"], reservation_id, timeout=remaining(deadline))
        if booking.status == "in_house":
            stays.append({"id": booking.id, "check_out": booking.check_out.isoformat()})
    return stays

def remaining(deadline):
    return min(3, max(0.001, deadline - perf_counter()))
