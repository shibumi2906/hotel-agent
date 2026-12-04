import os
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from secrets import compare_digest
from typing import Annotated
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import Depends, Header, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from stayops.contracts import (
    Availability, CategoryAvailability, ExtensionOutcome, ExtensionRequest, ExtensionWrite, Problem, Quote,
    Reservation, create_api,
)
from stayops.fixtures import load_demo
from stayops.pms_extension_store import ExtensionLedger
from stayops.request_schema import Identifier

bearer = HTTPBearer(auto_error=False, scheme_name="PmsService")


def nights_between(start: date, end: date):
    count = (end - start).days
    if not 1 <= count <= 366:
        raise Problem(422, "invalid_date_range")
    return [start + timedelta(days=offset) for offset in range(count)]


def create_pms(data, token: str, unavailable=False, *, database=":memory:", clock=None, drop_extension_response=False):
    if not token:
        raise ValueError("The PMS service token must be set")
    ledger = ExtensionLedger(database)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            ledger.conn.close()

    app = create_api("Hotel Agent PMS Simulator", lifespan)
    clock = clock or (lambda: datetime.now(UTC))
    hotels = {hotel["id"]: hotel for hotel in data["hotels"]}
    plans = {(row["hotel_id"], row["id"]): row for row in data["rate_plans"]}
    inventory = {
        (row["hotel_id"], row["room_type_id"], date.fromisoformat(row["night"])): row
        for row in data["availability"]
    }
    reservations = {}
    for row in data["reservations"]:
        hotel_id = row["hotel_id"]
        plan = plans[hotel_id, row["rate_plan_id"]]
        reservations[hotel_id, row["id"]] = Reservation(
            **row, hotel_timezone=hotels[hotel_id]["timezone"],
            cancellation_fee_minor=plan["cancellation_fee_minor"], currency=plan["currency"],
        )
    simulated_today = datetime.fromisoformat(data["clock"])

    @app.get("/health/live", include_in_schema=False)
    def live():
        return {"status": "ok"}

    def authorize(
        hotel_id: Annotated[str, Header(alias="X-Hotel-Id")],
        credential: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
    ):
        if credential is None or not compare_digest(
            credential.credentials.encode(), token.encode()
        ):
            raise Problem(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
        if unavailable:
            raise Problem(503, "pms_unavailable")
        if hotel_id not in hotels:
            raise Problem(404, "not_found")
        return hotel_id

    def find_reservation(hotel_id, reservation_id):
        reservation = reservations.get((hotel_id, reservation_id))
        if reservation is None:
            raise Problem(404, "not_found")
        checkout = ledger.checkout(hotel_id, reservation_id)
        return reservation.model_copy(update={"check_out": date.fromisoformat(checkout)}) if checkout else reservation

    def available_rates(hotel_id, category, dates):
        rows = [inventory.get((hotel_id, category, night)) for night in dates]
        if any(row is None or row["rooms_available"] <= ledger.consumption(hotel_id, category, night)
               for night, row in zip(dates, rows)):
            return None
        return rows

    @app.get("/v1/reservations/{id}", response_model=Reservation, operation_id="pmsGetReservation")
    def get_reservation(id: str, hotel_id: Annotated[str, Depends(authorize)]):
        with ledger.transaction():
            return find_reservation(hotel_id, id)

    @app.get("/v1/availability", response_model=Availability, operation_id="pmsGetAvailability")
    def get_availability(
        start_date: date, end_date: date, hotel_id: Annotated[str, Depends(authorize)],
    ):
        dates = nights_between(start_date, end_date)
        with ledger.transaction():
            categories = [
                CategoryAvailability(id=row["id"], name=row["name"],
                                     available=available_rates(hotel_id, row["id"], dates) is not None)
                for row in data["room_types"] if row["hotel_id"] == hotel_id
            ]
        return Availability(
            hotel_id=hotel_id, start_date=start_date, end_date=end_date, categories=categories,
        )

    def price(hotel_id, reservation, payload):
        dates = nights_between(payload.start_date, payload.end_date)
        local_today = simulated_today.astimezone(ZoneInfo(reservation.hotel_timezone)).date()
        if reservation.status != "in_house" or not (
            reservation.check_in <= local_today < reservation.check_out
        ):
            raise Problem(409, "stay_not_active")
        if payload.start_date != reservation.check_out:
            raise Problem(409, "checkout_date_changed")
        rows = available_rates(hotel_id, reservation.room_type_id, dates)
        if rows is None:
            raise Problem(409, "no_availability")
        if any(row["currency"] != reservation.currency for row in rows):
            raise Problem(503, "pms_unavailable")
        return sum(row["rate_minor"] for row in rows)

    @app.post("/v1/extension-quotes", response_model=Quote, operation_id="pmsQuoteExtension")
    def get_quote(payload: ExtensionRequest, hotel_id: Annotated[str, Depends(authorize)]):
        with ledger.transaction():
            reservation = find_reservation(hotel_id, payload.reservation_id)
            total = price(hotel_id, reservation, payload)
            calculated_at = clock()
        return Quote(
            id=f"quote-{uuid4().hex}", hotel_id=hotel_id, **payload.model_dump(),
            total_minor=total, currency=reservation.currency,
            calculated_at=calculated_at, expires_at=calculated_at + timedelta(minutes=15),
        )

    @app.get("/v1/extensions/{operation_id}", response_model=ExtensionOutcome, operation_id="pmsFindExtension")
    def find_extension(operation_id: Identifier, hotel_id: Annotated[str, Depends(authorize)]):
        with ledger.transaction():
            result = ledger.get(hotel_id, operation_id)
        if result is None:
            raise Problem(404, "extension_operation_not_found")
        return result

    @app.put("/v1/extensions/{operation_id}", response_model=ExtensionOutcome, operation_id="pmsApplyExtension")
    def apply_extension(operation_id: Identifier, payload: ExtensionWrite, hotel_id: Annotated[str, Depends(authorize)]):
        quote = payload.quote
        if quote.hotel_id != hotel_id:
            raise Problem(404, "not_found")
        with ledger.transaction(write=True):
            previous = ledger.get(hotel_id, operation_id)
            if previous is not None:
                if previous.quote != quote:
                    raise Problem(409, "idempotency_conflict")
                return previous
            reservation = find_reservation(hotel_id, quote.reservation_id)
            if payload.abort:
                outcome = "authorization_changed"
            elif clock() >= quote.expires_at:
                outcome = "quote_expired"
            else:
                try:
                    total = price(hotel_id, reservation, quote)
                    same_terms = (total, reservation.currency) == (quote.total_minor, quote.currency)
                    outcome = "applied" if same_terms else "quote_changed"
                except Problem as error:
                    if error.status_code != 409:
                        raise
                    outcome = error.detail
            result = ExtensionOutcome(operation_id=operation_id, hotel_id=hotel_id, quote=quote, outcome=outcome)
            ledger.save(result, reservation.room_type_id)
        if drop_extension_response:
            raise Problem(504, "extension_outcome_unknown")
        return result

    return app


def application():
    return create_pms(
        load_demo(), os.environ["STAYOPS_PMS_TOKEN"],
        unavailable=os.getenv("STAYOPS_PMS_UNAVAILABLE", "false").lower() == "true",
        database=os.getenv("STAYOPS_PMS_EXTENSION_DB", ":memory:"),
        drop_extension_response=os.getenv("STAYOPS_PMS_DROP_EXTENSION_RESPONSE", "false").lower() == "true",
    )
