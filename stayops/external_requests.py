"""External ServiceRequestProvider backed by a versioned REST projection."""

import os

import httpx
from pydantic import ValidationError
from sqlalchemy import insert, select, update

from stayops.contracts import Problem
from stayops.db import lock_hotel
from stayops.external_request_contract import (
    PENDING_ROW_STATUS, PENDING_STATUS, PROVIDER_PATH, STATUS_MAP, TicketCreate, TicketSnapshot, is_fresh,
)
from stayops.notification_store import enqueue, enqueue_group_threshold
from stayops.request_tables import external_requests, requests
from stayops.service_requests import ServiceRequestProvider, fields, timestamp


class ProviderUnavailable(Exception):
    pass


class ExternalTicketClient:
    def __init__(self, http, token):
        self.http = http
        self.token = token

    def snapshot(self, method, path, hotel_id, *, absent=False, **kwargs):
        try:
            response = self.http.request(method, PROVIDER_PATH + path, headers={
                "Authorization": f"Bearer {self.token}", "X-Hotel-Id": hotel_id,
                **kwargs.pop("headers", {}),
            }, **kwargs)
            if absent and response.status_code == 404 and response.json().get("code") == "operation_not_found":
                return None
            response.raise_for_status()
            return TicketSnapshot.model_validate_json(response.content)
        except (httpx.HTTPError, ValueError, AttributeError) as error:
            raise ProviderUnavailable from error

    def fetch(self, row, link):
        hotel_id, operation_id = row["hotel_id"], row["id"]
        if link["external_id"]:
            return self.snapshot("GET", f'/{link["external_id"]}', hotel_id)
        found = self.snapshot("GET", f"/by-operation/{operation_id}", hotel_id, absent=True)
        if found is not None:
            return found
        return self.snapshot("POST", "", hotel_id, headers={"Idempotency-Key": operation_id},
                             json=fields(row, *TicketCreate.model_fields))


def configured_client():
    url = os.getenv("STAYOPS_EXTERNAL_URL")
    return (ExternalTicketClient(httpx.Client(base_url=url, timeout=3, trust_env=False),
                                 os.environ["STAYOPS_EXTERNAL_TOKEN"]) if url else None)


