from datetime import date, datetime
from pathlib import PurePath
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import Depends, File, Form, Header, Request, Response, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from stayops.accounts import COOKIE_NAME, SESSION_SECONDS, check_csrf
from stayops.contracts import Problem
from stayops.db import hotels
from stayops.dialog import BOOKING_ID, Dialogue, RU, rule_intent
from stayops.dialog_store import create_conversation, load_history, record_turn, resolve_actor, waiting_reply
from stayops.knowledge import MAX_FILE, Knowledge
from stayops.reception_dialog import ReceptionDialogue
from stayops.request_routes import KEY
from stayops.request_schema import Detail, Handoff

CSRF = Annotated[str | None, Header(alias="X-CSRF-Token")]


class ConversationStart(BaseModel):
    hotel_id: str = Field(min_length=1, max_length=64)


class NewMessage(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class StaffMessage(BaseModel):
    text: Detail


def register_ai(app, engine, pms, accounts, gateway, clock, writable_session, secure_cookies, provider, demo):
    knowledge = Knowledge(engine)
    reception = ReceptionDialogue(provider, lambda text: rule_intent(text) == "emergency", BOOKING_ID)
    dialog = Dialogue(knowledge, gateway, accounts, pms, clock, provider, reception, demo.get("emergency_contacts", {}))
    limiter = Lock()
    counts = {}
    interval = int(monotonic() // 60)

    def load_hotel(hotel_id):
        with engine.connect() as conn:
            hotel = conn.execute(select(hotels).where(hotels.c.id == hotel_id)).mappings().one_or_none()
        if hotel is None:
            raise Problem(404, "not_found")
        return hotel

    def actor_from(request: Request):
        active = resolve_actor(accounts, request.cookies.get(COOKIE_NAME))
        if active is None:
            raise Problem(401, "unauthorized")
        return active

    def admin(session: Annotated[dict, Depends(writable_session)]):
        if session["role"] != "admin":
            raise Problem(403, "forbidden")
        return session

    def rate_limit(client):
        nonlocal interval
        now = int(monotonic() // 60)
        with limiter:
            if interval != now:
                interval = now
                counts.clear()
            if counts.get(client, 0) >= 24:
                raise Problem(429, "rate_limited", headers={"Retry-After": str(60 - int(monotonic() % 60))})
            counts[client] = counts.get(client, 0) + 1

    @app.post("/api/v1/conversations", status_code=201, operation_id="createConversation")
    def start(payload: ConversationStart, request: Request, response: Response, submitted_csrf: CSRF = None):
        rate_limit(request.client.host if request.client else "")
        actor = resolve_actor(accounts, request.cookies.get(COOKIE_NAME))
        if actor is not None:
            if actor["hotel_id"] != payload.hotel_id:
                raise Problem(404, "not_found")
            check_csrf(actor, submitted_csrf)
        load_hotel(payload.hotel_id)
        result, token = create_conversation(engine, payload.hotel_id, actor)
        if token:
            response.set_cookie(COOKIE_NAME, token, max_age=SESSION_SECONDS, httponly=True,
                                secure=secure_cookies, samesite="lax")
        return result

    @app.get("/api/v1/conversations/{id}/messages", operation_id="getMessages")
    def history(id: str, actor: Annotated[dict, Depends(actor_from)]):
        return load_history(engine, id, actor)

    @app.post("/api/v1/conversations/{id}/messages", operation_id="postMessage")
    def send(id: str, payload: NewMessage, request: Request,
             actor: Annotated[dict, Depends(actor_from)], submitted_csrf: CSRF = None):
        check_csrf(actor, submitted_csrf)
        rate_limit(request.client.host if request.client else "")
        text = payload.text.strip()
        if not text:
            raise Problem(422, "invalid_request")
        history = load_history(engine, id, actor)
        with engine.connect() as conn:
            handler = reception.handler(id, conn)
        request_id = request.state.request_id
        if handler and rule_intent(text) != "emergency":
            language = "ru" if RU.search(text) else "en"
            response = waiting_reply(language, request_id)
            trace = {"request_id": request_id, "route": "staff", "language": language,
                     "outcome": "staff_handling", "models": [], "source_ids": []}
        else:
            response, trace = dialog.process(actor, load_hotel(actor["hotel_id"]), text, history, request_id, id)
        return record_turn(engine, id, actor, text, response, trace)

    @app.post("/api/v1/conversations/{id}/handoffs", status_code=201,
              responses={200: {"description": "Previously committed escalation"},
                         202: {"description": "Awaiting external provider confirmation"}},
              operation_id="handoffConversation")
    def handoff(id: str, payload: Handoff, key: KEY, request: Request, response: Response,
                actor: Annotated[dict, Depends(actor_from)], submitted_csrf: CSRF = None):
        check_csrf(actor, submitted_csrf)
        item, created = reception.handoff(actor, id, payload, key, request.state.request_id)
        if item["status"] == "pending_reconciliation":
            response.status_code = 202
        elif not created:
            response.status_code = 200
        return item

    @app.get("/api/v1/service-requests/{id}/conversation", operation_id="getReceptionConversation")
    def reception_history(id: str, request: Request):
        return reception.read(actor_from(request), id)

    @app.post("/api/v1/service-requests/{id}/conversation/{action}", operation_id="controlReceptionConversation")
    def reception_control(id: str, action: Literal["takeover", "resume"], request: Request,
                          actor: Annotated[dict, Depends(writable_session)]):
        return reception.operate(actor, id, action, request.state.request_id)

    @app.post("/api/v1/service-requests/{id}/conversation-replies", operation_id="replyAsReception")
    def reception_reply(id: str, payload: StaffMessage, request: Request,
                        actor: Annotated[dict, Depends(writable_session)]):
        return reception.operate(actor, id, "reply", request.state.request_id, payload.text)

    @app.get("/knowledge/{id}", response_class=PlainTextResponse, operation_id="openKnowledgeCitation")
    def citation(id: str, request: Request):
        actor = resolve_actor(accounts, request.cookies.get(COOKIE_NAME))
        if actor is None:
            raise Problem(404, "not_found")
        hotel = load_hotel(actor["hotel_id"])
        now = datetime.now(ZoneInfo(hotel["timezone"])).date()
        row = knowledge.cite(actor["hotel_id"], actor["role"], id, now)
        return PlainTextResponse(f'{row["heading"]}\n\n{row["body"]}\n\nVersion {row["version"]}')

    @app.post("/api/v1/knowledge/imports", status_code=201, operation_id="importKnowledge")
    def import_knowledge(
        session: Annotated[dict, Depends(admin)],
        file: Annotated[UploadFile, File()],
        kind: Annotated[Literal["faq_csv", "document_markdown"], Form()],
        language: Annotated[Literal["en", "ru"], Form()],
        visibility: Annotated[Literal["public", "guest", "staff"], Form()],
        source_key: Annotated[str | None, Form(max_length=96)] = None,
        valid_from: Annotated[date | None, Form()] = None,
        valid_until: Annotated[date | None, Form()] = None,
    ):
        key = source_key or PurePath(file.filename or "").stem.lower()
        try:
            data = file.file.read(MAX_FILE + 1)
        finally:
            file.file.close()
        return knowledge.create_preview(session["hotel_id"], session["user_id"], key, kind,
                                        language, visibility, data, valid_from, valid_until)

    @app.post("/api/v1/knowledge/versions/{id}/publish", operation_id="publishKnowledge")
    def publish(id: str, session: Annotated[dict, Depends(admin)]):
        return knowledge.change_status(session["hotel_id"], id, "published")

    @app.post("/api/v1/knowledge/versions/{id}/withdraw", operation_id="withdrawKnowledge")
    def withdraw(id: str, session: Annotated[dict, Depends(admin)]):
        return knowledge.change_status(session["hotel_id"], id, "withdrawn")
