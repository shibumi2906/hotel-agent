import json
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from sqlalchemy import func, insert, select, update

from stayops.contracts import Problem
from stayops.db import hotels, lock_hotel, memberships, reservation_links
from stayops.dialog_store import conversations, reserve_turn, save_turn, turn_owner
from stayops.notification_store import enqueue, enqueue_group_threshold
from stayops.request_tables import drafts, draft_versions, events, groups, idempotency, reopens, requests
from stayops.sla import ACTIVE, MINUTE, overdue_milestones

DAY = 1440 * MINUTE
FINISHED = {"resolved", "closed"}
PRIORITY_RANK = {"normal": 0, "high": 1, "urgent": 2}
PRIORITY_FLOOR = {"plumbing": "high", "emergency": "urgent"}
DETAIL_FIELDS = ("category", "place_id", "description")


def timestamp(value):
    return datetime.fromtimestamp(value / 1000, UTC).isoformat()


def fields(row, *keys):
    return {key: row[key] for key in keys}


def require_role(actor, *roles):
    if actor["role"] not in roles:
        raise Problem(403, "forbidden")


def owner(actor):
    if actor["role"] == "visitor":
        return "visitor", actor["owner_id"]
    return "user", actor["user_id"]


def identity(actor):
    kind, actor_id = owner(actor)
    return {"hotel_id": actor["hotel_id"], "owner_kind": kind, "owner_id": actor_id}


