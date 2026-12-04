"""The persisted state machine for guest-approved stay extensions."""

from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import insert, select, update

from stayops.contracts import ExtensionRequest, Problem, Quote
from stayops.db import lock_hotel, memberships, reservation_links
from stayops.extension_tables import extension_events, operations
from stayops.service_requests import require_role, timestamp

TRANSITIONS = {
    "draft": {"awaiting_guest"},
    "awaiting_guest": {"awaiting_staff", "declined", "expired"},
    "awaiting_staff": {"approved", "declined", "expired"},
    "approved": {"executing", "expired", "failed"},
    "executing": {"executed", "expired", "failed"},
}
EXPIRABLE = {"awaiting_guest", "awaiting_staff", "approved"}
CHANGED = {"stay_not_active", "checkout_date_changed", "no_availability", "quote_changed"}


class Extensions:
    def __init__(self, engine, pms, accounts, clock=None):
        self.engine = engine
        self.pms = pms
        self.accounts = accounts
        self.clock = clock or (lambda: datetime.now(UTC))

    @contextmanager
    def write(self, actor):
        with self.engine.begin() as conn:
            lock_hotel(conn, actor["hotel_id"])
            yield conn

    def quote(self, actor, payload, *, timeout=None):
        self.accounts.owned_reservations(actor, payload.reservation_id)
        return self.pms.quote(actor["hotel_id"], payload, timeout=timeout)

    def role(self, conn, hotel_id, user_id):
        return conn.scalar(select(memberships.c.role).filter_by(hotel_id=hotel_id, user_id=user_id))

    def owns(self, conn, hotel_id, user_id, reservation_id):
        return conn.scalar(select(reservation_links.c.reservation_id).filter_by(
            hotel_id=hotel_id, user_id=user_id, reservation_id=reservation_id,
        )) is not None and self.role(conn, hotel_id, user_id) == "guest"

    def scope(self, actor):
        require_role(actor, "guest", "reception")
        query = select(operations).where(operations.c.hotel_id == actor["hotel_id"])
        if actor["role"] == "guest":
            owned = select(reservation_links.c.reservation_id).filter_by(
                hotel_id=actor["hotel_id"], user_id=actor["user_id"],
            )
            return query.where(operations.c.owner_id == actor["user_id"], operations.c.reservation_id.in_(owned))
        return query.where(operations.c.guest_agreed.is_(True))

    def find(self, conn, actor, operation_id):
        row = conn.execute(self.scope(actor).where(operations.c.id == operation_id)).mappings().one_or_none()
        if row is None:
            raise Problem(404, "not_found")
        return row

    def quote_expired(self, row):
        return self.clock() >= Quote.model_validate(row["quote"]).expires_at

    def view(self, actor, row):
        state, failure = row["state"], row["failure"]
        if state in EXPIRABLE and self.quote_expired(row):
            state, failure = "expired", "quote_expired"
        actions = {
            ("guest", "awaiting_guest"): ["confirm", "decline"],
            ("reception", "awaiting_staff"): ["approve", "decline"],
            ("reception", "approved"): ["execute"],
            ("reception", "executing"): ["reconcile"],
        }
        return {"id": row["id"], "state": state, "version": row["version"], "quote": row["quote"],
                "failure": failure, "updated_at": timestamp(row["updated_at"]),
                "allowed_actions": actions.get((actor["role"], state), [])}

    def list(self, actor):
        with self.engine.connect() as conn:
            rows = conn.execute(self.scope(actor).order_by(operations.c.updated_at.desc(), operations.c.id)).mappings()
            return [self.view(actor, row) for row in rows]

    def get(self, actor, operation_id):
        with self.engine.connect() as conn:
            return self.view(actor, self.find(conn, actor, operation_id))

    def audit(self, conn, actor, trace, row):
        conn.execute(insert(extension_events).values(
            operation_id=row["id"], version=row["version"], state=row["state"], actor_id=actor["user_id"],
            trace_id=trace, at=row["updated_at"], failure=row["failure"],
        ))

    def move(self, conn, actor, trace, row, state, **fields):
        if state not in TRANSITIONS.get(row["state"], ()):
            raise Problem(409, "invalid_extension_transition")
        changes = dict(fields, state=state, version=row["version"] + 1,
                       updated_at=int(self.clock().timestamp() * 1000))
        conn.execute(update(operations).where(operations.c.id == row["id"]).values(**changes))
        row = dict(row, **changes)
        self.audit(conn, actor, trace, row)
        return row

    def create(self, actor, payload, trace):
        return self.review(actor, self.quote(actor, payload), trace)

    def review(self, actor, quote, trace):
        require_role(actor, "guest")
        hotel_id, owner_id = actor["hotel_id"], actor["user_id"]
        with self.write(actor) as conn:
            if hotel_id != quote.hotel_id or not self.owns(conn, hotel_id, owner_id, quote.reservation_id):
                raise Problem(404, "not_found")
            if self.clock() >= quote.expires_at:
                raise Problem(409, "quote_expired")
            row = dict(id=uuid4().hex, hotel_id=hotel_id, owner_id=owner_id, reservation_id=quote.reservation_id,
                       quote=quote.model_dump(mode="json"), state="draft", version=1,
                       updated_at=int(self.clock().timestamp() * 1000), failure=None)
            conn.execute(insert(operations).values(**row))
            self.audit(conn, actor, trace, row)
            return self.view(actor, self.move(conn, actor, trace, row, "awaiting_guest"))

    def check_version(self, row, expected):
        if row["version"] != expected:
            raise Problem(409, "version_conflict")

    def expire(self, conn, actor, trace, row):
        if row["state"] in EXPIRABLE and self.quote_expired(row):
            return self.move(conn, actor, trace, row, "expired", failure="quote_expired")
        return row

    def confirm(self, actor, operation_id, expected, agreed, trace):
        require_role(actor, "guest")
        with self.write(actor) as conn:
            row = self.find(conn, actor, operation_id)
            if row["guest_version"] == expected and row["guest_agreed"] == agreed:
                return self.view(actor, row)
            self.check_version(row, expected)
            if row["state"] != "awaiting_guest":
                raise Problem(409, "invalid_extension_transition")
            row = self.expire(conn, actor, trace, row)
            if row["state"] == "awaiting_guest":
                state = "awaiting_staff" if agreed else "declined"
                row = self.move(conn, actor, trace, row, state, guest_version=expected, guest_agreed=agreed)
            return self.view(actor, row)

    def decide(self, actor, operation_id, expected, approved, trace):
        require_role(actor, "reception")
        with self.write(actor) as conn:
            row = self.find(conn, actor, operation_id)
            if (row["decision_version"], row["decision_by"], row["approved"]) == (expected, actor["user_id"], approved):
                return self.view(actor, row)
            self.check_version(row, expected)
            if row["state"] != "awaiting_staff":
                raise Problem(409, "invalid_extension_transition")
            row = self.expire(conn, actor, trace, row)
            if row["state"] == "awaiting_staff":
                if approved and not self.owns(conn, row["hotel_id"], row["owner_id"], row["reservation_id"]):
                    raise Problem(409, "authorization_changed")
                row = self.move(conn, actor, trace, row, "approved" if approved else "declined",
                                decision_version=expected, decision_by=actor["user_id"], approved=approved)
            return self.view(actor, row)

    def authorized_execution(self, conn, actor, row):
        hotel_id = row["hotel_id"]
        return (self.owns(conn, hotel_id, row["owner_id"], row["reservation_id"])
                and self.role(conn, hotel_id, row["decision_by"]) == "reception"
                and self.role(conn, hotel_id, actor["user_id"]) == "reception")

    def prepare_execution(self, conn, actor, trace, row, expected):
        self.check_version(row, expected)
        row = self.expire(conn, actor, trace, row)
        if row["state"] == "expired":
            return row
        if not self.authorized_execution(conn, actor, row):
            return self.move(conn, actor, trace, row, "failed", failure="authorization_changed")
        quote = Quote.model_validate(row["quote"])
        try:
            fresh = self.pms.quote(row["hotel_id"], ExtensionRequest(
                reservation_id=quote.reservation_id, start_date=quote.start_date, end_date=quote.end_date,
            ))
        except Problem as error:
            if error.detail not in CHANGED:
                raise
            return self.move(conn, actor, trace, row, "failed", failure=error.detail)
        if (quote.total_minor, quote.currency) != (fresh.total_minor, fresh.currency):
            return self.move(conn, actor, trace, row, "failed", failure="quote_changed")
        row = self.expire(conn, actor, trace, row)
        if row["state"] == "expired":
            return row
        return self.move(conn, actor, trace, row, "executing", execution_version=expected)

    def execute(self, actor, operation_id, expected, trace):
        require_role(actor, "reception")
        with self.write(actor) as conn:
            row = self.find(conn, actor, operation_id)
            if row["state"] == "approved":
                row = self.prepare_execution(conn, actor, trace, row, expected)
            elif row["state"] == "executing":
                if expected not in {row["version"], row["execution_version"]}:
                    raise Problem(409, "version_conflict")
            elif row["state"] not in {"failed", "expired", "executed"}:
                raise Problem(409, "invalid_extension_transition")
        if row["state"] == "executing":
            row = self.reconcile(actor, operation_id, trace)
        return self.view(actor, row)

    def reconcile(self, actor, operation_id, trace):
        # The executing state commits before the first network write. The PMS
        # ledger serializes replays and definitive rejections for the same key.
        with self.write(actor) as conn:
            row = self.find(conn, actor, operation_id)
            if row["state"] != "executing":
                return row
            quote = Quote.model_validate(row["quote"])
            try:
                result = self.pms.extension_result(row["hotel_id"], operation_id, quote)
                if result is None:
                    abort = not self.authorized_execution(conn, actor, row)
                    result = self.pms.extension_result(row["hotel_id"], operation_id, quote, apply=True, abort=abort)
            except Problem as error:
                if error.status_code != 503:
                    raise
                return row
            if result.outcome == "applied":
                return self.move(conn, actor, trace, row, "executed")
            state = "expired" if result.outcome == "quote_expired" else "failed"
            return self.move(conn, actor, trace, row, state, failure=result.outcome)
