from datetime import date, datetime
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field
from starlette.exceptions import HTTPException

Role = Literal["guest", "reception", "technician", "admin"]


class Login(BaseModel):
    hotel_id: str = Field(min_length=1, max_length=64)
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256, json_schema_extra={"writeOnly": True})


class SessionInfo(BaseModel):
    hotel_id: str
    role: Role
    csrf_token: str


class Reservation(BaseModel):
    id: str
    hotel_id: str
    room_type_id: str
    place_id: str | None = None
    status: Literal["confirmed", "in_house", "checked_out", "cancelled"]
    check_in: date
    check_out: date
    hotel_timezone: str
    rate_plan_id: str
    cancellation_deadline: datetime | None = None
    cancellation_fee_minor: int | None = Field(default=None, ge=0)
    currency: str = Field(pattern="^[A-Z]{3}$")


class CategoryAvailability(BaseModel):
    id: str
    name: str
    available: bool


class Availability(BaseModel):
    hotel_id: str
    start_date: date
    end_date: date
    categories: list[CategoryAvailability]


class ExtensionRequest(BaseModel):
    reservation_id: str = Field(min_length=1, max_length=64)
    start_date: date
    end_date: date


class Quote(BaseModel):
    id: str
    hotel_id: str
    reservation_id: str
    start_date: date
    end_date: date
    total_minor: int = Field(ge=0)
    currency: str = Field(pattern="^[A-Z]{3}$")
    calculated_at: AwareDatetime
    expires_at: AwareDatetime


class ExtensionWrite(BaseModel):
    quote: Quote
    abort: bool = False


class ExtensionOutcome(BaseModel):
    operation_id: str
    hotel_id: str
    quote: Quote
    outcome: Literal["applied", "authorization_changed", "quote_expired", "quote_changed",
                     "no_availability", "checkout_date_changed", "stay_not_active"]


class Problem(HTTPException):
    def __init__(self, status: int, code: str, *, headers=None, data=None):
        super().__init__(status, detail=code, headers=headers)
        self.data = data or {}


def create_api(title: str, lifespan=None):
    app = FastAPI(title=title, version="1.2-stage.3", lifespan=lifespan)

    @app.middleware("http")
    async def request_metadata(request: Request, call_next):
        request.state.request_id = uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException):
        code = error.detail if isinstance(error, Problem) else {
            404: "not_found", 405: "method_not_allowed",
        }.get(error.status_code, "http_error")
        return JSONResponse(
            {"code": code, "request_id": request.state.request_id,
             **(error.data if isinstance(error, Problem) else {})},
            status_code=error.status_code,
            headers=error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, _error: RequestValidationError):
        return JSONResponse(
            {"code": "invalid_request", "request_id": request.state.request_id},
            status_code=422,
        )

    return app

