from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends, Request, Response
from pydantic import BaseModel, Field, StrictBool

from stayops.contracts import ExtensionRequest, Quote
from stayops.model_gateway import ModelTrace
from stayops.request_schema import Identifier, Version

BASE = "/api/v1/extension-operations"


class VersionedAction(BaseModel):
    expected_version: Version


class GuestConfirmation(VersionedAction):
    confirmed: StrictBool


class StaffDecision(VersionedAction):
    approved: StrictBool


class AgentEstimate(BaseModel):
    question: Annotated[str, Field(min_length=1, max_length=1000)]
    prepare_review: StrictBool = True


class ExtensionView(BaseModel):
    id: str
    state: Literal["draft", "awaiting_guest", "awaiting_staff", "approved", "executing",
                   "executed", "declined", "expired", "failed"]
    version: int
    quote: Quote
    failure: str | None
    updated_at: datetime
    allowed_actions: list[Literal["confirm", "decline", "approve", "execute", "reconcile"]]


class AgentResult(BaseModel):
    state: Literal["review", "quote", "clarify", "unavailable"]
    operation: ExtensionView | None
    quote: Quote | None
    steps: list[Literal["list_owned_stays", "quote_extension"]]
    models: list[ModelTrace]


def register_extensions(app, extensions, agent, current_session, writable_session):
    Reading = Annotated[dict, Depends(current_session)]
    Writing = Annotated[dict, Depends(writable_session)]

    @app.post(BASE, status_code=201, response_model=ExtensionView, operation_id="createExtensionReview")
    def create(payload: ExtensionRequest, actor: Writing, request: Request):
        return extensions.create(actor, payload, request.state.request_id)

    @app.get(BASE, response_model=list[ExtensionView], operation_id="listExtensionOperations")
    def list_operations(actor: Reading):
        return extensions.list(actor)

    @app.get(BASE + "/{operation_id}", response_model=ExtensionView, operation_id="getExtensionOperation")
    def get(operation_id: Identifier, actor: Reading):
        return extensions.get(actor, operation_id)

    @app.post(BASE + "/{operation_id}/confirmation", response_model=ExtensionView, operation_id="confirmExtensionQuote")
    def confirm(operation_id: Identifier, payload: GuestConfirmation, actor: Writing, request: Request):
        return extensions.confirm(actor, operation_id, payload.expected_version, payload.confirmed, request.state.request_id)

    @app.post(BASE + "/{operation_id}/decision", response_model=ExtensionView, operation_id="decideExtensionQuote")
    def decide(operation_id: Identifier, payload: StaffDecision, actor: Writing, request: Request):
        return extensions.decide(actor, operation_id, payload.expected_version, payload.approved, request.state.request_id)

    @app.post(BASE + "/{operation_id}/execution", response_model=ExtensionView, operation_id="executeOrReconcileExtension",
              responses={202: {"model": ExtensionView, "description": "Waiting for a definitive PMS outcome"}})
    def execute(operation_id: Identifier, payload: VersionedAction, actor: Writing, request: Request, response: Response):
        result = extensions.execute(actor, operation_id, payload.expected_version, request.state.request_id)
        if result["state"] == "executing":
            response.status_code = 202
        return result

    @app.post("/api/v1/me/extension-agent", response_model=AgentResult, operation_id="estimateExtensionWithAgent")
    def run_agent(payload: AgentEstimate, actor: Writing, request: Request):
        return agent.estimate(actor, payload.question, request.state.request_id, prepare_review=payload.prepare_review)
