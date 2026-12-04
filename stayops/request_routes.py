from typing import Annotated

from fastapi import Depends, Header, Query, Request, Response
from pydantic import BaseModel, StringConstraints

from stayops.accounts import COOKIE_NAME
from stayops.contracts import Problem
from stayops.dialog_store import resolve_actor
from stayops.request_schema import (
    DraftConfirm, DraftCreate, DraftReplace, Milestone, ReopenCreate, ReopenDecision, RequestType,
    Status, Transition,
)

KEY = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")]
BASE = "/api/v1/service-requests"
DRAFTS = "/api/v1/service-request-drafts"


class AssistedIssue(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


def register_requests(app, provider, accounts, writable_session, templates, *, agent):
    def current_actor(request: Request):
        actor = resolve_actor(accounts, request.cookies.get(COOKIE_NAME))
        if actor is None:
            raise Problem(401, "unauthorized")
        return actor

    Reading = Annotated[dict, Depends(current_actor)]
    Writing = Annotated[dict, Depends(writable_session)]

    @app.post("/api/v1/me/service-agent", operation_id="prepareServiceDraftWithAgent")
    def assisted_issue(payload: AssistedIssue, actor: Writing):
        return agent.draft(actor, payload.question)

    @app.post(DRAFTS, status_code=201, operation_id="createDraft")
    def create_draft(payload: DraftCreate, actor: Writing):
        return provider.create_draft(actor, payload)

    @app.get(DRAFTS + "/{id}", operation_id="getDraft")
    def get_draft(id: str, actor: Reading):
        return provider.get_draft(actor, id)

    @app.put(DRAFTS + "/{id}", operation_id="replaceDraft")
    def replace_draft(id: str, payload: DraftReplace, actor: Writing):
        return provider.replace_draft(actor, id, payload)

    @app.post(BASE, status_code=201, responses={200: {"description": "Previously committed request"},
              202: {"description": "Awaiting external provider confirmation"}},
              operation_id="confirmServiceRequest")
    def confirm(payload: DraftConfirm, actor: Writing, key: KEY, request: Request, response: Response):
        result, created = provider.confirm(actor, payload, key, request.state.request_id)
        if result["status"] == "pending_reconciliation":
            response.status_code = 202
        elif not created:
            response.status_code = 200
        return result

    @app.get(BASE, operation_id="listServiceRequests")
    def list_requests(actor: Reading, status: Status | None = None, type: RequestType | None = None,
                      assignee_id: str | None = None, overdue: Milestone | None = None):
        return provider.list(actor, status, type, assignee_id, overdue)

    @app.get(BASE + "/{id}", operation_id="getServiceRequest")
    def get_request(id: str, actor: Reading):
        return provider.get(actor, id)

    @app.post(BASE + "/{id}/transitions", operation_id="transitionServiceRequest")
    def transition(id: str, payload: Transition, actor: Writing, request: Request):
        return provider.transition(actor, id, payload, request.state.request_id)

    @app.post(BASE + "/{id}/reopen-requests", status_code=201,
              responses={200: {"description": "Previously committed reopen request"}}, operation_id="requestReopen")
    def request_reopen(id: str, payload: ReopenCreate, actor: Writing, key: KEY,
                       request: Request, response: Response):
        result, created = provider.request_reopen(actor, id, payload, key, request.state.request_id)
        if not created:
            response.status_code = 200
        return result

    @app.get(BASE + "/{id}/reopen-requests/{request_id}", operation_id="getReopenRequest")
    def get_reopen(id: str, request_id: str, actor: Reading):
        return provider.get_reopen(actor, id, request_id)

    @app.post(BASE + "/{id}/reopen-requests/{request_id}/decision", operation_id="decideReopenRequest")
    def decide_reopen(id: str, request_id: str, payload: ReopenDecision, actor: Writing, request: Request):
        return provider.decide_reopen(actor, id, request_id, payload, request.state.request_id)

    @app.get("/api/v1/request-events", operation_id="getRequestEvents")
    def audit(actor: Reading, after: Annotated[int, Query(ge=0)] = 0,
              limit: Annotated[int, Query(ge=1, le=200)] = 100):
        return provider.get_updates(actor, after, limit)

    @app.get("/requests/{id}", include_in_schema=False)
    def detail(id: str, actor: Reading, request: Request):
        item = provider.get(actor, id)
        return templates.TemplateResponse(request=request, name="request.html", context={
            "item": item, "actor": actor, **provider.form_options(actor, item),
        })
