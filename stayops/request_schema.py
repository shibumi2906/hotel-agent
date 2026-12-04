from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictBool, StringConstraints

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Detail = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Version = Annotated[int, Field(strict=True, ge=1)]
Priority = Literal["normal", "high", "urgent"]
Status = Literal["new", "assigned", "in_progress", "resolved", "closed", "pending_reconciliation"]
RequestType = Literal["service", "escalation"]
Milestone = Literal["assign", "start", "resolve"]


class DraftDetails(BaseModel):
    category: Identifier | None
    place_id: Identifier | None
    description: Detail


class DraftCreate(DraftDetails):
    reservation_id: Identifier
    conversation_id: Identifier | None = None


class DraftReplace(DraftDetails):
    expected_version: Version


class Confirmation(BaseModel):
    confirmed: StrictBool


class DraftConfirm(Confirmation):
    draft_id: Identifier
    draft_version: Version


class Handoff(Confirmation):
    reason: Detail


class Transition(BaseModel):
    action: Literal["assign", "accept", "resolve", "close", "reopen", "comment", "classify", "change_priority"]
    expected_version: Version
    assignee_id: Identifier | None = None
    result: Detail | None = None
    reason: Detail | None = None
    priority: Priority | None = None
    public_comment: Detail | None = None
    staff_comment: Detail | None = None
    category: Identifier | None = None
    place_id: Identifier | None = None


class ReopenCreate(BaseModel):
    cycle: Version
    comment: Detail


class ReopenDecision(BaseModel):
    expected_version: Version
    decision: Literal["accept", "reject"]
    public_reason: Detail | None = None
