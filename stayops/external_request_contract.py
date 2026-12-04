from typing import Literal

from pydantic import BaseModel, Field, model_validator

from stayops.request_schema import Detail, Identifier, Milestone, Priority, RequestType, Version

PROVIDER_PATH = "/v1/tickets"
PENDING_STATUS = "pending_reconciliation"
PENDING_ROW_STATUS = "pending"
FRESHNESS_MS = 30_000
STATUS_MAP = {
    "OPEN": "new",
    "DISPATCHED": "assigned",
    "WORKING": "in_progress",
    "FIXED": "resolved",
    "ARCHIVED": "closed",
}
STATUS_MILESTONES = {
    "OPEN": (), "DISPATCHED": ("assign",), "WORKING": ("assign", "start"),
    "FIXED": ("assign", "start", "resolve"), "ARCHIVED": ("assign", "start", "resolve"),
}
RemoteStatus = Literal["OPEN", "DISPATCHED", "WORKING", "FIXED", "ARCHIVED"]


class TicketCreate(BaseModel):
    type: RequestType
    category: Identifier | None
    place_id: Identifier | None
    description: Detail
    priority: Priority
    owner_kind: Literal["user", "visitor"]
    owner_id: Identifier
    reservation_id: Identifier | None


class TicketSnapshot(TicketCreate):
    id: Identifier
    hotel_id: Identifier
    operation_id: Identifier
    status: RemoteStatus
    version: Version
    registered_at: int = Field(strict=True, ge=0)
    updated_at: int = Field(strict=True, ge=0)
    assignee_id: Identifier | None
    milestones: dict[Milestone, int]
    public_comment: Detail | None

    @model_validator(mode="after")
    def validate_progress(self):
        expected = STATUS_MILESTONES[self.status]
        if set(self.milestones) != set(expected) or bool(expected) != bool(self.assignee_id):
            raise ValueError("Snapshot milestones and assignment must match the ticket status")
        times = [self.registered_at, *(self.milestones[name] for name in expected), self.updated_at]
        if times != sorted(times) or ("resolve" in expected and self.public_comment is None):
            raise ValueError("Invalid ticket timeline or missing resolution")
        return self


class TicketChange(BaseModel):
    expected_version: Version
    status: RemoteStatus
    assignee_id: Identifier | None = None
    public_comment: Detail | None = None


def is_fresh(checked_at, now):
    return checked_at is not None and now < checked_at + FRESHNESS_MS