class ServiceRequestProvider:
    def __init__(self, engine, pms, demo, clock=None):
        self.engine = engine
        self.pms = pms
        self.clock = clock or (lambda: datetime.now(UTC))
        self.places = {(row["hotel_id"], row["id"]) for row in demo["places"]}
        self.rooms = {(row["hotel_id"], row["id"]) for row in demo["places"] if row.get("room_type_id")}
        self.categories = set(demo["categories"])
        self.sla = json.loads(Path("stage-0/demo-sla.json").read_text(encoding="utf-8"))

    def now(self):
        return int(self.clock().timestamp() * 1000)

    @contextmanager
    def write(self, actor):
        with self.engine.begin() as conn:
            lock_hotel(conn, actor["hotel_id"])
            yield conn

    def owned_stay(self, conn, actor, reservation_id):
        require_role(actor, "guest")
        owned = conn.scalar(select(reservation_links.c.reservation_id).filter_by(
            hotel_id=actor["hotel_id"], user_id=actor["user_id"], reservation_id=reservation_id,
        ))
        if owned is None:
            raise Problem(404, "not_found")
        return self.pms.reservation(actor["hotel_id"], reservation_id)

    def active_stay(self, conn, actor, reservation_id):
        stay = self.owned_stay(conn, actor, reservation_id)
        if stay.status != "in_house":
            raise Problem(409, "stay_not_active")
        return stay

    def conversation(self, conn, actor, conversation_id):
        scope = dict(actor, **identity(actor))
        if not conn.scalar(select(conversations.c.id).where(*turn_owner(conversation_id, scope))):
            raise Problem(404, "not_found")

    def checked_details(self, hotel_id, details):
        if details.get("category") is not None and details["category"] not in self.categories:
            raise Problem(422, "invalid_category")
        if details.get("place_id") is not None and (hotel_id, details["place_id"]) not in self.places:
            raise Problem(422, "invalid_place")
        return details

    def draft_details(self, actor, stay, payload):
        details = self.checked_details(actor["hotel_id"], payload.model_dump(include=set(DETAIL_FIELDS)))
        details["place_id"] = details["place_id"] or stay.place_id
        if (actor["hotel_id"], details["place_id"]) in self.rooms and details["place_id"] != stay.place_id:
            raise Problem(404, "not_found")
        return details

    def draft_view(self, row):
        return dict(fields(row, *DETAIL_FIELDS), draft_id=row["draft_id"], draft_version=row["version"],
                    expires_at=timestamp(row["expires_at"]))

    def show_draft(self, conn, draft_id, version, details):
        row = dict(details, draft_id=draft_id, version=version, expires_at=self.now() + 15 * MINUTE)
        conn.execute(insert(draft_versions).values(**row))
        return self.draft_view(row)

    def create_draft(self, actor, payload):
        with self.write(actor) as conn:
            stay = self.active_stay(conn, actor, payload.reservation_id)
            if payload.conversation_id:
                self.conversation(conn, actor, payload.conversation_id)
            details = self.draft_details(actor, stay, payload)
            draft_id = uuid4().hex
            conn.execute(insert(drafts).values(
                id=draft_id, hotel_id=actor["hotel_id"], owner_id=actor["user_id"],
                reservation_id=stay.id, conversation_id=payload.conversation_id, version=1,
            ))
            return self.show_draft(conn, draft_id, 1, details)

    def owned_draft(self, conn, actor, draft_id):
        require_role(actor, "guest")
        row = conn.execute(select(drafts).filter_by(
            id=draft_id, hotel_id=actor["hotel_id"], owner_id=actor["user_id"],
        )).mappings().one_or_none()
        if row is None:
            raise Problem(404, "not_found")
        return row

    def current_draft(self, conn, draft):
        return conn.execute(select(draft_versions).filter_by(
            draft_id=draft["id"], version=draft["version"],
        )).mappings().one()

    def get_draft(self, actor, draft_id):
        with self.engine.connect() as conn:
            return self.draft_view(self.current_draft(conn, self.owned_draft(conn, actor, draft_id)))

    def replace_draft(self, actor, draft_id, payload):
        with self.write(actor) as conn:
            draft = self.owned_draft(conn, actor, draft_id)
            if draft["version"] != payload.expected_version:
                raise Problem(409, "version_conflict")
            if conn.scalar(select(requests.c.id).where(requests.c.draft_id == draft_id)):
                raise Problem(409, "draft_confirmed")
            current = self.current_draft(conn, draft)
            stay = self.active_stay(conn, actor, draft["reservation_id"])
            details = self.draft_details(actor, stay, payload)
            if fields(current, *DETAIL_FIELDS) == details and self.now() < current["expires_at"]:
                return self.draft_view(current)
            version = draft["version"] + 1
            conn.execute(update(drafts).where(drafts.c.id == draft_id).values(version=version))
            return self.show_draft(conn, draft_id, version, details)

    def retry(self, conn, actor, operation, key, body):
        kind, actor_id = owner(actor)
        scope = dict(hotel_id=actor["hotel_id"], actor_kind=kind, actor_id=actor_id,
                     operation=operation, key=key)
        fingerprint = sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        row = conn.execute(select(idempotency).filter_by(**scope)).mappings().one_or_none()
        if row and row["fingerprint"] != fingerprint:
            raise Problem(409, "idempotency_conflict")
        return dict(scope, fingerprint=fingerprint), row["response"] if row else None

    def remember(self, conn, scope, response):
        conn.execute(insert(idempotency).values(**scope, response=response))

    def confirm(self, actor, payload, key, trace):
        result, created = self.prepare_confirmation(actor, payload, key, trace)
        result = self.complete_creation(actor, result)
        return result, created

    def complete_creation(self, actor, result):
        return result

    def prepare_confirmation(self, actor, payload, key, trace):
        if not payload.confirmed:
            raise Problem(422, "confirmation_required")
        with self.write(actor) as conn:
            draft = self.owned_draft(conn, actor, payload.draft_id)
            retry, result = self.retry(conn, actor, "confirm", key, payload.model_dump())
            if result:
                return result, False
            if draft["version"] != payload.draft_version:
                raise Problem(409, "version_conflict")
            existing = conn.execute(select(requests).where(requests.c.draft_id == draft["id"])).mappings().one_or_none()
            if existing:
                result = self.view(conn, actor, existing)
                self.remember(conn, retry, result)
                return result, False
            version = self.current_draft(conn, draft)
            if self.now() >= version["expires_at"]:
                raise Problem(409, "draft_expired")
            stay = self.active_stay(conn, actor, draft["reservation_id"])
            now = self.now()
            if now >= version["expires_at"]:
                raise Problem(409, "draft_expired")
            details = fields(version, *DETAIL_FIELDS)
            if (actor["hotel_id"], details["place_id"]) in self.rooms and details["place_id"] != stay.place_id:
                raise Problem(409, "draft_place_changed")
            result = self.create(conn, actor, trace, now, "service", details, confirmation_key=key, **fields(
                draft, "reservation_id", "conversation_id"), draft_id=draft["id"], draft_version=draft["version"])
            if draft["conversation_id"]:
                self.receipt(conn, actor, draft["conversation_id"], result, trace, "confirm_draft")
            self.remember(conn, retry, result)
            return result, True

    def receipt(self, conn, actor, conversation_id, item, trace, route):
        scope = turn_owner(conversation_id, dict(actor, **identity(actor)))
        position = reserve_turn(conn, scope)
        save_turn(conn, conversation_id, position, "", {
            "status": "answered", "request_id": trace, "sources": [], "service_request": item,
            "message": (f'{item["number"]} · Awaiting provider confirmation'
                        if item["status"] == "pending_reconciliation" else item["number"]),
        }, {"request_id": trace, "route": route, "outcome": "answered", "source_ids": [], "models": []})

    def deadlines(self, priority, began):
        return {name: began + minutes * MINUTE for name, minutes in self.sla["thresholds"][priority].items()}

    def group(self, conn, row):
        if row["type"] != "service" or not row["category"] or not row["place_id"]:
            return None
        window = row["registered_at"] // DAY * DAY
        scope = dict(fields(row, "hotel_id", "place_id", "category"), window_start=window)
        current = conn.scalar(select(groups.c.id).filter_by(**scope))
        if current is None:
            current = uuid4().hex
            conn.execute(insert(groups).values(**scope, id=current))
        return current

    def initial_request(self, conn, actor, now, request_type, details, **context):
        sequence = conn.scalar(select(func.count()).select_from(requests).where(
            requests.c.hotel_id == actor["hotel_id"],
        )) + 1
        priority = PRIORITY_FLOOR.get(details["category"], "normal")
        return dict(identity(actor), **details, **context, type=request_type, id=uuid4().hex,
                    number=f"SR-{sequence:04d}", priority=priority, version=1, status="new", cycle=1,
                    registered_at=now, updated_at=now, cycle_started_at=now, sla_version=self.sla["version"],
                    deadlines=self.deadlines(priority, now), milestones={}, staff_comments=[], public_comment=None,
                    assignee_id=None)

    def create(self, conn, actor, trace, now, request_type, details, *, confirmation_key, **context):
        row = self.initial_request(conn, actor, now, request_type, details, **context)
        row["group_id"] = self.group(conn, row)
        conn.execute(insert(requests).values(**row))
        self.event(conn, actor, trace, row, "register", now, current=row)
        enqueue_group_threshold(conn, row, now)
        return self.view(conn, actor, row)

    def event(self, conn, actor, trace, row, action, now, *, previous=None, current=None, reason=None):
        conn.execute(insert(events).values(
            hotel_id=row["hotel_id"], service_request_id=row["id"], request_id=trace, actor_id=owner(actor)[1],
            action=action, cycle=row["cycle"], version=row["version"], at=now, previous=previous,
            current=current, reason=reason,
        ))

    def scope(self, actor):
        require_role(actor, "guest", "visitor", "reception", "technician")
        query = select(requests).where(requests.c.hotel_id == actor["hotel_id"])
        if actor["role"] in {"guest", "visitor"}:
            return query.filter_by(**identity(actor))
        if actor["role"] == "technician":
            return query.where(requests.c.assignee_id == actor["user_id"])
        return query

    def find(self, conn, actor, request_id):
        row = conn.execute(self.scope(actor).where(requests.c.id == request_id)).mappings().one_or_none()
        if row is None:
            raise Problem(404, "not_found")
        return row

    def actions(self, actor, row):
        role, state = actor["role"], row["status"]
        if role == "reception":
            actions = ["classify", "comment", "change_priority"]
            if state in ACTIVE:
                actions.append("assign")
            if state == "resolved":
                actions.append("close")
            if state in FINISHED:
                actions.append("reopen")
        elif role == "technician":
            actions = ["comment"]
        else:
            return []
        if role == "technician" or (row["type"] == "escalation" and row["assignee_id"] == actor["user_id"]):
            if state == "assigned":
                actions.append("accept")
            if state == "in_progress":
                actions.append("resolve")
        return actions

    def overdue(self, row, now):
        return overdue_milestones(row, now)

    def view(self, conn, actor, row, now=None):
        role = actor["role"]
        result = dict(fields(row, "id", "number", "type", "status", "priority", "version", "cycle",
                             "description", "category", "place_id", "public_comment"),
                      updated_at=timestamp(row["updated_at"]), url=f'/requests/{row["id"]}',
                      allowed_actions=self.actions(actor, row))
        if role in {"reception", "technician"}:
            result.update(fields(row, "assignee_id", "staff_comments", "sla_version"),
                          registered_at=timestamp(row["registered_at"]), cycle_started_at=timestamp(row["cycle_started_at"]),
                          deadlines={name: timestamp(value) for name, value in row["deadlines"].items()},
                          milestones={name: timestamp(value) for name, value in row["milestones"].items()},
                          overdue=self.overdue(row, self.now() if now is None else now))
        if role in {"guest", "reception"}:
            history = conn.execute(select(reopens).where(reopens.c.service_request_id == row["id"])
                                   .order_by(reopens.c.cycle)).mappings().all()
            result["reopen_requests"] = [self.reopen_view(item, role) for item in history]
            if role == "guest" and row["status"] in FINISHED and not any(item["cycle"] == row["cycle"] for item in history):
                result["allowed_actions"].append("request_reopen")
        if role == "reception":
            result["related_request_ids"] = []
            if row["group_id"]:
                result["related_request_ids"] = list(conn.scalars(select(requests.c.id).where(
                    requests.c.hotel_id == row["hotel_id"], requests.c.group_id == row["group_id"],
                    requests.c.id != row["id"],
                ).order_by(requests.c.registered_at, requests.c.id)))
            if row["type"] == "escalation":
                result["handoff"] = row["handoff"]
                result["conversation_id"] = row["conversation_id"]
        return result

    def get(self, actor, request_id):
        with self.engine.connect() as conn:
            return self.view(conn, actor, self.find(conn, actor, request_id))

    def get_by_number(self, actor, number):
        with self.engine.connect() as conn:
            row = conn.execute(self.scope(actor).where(requests.c.number == number)).mappings().one_or_none()
            return self.view(conn, actor, row) if row else None

    def list(self, actor, status=None, type=None, assignee_id=None, overdue=None):
        query = self.scope(actor)
        if assignee_id is not None or overdue is not None:
            require_role(actor, "reception", "technician")
        for name, value in (("status", status), ("type", type), ("assignee_id", assignee_id)):
            if value is not None:
                query = query.where(requests.c[name] == value)
        with self.engine.connect() as conn:
            now = self.now()
            rows = sorted(conn.execute(query).mappings(), key=lambda row: (
                -PRIORITY_RANK[row["priority"]], row["registered_at"], row["number"],
            ))
            items = [self.view(conn, actor, row, now) for row in rows]
            return [item for item in items if not overdue or overdue in item["overdue"]]

    def update_request(self, conn, actor, trace, row, action, now, changes, reason=None):
        changes = dict(changes, version=row["version"] + 1, updated_at=now)
        updated = dict(row, **changes)
        conn.execute(update(requests).where(requests.c.id == row["id"]).values(**changes))
        self.event(conn, actor, trace, updated, action, now,
                   previous=fields(row, *changes), current=changes, reason=reason)
        if action == "resolve" and row["owner_kind"] == "user":
            enqueue(conn, updated, "resolved", now)
        elif action == "classify" and row["group_id"] != updated["group_id"]:
            enqueue_group_threshold(conn, updated, now)
        return updated

    def reassigned(self, conn, row, assignee):
        role = conn.scalar(select(memberships.c.role).filter_by(hotel_id=row["hotel_id"], user_id=assignee))
        if role != "technician" and not (role == "reception" and row["type"] == "escalation"):
            raise Problem(422, "invalid_assignee")
        return {"status": "assigned", "assignee_id": assignee}

    def new_cycle(self, row, now):
        return {"status": "new", "cycle": row["cycle"] + 1, "assignee_id": None, "cycle_started_at": now,
                "sla_version": self.sla["version"], "deadlines": self.deadlines(row["priority"], now),
                "milestones": {}, "public_comment": None}

    def transition(self, actor, request_id, payload, trace):
        with self.write(actor) as conn:
            row = self.find(conn, actor, request_id)
            action = payload.action
            require_role(actor, "reception", "technician")
            self.require_local_workflow(conn, row)
            if row["version"] != payload.expected_version:
                raise Problem(409, "version_conflict")
            if action not in self.actions(actor, row):
                if actor["role"] == "technician" and action not in {"accept", "resolve", "comment"}:
                    raise Problem(403, "forbidden")
                if actor["role"] == "reception" and action in {"accept", "resolve"} and (
                    row["type"] != "escalation" or row["assignee_id"] != actor["user_id"]
                ):
                    raise Problem(403, "forbidden")
                raise Problem(409, "invalid_transition")
            now = self.now()
            changes = self.transition_changes(conn, actor, trace, row, payload, now)
            updated = self.update_request(conn, actor, trace, row, action, now, changes, payload.reason)
            return self.view(conn, actor, updated, now)

    def transition_changes(self, conn, actor, trace, row, payload, now):
        action = payload.action
        milestone = {"assign": "assign", "accept": "start", "resolve": "resolve"}.get(action)
        changes = {}
        if milestone and milestone not in row["milestones"]:
            changes["milestones"] = dict(row["milestones"], **{milestone: now})
        if action == "assign" and payload.assignee_id:
            changes.update(self.reassigned(conn, row, payload.assignee_id))
        elif action == "accept":
            changes["status"] = "in_progress"
        elif action == "resolve" and payload.result:
            changes.update(status="resolved", public_comment=payload.result)
        elif action == "close":
            changes["status"] = "closed"
        elif action == "reopen" and payload.reason:
            pending = self.reopen_in_cycle(conn, row["id"], row["cycle"])
            if pending and pending["status"] == "pending":
                self.save_decision(conn, actor, trace, row, pending, "accepted", now)
            changes.update(self.new_cycle(row, now))
        elif action == "comment" and (payload.public_comment or payload.staff_comment):
            if payload.public_comment:
                require_role(actor, "reception")
                changes["public_comment"] = payload.public_comment
            if payload.staff_comment:
                changes["staff_comments"] = row["staff_comments"] + [payload.staff_comment]
        elif action == "classify" and payload.model_fields_set & {"category", "place_id"}:
            changes.update(self.checked_details(row["hotel_id"], payload.model_dump(
                include={"category", "place_id"}, exclude_unset=True)))
            changes["group_id"] = self.group(conn, dict(row, **changes))
            floor = PRIORITY_FLOOR.get(changes.get("category", row["category"]), "normal")
            if PRIORITY_RANK[floor] > PRIORITY_RANK[row["priority"]]:
                changes.update(self.change_priority(row, floor))
        elif action == "change_priority" and payload.priority and payload.reason:
            floor = PRIORITY_FLOOR.get(row["category"], "normal")
            if PRIORITY_RANK[payload.priority] < PRIORITY_RANK[floor]:
                raise Problem(422, "priority_below_minimum")
            changes.update(self.change_priority(row, payload.priority))
        else:
            raise Problem(422, "invalid_transition_details")
        return changes

    def change_priority(self, row, priority):
        deadlines = self.deadlines(priority, row["cycle_started_at"])
        deadlines.update({name: row["deadlines"][name] for name in row["milestones"]})
        return {"priority": priority, "deadlines": deadlines, "sla_version": self.sla["version"]}

    def reopen_view(self, row, role):
        result = dict(fields(row, "id", "cycle", "version", "status", "comment", "public_reason"),
                      request_id=row["service_request_id"], created_at=timestamp(row["created_at"]))
        if row.get("decided_at") is not None:
            result["decided_at"] = timestamp(row["decided_at"])
            if role == "reception":
                result["decided_by"] = row["decided_by"]
        return result

    def reopen_in_cycle(self, conn, request_id, cycle):
        return conn.execute(select(reopens).filter_by(service_request_id=request_id, cycle=cycle)).mappings().one_or_none()

    def find_reopen(self, conn, row, reopen_id):
        pending = conn.execute(select(reopens).filter_by(
            id=reopen_id, service_request_id=row["id"], hotel_id=row["hotel_id"],
        )).mappings().one_or_none()
        if pending is None:
            raise Problem(404, "not_found")
        return pending

    def request_reopen(self, actor, request_id, payload, key, trace):
        require_role(actor, "guest")
        with self.write(actor) as conn:
            row = self.find(conn, actor, request_id)
            self.require_local_workflow(conn, row)
            retry, result = self.retry(conn, actor, "request_reopen", key, dict(payload.model_dump(), id=request_id))
            if result:
                return result, False
            existing = self.reopen_in_cycle(conn, request_id, payload.cycle)
            if existing:
                link = f'/api/v1/service-requests/{request_id}/reopen-requests/{existing["id"]}'
                raise Problem(409, "reopen_already_requested", headers={"Link": f'<{link}>; rel="existing"'},
                              data={"url": link})
            if row["status"] not in FINISHED or row["cycle"] != payload.cycle:
                raise Problem(409, "invalid_reopen_cycle")
            now = self.now()
            pending = dict(id=uuid4().hex, service_request_id=request_id, hotel_id=row["hotel_id"],
                           owner_id=actor["user_id"], cycle=row["cycle"], comment=payload.comment,
                           status="pending", version=1, created_at=now, public_reason=None)
            conn.execute(insert(reopens).values(**pending))
            self.event(conn, actor, trace, row, "request_reopen", now, current=pending)
            enqueue(conn, row, "reopen_requested", now)
            result = self.reopen_view(pending, actor["role"])
            self.remember(conn, retry, result)
            return result, True

    def get_reopen(self, actor, request_id, reopen_id):
        require_role(actor, "guest", "reception")
        with self.engine.connect() as conn:
            row = self.find(conn, actor, request_id)
            return self.reopen_view(self.find_reopen(conn, row, reopen_id), actor["role"])

    def save_decision(self, conn, actor, trace, row, pending, status, now, reason=None):
        changes = dict(status=status, public_reason=reason, version=pending["version"] + 1,
                       decided_at=now, decided_by=actor["user_id"])
        conn.execute(update(reopens).where(reopens.c.id == pending["id"]).values(**changes))
        self.event(conn, actor, trace, row, f"reopen_{status}", now,
                   previous=dict(pending), current=dict(changes, id=pending["id"]), reason=reason)
        return self.reopen_view(dict(pending, **changes), actor["role"])

    def decide_reopen(self, actor, request_id, reopen_id, payload, trace):
        require_role(actor, "reception")
        with self.write(actor) as conn:
            row = self.find(conn, actor, request_id)
            self.require_local_workflow(conn, row)
            pending = self.find_reopen(conn, row, reopen_id)
            if pending["version"] != payload.expected_version or pending["status"] != "pending":
                raise Problem(409, "version_conflict")
            if row["cycle"] != pending["cycle"] or row["status"] not in FINISHED:
                raise Problem(409, "invalid_reopen_cycle")
            now = self.now()
            if payload.decision == "reject":
                if not payload.public_reason:
                    raise Problem(422, "public_reason_required")
                return self.save_decision(conn, actor, trace, row, pending, "rejected", now, payload.public_reason)
            result = self.save_decision(conn, actor, trace, row, pending, "accepted", now)
            self.update_request(conn, actor, trace, row, "reopen", now, self.new_cycle(row, now))
            return result

    def capabilities(self, actor):
        self.scope(actor)
        return {"provider": "internal", "authoritative": True, "pending_reconciliation": False}

    def require_local_workflow(self, conn, row):
        pass

    def form_options(self, actor, item):
        with self.engine.connect() as conn:
            zone = conn.scalar(select(hotels.c.timezone).where(hotels.c.id == actor["hotel_id"]))
            options = {"timezone": zone}
            if actor["role"] == "reception":
                roles = ["technician", "reception"] if item["type"] == "escalation" else ["technician"]
                options.update(assignees=conn.scalars(select(memberships.c.user_id).where(
                    memberships.c.hotel_id == actor["hotel_id"], memberships.c.role.in_(roles),
                ).order_by(memberships.c.user_id)).all(), categories=sorted(self.categories),
                               places=sorted(place for hotel, place in self.places if hotel == actor["hotel_id"]))
        return options

    def get_updates(self, actor, after=0, limit=100):
        require_role(actor, "admin")
        with self.engine.connect() as conn:
            rows = conn.execute(select(events).where(
                events.c.hotel_id == actor["hotel_id"], events.c.event_id > after,
            ).order_by(events.c.event_id).limit(limit)).mappings().all()
            return {"events": [dict(row, at=timestamp(row["at"])) for row in rows],
                    "next_cursor": rows[-1]["event_id"] if rows else after}
