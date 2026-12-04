"""Durable REST simulator for the external service request contract."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from secrets import compare_digest
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, Header, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from stayops.contracts import Problem, create_api
from stayops.external_request_contract import PROVIDER_PATH, TicketChange, TicketCreate, TicketSnapshot
from stayops.fixtures import load_demo
from stayops.request_schema import Identifier

STEPS = {"OPEN": {"DISPATCHED"}, "DISPATCHED": {"DISPATCHED", "WORKING"},
         "WORKING": {"WORKING", "FIXED"}, "FIXED": {"ARCHIVED"}, "ARCHIVED": set()}
MILESTONES = {"DISPATCHED": "assign", "WORKING": "start", "FIXED": "resolve"}
bearer = HTTPBearer(auto_error=False)


def create_simulator(path, demo, token, operator_token, *, drop_create_response=False, clock=None):
    if not token or not operator_token or token == operator_token:
        raise ValueError("Set distinct simulator service and operator tokens")
    app = create_api("Hotel Agent External Ticket Simulator")
    hotels = {hotel["id"] for hotel in demo["hotels"]}
    roles = {(row["hotel_id"], row["id"]): row["role"] for row in demo["actors"]}
    clock = clock or (lambda: datetime.now(UTC))

    @contextmanager
    def database(write=False):
        with closing(sqlite3.connect(path)) as conn, conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn

    with database() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                hotel_id TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                id TEXT NOT NULL,
                snapshot TEXT NOT NULL,
                PRIMARY KEY (hotel_id, operation_id),
                UNIQUE (hotel_id, id)
            )
        """)

    def authorization(secret):
        def authorize(hotel_id: Annotated[str, Header(alias="X-Hotel-Id")],
                      credential: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]):
            if credential is None or not compare_digest(credential.credentials.encode(), secret.encode()):
                raise Problem(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
            if hotel_id not in hotels:
                raise Problem(404, "not_found")
            return hotel_id
        return authorize

    Service = Annotated[str, Depends(authorization(token))]
    Operator = Annotated[str, Depends(authorization(operator_token))]

    def snapshot(record, missing="not_found"):
        if record is None:
            raise Problem(404, missing)
        return TicketSnapshot.model_validate_json(record[0])

    def by_operation(conn, hotel_id, key):
        return conn.execute("SELECT snapshot FROM tickets WHERE hotel_id = ? AND operation_id = ?",
                            (hotel_id, key)).fetchone()

    def by_id(conn, hotel_id, ticket_id):
        return conn.execute("SELECT snapshot FROM tickets WHERE hotel_id = ? AND id = ?",
                            (hotel_id, ticket_id)).fetchone()

    @app.get("/health/live", include_in_schema=False)
    def live():
        return {"status": "ok"}

    @app.post(PROVIDER_PATH, response_model=TicketSnapshot, status_code=201,
              responses={200: {"description": "Idempotent replay"}, 504: {"description": "Outcome unknown"}})
    def create(payload: TicketCreate, hotel_id: Service, response: Response,
               key: Annotated[Identifier, Header(alias="Idempotency-Key")]):
        with database(write=True) as conn:
            record = by_operation(conn, hotel_id, key)
            if record is not None:
                existing = snapshot(record)
                if existing.model_dump(include=set(TicketCreate.model_fields)) != payload.model_dump():
                    raise Problem(409, "idempotency_conflict")
                response.status_code = 200
                return existing
            now = int(clock().timestamp() * 1000)
            item = TicketSnapshot(**payload.model_dump(), id=uuid4().hex, hotel_id=hotel_id, operation_id=key,
                                  status="OPEN", version=1, registered_at=now, updated_at=now,
                                  assignee_id=None, milestones={}, public_comment=None)
            conn.execute("INSERT INTO tickets (hotel_id, operation_id, id, snapshot) VALUES (?, ?, ?, ?)",
                         (hotel_id, key, item.id, item.model_dump_json()))
        if drop_create_response:
            raise Problem(504, "outcome_unknown")
        return item

    @app.get(PROVIDER_PATH + "/by-operation/{key}", response_model=TicketSnapshot)
    def get_by_operation(key: Identifier, hotel_id: Service):
        with database() as conn:
            return snapshot(by_operation(conn, hotel_id, key), "operation_not_found")

    @app.get(PROVIDER_PATH + "/{ticket_id}", response_model=TicketSnapshot)
    def get_ticket(ticket_id: Identifier, hotel_id: Service):
        with database() as conn:
            return snapshot(by_id(conn, hotel_id, ticket_id))

    @app.post(PROVIDER_PATH + "/{ticket_id}/changes", response_model=TicketSnapshot)
    def change_ticket(ticket_id: Identifier, payload: TicketChange, hotel_id: Operator):
        with database(write=True) as conn:
            item = snapshot(by_id(conn, hotel_id, ticket_id))
            if item.version != payload.expected_version:
                raise Problem(409, "version_conflict")
            if payload.status not in STEPS[item.status]:
                raise Problem(409, "invalid_transition")
            assignee = payload.assignee_id or item.assignee_id
            role = roles.get((hotel_id, assignee))
            if role != "technician" and not (item.type == "escalation" and role == "reception"):
                raise Problem(422, "invalid_assignee")
            if payload.status == "FIXED" and not payload.public_comment:
                raise Problem(422, "resolution_required")
            item.version += 1
            item.status = payload.status
            item.assignee_id = assignee
            item.updated_at = max(item.updated_at, int(clock().timestamp() * 1000))
            if payload.public_comment is not None:
                item.public_comment = payload.public_comment
            milestone = MILESTONES.get(item.status)
            if milestone:
                item.milestones.setdefault(milestone, item.updated_at)
            conn.execute("UPDATE tickets SET snapshot = ? WHERE hotel_id = ? AND id = ?",
                         (item.model_dump_json(), hotel_id, item.id))
            return item

    return app


def application():
    return create_simulator(os.environ["STAYOPS_EXTERNAL_SIMULATOR_DB"], load_demo(),
                            os.environ["STAYOPS_EXTERNAL_TOKEN"], os.environ["STAYOPS_EXTERNAL_OPERATOR_TOKEN"],
                            drop_create_response=os.getenv("STAYOPS_EXTERNAL_DROP_CREATE_RESPONSE") == "true")
