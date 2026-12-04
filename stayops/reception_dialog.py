import re

from sqlalchemy import delete, insert, select, update

from stayops.contracts import Problem
from stayops.dialog_store import conversations, read_turns, reserve_turn, save_turn
from stayops.request_tables import conversation_control
from stayops.service_requests import require_role


class ReceptionDialogue:
    def __init__(self, provider, emergency_match, booking_id_pattern):
        self.provider = provider
        self.emergency_match = emergency_match
        self.booking_id_pattern = booking_id_pattern

    def handoff(self, actor, conversation_id, payload, key, trace, *, question=None):
        result, created = self.prepare_handoff(actor, conversation_id, payload, key, trace, question)
        return self.provider.complete_creation(actor, result), created

    def prepare_handoff(self, actor, conversation_id, payload, key, trace, question):
        require_role(actor, "visitor", "guest")
        if not payload.confirmed:
            raise Problem(422, "confirmation_required")
        provider = self.provider
        with provider.write(actor) as conn:
            provider.conversation(conn, actor, conversation_id)
            body = dict(payload.model_dump(), conversation_id=conversation_id)
            retry, result = provider.retry(conn, actor, "handoff", key, body)
            if result:
                return result, False
            history = read_turns(conn, conversation_id)
            last_guest_turn = next((turn for turn in reversed(history) if turn["question"]), None)
            original = question or (last_guest_turn["question"] if last_guest_turn else payload.reason)
            context = {"reason": payload.reason, "original_question": original, "facts": {}}
            if actor["role"] == "guest":
                context["facts"] = self.facts(conn, actor, original, history)
            emergency = self.emergency_match(original) or self.emergency_match(payload.reason)
            result = provider.create(conn, actor, trace, provider.now(), "escalation", {
                "description": original, "category": "emergency" if emergency else None, "place_id": None,
            }, confirmation_key=key, conversation_id=conversation_id, handoff=context,
                reservation_id=context["facts"].get("reservation_id"))
            if question is None:
                provider.receipt(conn, actor, conversation_id, result, trace, "handoff_confirmed")
            provider.remember(conn, retry, result)
            return result, True

    def facts(self, conn, actor, original, history):
        match = self.booking_id_pattern.search(original)
        reservation_id = match[0].lower() if match else None
        if reservation_id is None and re.search(r"cancel|move|refund|compensat|отмен|пересел|компенсац", original, re.I):
            reservation_id = next((turn["result"]["data"]["id"] for turn in reversed(history)
                                   if "check_in" in turn["result"].get("data", {})), None)
        if reservation_id:
            try:
                stay = self.provider.owned_stay(conn, actor, reservation_id)
            except Problem as error:
                if error.status_code not in {404, 503}:
                    raise
            else:
                return {"reservation_id": stay.id, "place_id": stay.place_id, "status": stay.status}
        return {}

    def handler(self, conversation_id, conn):
        return conn.scalar(select(conversation_control.c.reception_id).filter_by(conversation_id=conversation_id))

    def access(self, conn, actor, request_id):
        require_role(actor, "reception")
        row = self.provider.find(conn, actor, request_id)
        if row["type"] != "escalation" or not row["conversation_id"]:
            raise Problem(404, "not_found")
        return row

    def read(self, actor, request_id):
        with self.provider.engine.connect() as conn:
            row = self.access(conn, actor, request_id)
            conversation_id = row["conversation_id"]
            return {"handler": self.handler(conversation_id, conn), "history": read_turns(conn, conversation_id)}

    def operate(self, actor, request_id, action, trace, message=None):
        with self.provider.write(actor) as conn:
            row = self.access(conn, actor, request_id)
            conversation_id = row["conversation_id"]
            scope = (conversations.c.id == conversation_id, conversations.c.hotel_id == actor["hotel_id"])
            conn.execute(update(conversations).where(*scope).values(next_turn=conversations.c.next_turn))
            handler = self.handler(conversation_id, conn)
            if handler and handler != actor["user_id"]:
                raise Problem(409, "conversation_owned_by_reception")
            if action == "takeover":
                if handler is None:
                    conn.execute(insert(conversation_control).values(
                        conversation_id=conversation_id, reception_id=actor["user_id"],
                    ))
            elif handler is None:
                raise Problem(409, "takeover_required")
            elif action == "resume":
                conn.execute(delete(conversation_control).where(conversation_control.c.conversation_id == conversation_id))
            else:
                reply = {"status": "answered", "message": message, "sources": [], "request_id": trace,
                         "author": "reception"}
                save_turn(conn, conversation_id, reserve_turn(conn, scope), "", reply, {
                    "request_id": trace, "route": "staff", "outcome": "answered", "models": [], "source_ids": [],
                })
            self.provider.event(conn, actor, trace, row, f"conversation_{action}", self.provider.now())
            return {"handler": None if action == "resume" else actor["user_id"]}
