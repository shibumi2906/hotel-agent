import os
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, Header, Request, Response, Security
from fastapi.security import APIKeyCookie
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from stayops.accounts import Accounts, COOKIE_NAME, SESSION_SECONDS, check_csrf
from stayops.ai_routes import register_ai
from stayops.contracts import (
    Availability, ExtensionRequest, Login, Problem, Quote, Reservation, SessionInfo, create_api,
)
from stayops.db import create_database_engine, hotels
from stayops.dialog_store import resolve_actor
from stayops.extension_agent import ExtensionAgent
from stayops.extension_routes import register_extensions
from stayops.extensions import Extensions
from stayops.external_requests import ExternalServiceRequestProvider, configured_client
from stayops.fixtures import load_demo
from stayops.model_gateway import OpenAIGateway, ScriptedGateway
from stayops.notification_store import inbox
from stayops.pms_client import PmsClient
from stayops.request_routes import register_requests
from stayops.service_agent import ServiceAgent
from stayops.token_budget import DailyTokenBudget

cookie = APIKeyCookie(name=COOKIE_NAME, scheme_name="Session", auto_error=False)
TOKEN = Annotated[str | None, Security(cookie)]
CSRF = Annotated[str | None, Header(alias="X-CSRF-Token")]
ASSETS = Path(__file__).parent


def create_web(engine, pms: PmsClient, secure_cookies=False, lifespan=None, gateway=None, request_clock=None,
               *, external_client=None, external_hotels=(), extension_clock=None):
    accounts = Accounts(engine)
    app = create_api("StayOps Core", lifespan)
    templates = Jinja2Templates(directory=ASSETS / "templates")
    app.mount("/static", StaticFiles(directory=ASSETS / "static"), name="static")

    def current_session(token: TOKEN):
        session = accounts.find_session(token)
        if session is None:
            raise Problem(401, "unauthorized")
        return session

    def writable_session(
        session: Annotated[dict, Depends(current_session)], submitted_csrf: CSRF = None,
    ):
        check_csrf(session, submitted_csrf)
        return session

    @app.get("/", include_in_schema=False)
    def home(request: Request):
        actor = resolve_actor(accounts, request.cookies.get(COOKIE_NAME))
        session = actor if actor and actor["role"] != "visitor" else None
        with engine.connect() as connection:
            properties = connection.execute(select(hotels).order_by(hotels.c.id)).mappings().all()
        hotel = next((row for row in properties if session and row["id"] == session["hotel_id"]), None)
        return templates.TemplateResponse(
            request=request, name="home.html",
            context={"session": session, "hotels": properties, "hotel": hotel, "chat_actor": actor},
        )

    @app.post("/api/v1/session", response_model=SessionInfo, operation_id="login")
    def login(payload: Login, request: Request, response: Response):
        token, session = accounts.login(
            payload, request.cookies.get(COOKIE_NAME), request.client.host if request.client else "",
        )
        response.set_cookie(
            COOKIE_NAME, token, max_age=SESSION_SECONDS, httponly=True,
            secure=secure_cookies, samesite="lax",
        )
        return session

    @app.delete("/api/v1/session", status_code=204, operation_id="logout")
    def logout(session: Annotated[dict, Depends(writable_session)]):
        accounts.revoke(session)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE_NAME, httponly=True, secure=secure_cookies, samesite="lax")
        return response

    @app.get("/api/v1/me/reservations", response_model=list[Reservation],
             operation_id="listMyReservations")
    def reservations(session: Annotated[dict, Depends(current_session)], reservation_id: str | None = None):
        ids = accounts.owned_reservations(session, reservation_id)
        return [pms.reservation(session["hotel_id"], booking_id) for booking_id in ids]

    @app.get("/api/v1/notifications", operation_id="listMyNotifications")
    def notifications(session: Annotated[dict, Depends(current_session)]):
        with engine.connect() as connection:
            return inbox(connection, session)

    @app.post("/api/v1/me/extension-quotes", response_model=Quote, operation_id="quoteMyExtension")
    def quote(payload: ExtensionRequest, session: Annotated[dict, Depends(writable_session)]):
        accounts.owned_reservations(session, payload.reservation_id)
        return pms.quote(session["hotel_id"], payload)

    @app.get("/api/v1/hotels/{hotel_id}/availability", response_model=Availability,
             operation_id="getHotelAvailability")
    def availability(hotel_id: str, start_date: date, end_date: date):
        with engine.connect() as connection:
            hotel_exists = connection.scalar(select(hotels.c.id).where(hotels.c.id == hotel_id))
        if hotel_exists is None:
            raise Problem(404, "not_found")
        return pms.availability(hotel_id, start_date, end_date)

    demo = load_demo()
    gateway = gateway or ScriptedGateway()
    extensions = Extensions(engine, pms, accounts, extension_clock)
    register_extensions(app, extensions, ExtensionAgent(extensions, gateway), current_session, writable_session)
    provider = ExternalServiceRequestProvider(engine, pms, demo, request_clock, client=external_client,
                                              external_hotels=external_hotels)
    service_agent = ServiceAgent(accounts, pms, provider, gateway)
    register_requests(app, provider, accounts, writable_session, templates, agent=service_agent)
    register_ai(app, engine, pms, accounts, gateway,
                datetime.fromisoformat(demo["clock"]), writable_session, secure_cookies, provider, demo)
    return app


def application():
    engine = create_database_engine()
    pms_http = httpx.Client(
        base_url=os.environ["STAYOPS_PMS_URL"], timeout=3, trust_env=False,
    )
    ai_http = httpx.Client(timeout=httpx.Timeout(5, connect=2), trust_env=False)
    external_client = configured_client()
    external_hotels = os.getenv("STAYOPS_EXTERNAL_HOTELS", "").split(",")
    gateway = ScriptedGateway()
    if os.getenv("STAYOPS_LLM_MODE", "scripted") == "real":
        gateway = OpenAIGateway(ai_http, os.environ["OPENAI_API_KEY"], os.environ["STAYOPS_OPENAI_MODEL"],
                                budget=DailyTokenBudget(engine))

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            ai_http.close()
            if external_client:
                external_client.http.close()
            pms_http.close()
            engine.dispose()

    return create_web(
        engine, PmsClient(pms_http, os.environ["STAYOPS_PMS_TOKEN"]),
        secure_cookies=os.getenv("STAYOPS_SECURE_COOKIES", "false").lower() == "true",
        lifespan=lifespan,
        gateway=gateway,
        external_client=external_client,
        external_hotels=[hotel.strip() for hotel in external_hotels if hotel.strip()],
    )