class ExternalServiceRequestProvider(ServiceRequestProvider):
    def __init__(self, engine, pms, demo, clock=None, *, client=None, external_hotels=()):
        super().__init__(engine, pms, demo, clock)
        self.client = client
        self.external_hotels = frozenset(external_hotels)
        if self.external_hotels - {hotel["id"] for hotel in demo["hotels"]}:
            raise ValueError("Unknown hotel in STAYOPS_EXTERNAL_HOTELS")
        if self.external_hotels and self.client is None:
            raise ValueError("Set STAYOPS_EXTERNAL_URL for externally managed hotels")

    def external_link(self, conn, row):
        return conn.execute(select(external_requests).filter_by(
            hotel_id=row["hotel_id"], request_id=row["id"],
        )).mappings().one_or_none()

    def create(self, conn, actor, trace, now, request_type, details, *, confirmation_key, **context):
        if actor["hotel_id"] not in self.external_hotels:
            return super().create(conn, actor, trace, now, request_type, details,
                                  confirmation_key=confirmation_key, **context)
        row = self.initial_request(conn, actor, now, request_type, details, **context)
        try:
            TicketCreate.model_validate(fields(row, *TicketCreate.model_fields))
        except ValidationError as error:
            raise Problem(422, "invalid_external_request") from error
        row["status"] = PENDING_ROW_STATUS
        conn.execute(insert(requests).values(**row))
        conn.execute(insert(external_requests).values(hotel_id=row["hotel_id"], request_id=row["id"],
                                                      confirmation_key=confirmation_key, trace_id=trace))
        self.event(conn, actor, trace, row, "external_confirmation", now)
        return self.view(conn, actor, row)

    def complete_creation(self, actor, result):
        if result["status"] == PENDING_STATUS:
            self.sync(actor["hotel_id"], result["id"], pending_only=True)
            return self.get(actor, result["id"])
        return result

    def require_local_workflow(self, conn, row):
        if self.external_link(conn, row):
            raise Problem(409, "external_workflow")

    def capabilities(self, actor):
        base = super().capabilities(actor)
        if actor["hotel_id"] in self.external_hotels:
            return {"provider": "external", "authoritative": True, "pending_reconciliation": True,
                    "staff_workflow": "external"}
        return base

    def list(self, actor, status=None, type=None, assignee_id=None, overdue=None):
        return super().list(actor, PENDING_ROW_STATUS if status == PENDING_STATUS else status, type, assignee_id, overdue)

    def view(self, conn, actor, row, now=None):
        result = super().view(conn, actor, row, now)
        link = self.external_link(conn, row)
        if link is None:
            return result
        now = self.now() if now is None else now
        pending = link["external_version"] is None
        state = "pending_reconciliation" if pending else ("current" if self.client and is_fresh(
            link["checked_at"], now) else "stale")
        result.update(allowed_actions=[], synchronization={
            "state": state, "last_confirmed_at": None if pending else result["updated_at"],
        })
        if pending:
            result.update(status=PENDING_STATUS, operation_id=row["id"])
            if actor["role"] in {"guest", "visitor"}:
                result.update(idempotency_key=link["confirmation_key"], request_id=link["trace_id"])
            for key in ("registered_at", "cycle_started_at", "deadlines", "updated_at"):
                result.pop(key, None)
        elif actor["role"] in {"reception", "technician"}:
            result.update(provider_ref=link["external_id"], provider_version=link["external_version"])
        if state != "current" and "overdue" in result:
            result["overdue"] = []
        return result

    def tick(self):
        with self.engine.connect() as conn:
            items = conn.execute(select(external_requests.c.hotel_id, external_requests.c.request_id)
                                 .order_by(external_requests.c.hotel_id, external_requests.c.request_id)).all()
        for hotel_id, request_id in items:
            self.sync(hotel_id, request_id)

    def sync(self, hotel_id, request_id, *, pending_only=False):
        if self.client is None:
            return
        with self.engine.begin() as conn:
            # Serialize submission with API retries, polling and notification writes for this property.
            lock_hotel(conn, hotel_id)
            row = conn.execute(select(requests).filter_by(hotel_id=hotel_id, id=request_id)).mappings().one()
            link = self.external_link(conn, row)
            if link is None or (pending_only and link["external_id"]):
                return
            update_link = update(external_requests).where(external_requests.c.request_id == request_id)
            try:
                snapshot = self.client.fetch(row, link)
                self.validate_snapshot(row, link, snapshot)
                if snapshot.assignee_id:
                    self.reassigned(conn, row, snapshot.assignee_id)
            except (ProviderUnavailable, Problem):
                conn.execute(update_link.values(checked_at=None))
                return
            now = self.now()
            previous = link["external_version"]
            if previous is None or snapshot.version > previous:
                self.apply_snapshot(conn, row, link, snapshot, now)
            if previous is None or snapshot.version >= previous:
                conn.execute(update_link.values(external_id=snapshot.id, external_version=snapshot.version,
                                                checked_at=now))

    def validate_snapshot(self, row, link, snapshot):
        if (snapshot.hotel_id != row["hotel_id"] or snapshot.operation_id != row["id"]
                or (link["external_id"] and snapshot.id != link["external_id"])
                or snapshot.model_dump(include=set(TicketCreate.model_fields)) != fields(row, *TicketCreate.model_fields)):
            raise ProviderUnavailable

    def apply_snapshot(self, conn, row, link, snapshot, now):
        status = STATUS_MAP[snapshot.status]
        changes = dict(status=status, assignee_id=snapshot.assignee_id, public_comment=snapshot.public_comment,
                       milestones=snapshot.milestones, updated_at=snapshot.updated_at,
                       registered_at=snapshot.registered_at, cycle_started_at=snapshot.registered_at,
                       deadlines=self.deadlines(row["priority"], snapshot.registered_at), version=row["version"] + 1)
        registered = link["external_version"] is None
        if registered:
            changes["group_id"] = self.group(conn, dict(row, **changes))
        updated = dict(row, **changes)
        conn.execute(update(requests).where(requests.c.id == row["id"]).values(**changes))
        actor = {"role": "system", "user_id": "external-provider"}
        action = "register" if registered else "external_sync"
        self.event(conn, actor, link["trace_id"], updated, action, now, previous=fields(row, *changes),
                   current=dict(changes, provider_ref=snapshot.id, provider_version=snapshot.version))
        if registered:
            enqueue_group_threshold(conn, updated, now)
        if "resolve" in snapshot.milestones and "resolve" not in row["milestones"] and row["owner_kind"] == "user":
            enqueue(conn, updated, "resolved", now)
