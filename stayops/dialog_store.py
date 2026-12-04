import json
from secrets import token_urlsafe
from time import time
from uuid import uuid4

from sqlalchemy import BigInteger, Column, ForeignKey, Integer, String, Table, Text, insert, select, update

from stayops.accounts import SESSION_SECONDS, digest
from stayops.contracts import Problem
from stayops.db import metadata
from stayops.request_tables import conversation_control

visitors = Table(
    "visitor_sessions", metadata,
    Column("token_digest", String(64), primary_key=True),
    Column("hotel_id", String(64), ForeignKey("hotels.id"), nullable=False),
    Column("csrf_token", String(64), nullable=False),
    Column("expires_at", BigInteger, nullable=False),
)
conversations = Table(
    "conversations", metadata,
    Column("id", String(64), primary_key=True),
    Column("hotel_id", String(64), ForeignKey("hotels.id"), nullable=False),
    Column("owner_kind", String(10), nullable=False),
    Column("owner_id", String(64), nullable=False),
    Column("next_turn", Integer, nullable=False),
    Column("created_at", BigInteger, nullable=False),
)
turns = Table(
    "conversation_turns", metadata,
    Column("conversation_id", String(64), ForeignKey("conversations.id"), primary_key=True),
    Column("position", Integer, primary_key=True),
    Column("question", Text, nullable=False),
    Column("result", Text, nullable=False),
    Column("trace_json", Text, nullable=False),
    Column("created_at", BigInteger, nullable=False),
)


def resolve_actor(accounts, token):
    active = accounts.find_session(token)
    if active is not None:
        return dict(active, owner_kind="user", owner_id=active["user_id"])
    if token:
        with accounts.engine.connect() as conn:
            visitor = conn.execute(select(visitors).where(
                visitors.c.token_digest == digest(token), visitors.c.expires_at > int(time())
            )).mappings().one_or_none()
        if visitor is not None:
            return dict(visitor, role="visitor", owner_kind="visitor", owner_id=visitor["token_digest"])
    return None


def create_conversation(engine, hotel_id, actor):
    minted_token = None
    with engine.begin() as conn:
        if actor is None:
            minted_token = token_urlsafe()
            fingerprint = digest(minted_token)
            actor = {"hotel_id": hotel_id, "csrf_token": token_urlsafe(), "owner_kind": "visitor",
                     "owner_id": fingerprint}
            conn.execute(insert(visitors).values(
                token_digest=fingerprint, hotel_id=hotel_id, csrf_token=actor["csrf_token"],
                expires_at=int(time()) + SESSION_SECONDS,
            ))
        conversation_id = uuid4().hex
        conn.execute(insert(conversations).values(
            id=conversation_id, hotel_id=hotel_id, owner_kind=actor["owner_kind"],
            owner_id=actor["owner_id"], next_turn=1, created_at=int(time()),
        ))
    return {"id": conversation_id, "hotel_id": hotel_id, "csrf_token": actor["csrf_token"]}, minted_token


def turn_owner(conversation_id, actor):
    return (
        conversations.c.id == conversation_id,
        conversations.c.hotel_id == actor["hotel_id"],
        conversations.c.owner_kind == actor["owner_kind"],
        conversations.c.owner_id == actor["owner_id"],
    )


def read_turns(conn, conversation_id):
    rows = conn.execute(select(turns.c.question, turns.c.result).where(
        turns.c.conversation_id == conversation_id
    ).order_by(turns.c.position.desc()).limit(50)).all()
    return [{"question": row.question, "result": json.loads(row.result)} for row in reversed(rows)]


def load_history(engine, conversation_id, actor):
    with engine.connect() as conn:
        if conn.scalar(select(conversations.c.id).where(*turn_owner(conversation_id, actor))) is None:
            raise Problem(404, "not_found")
        return read_turns(conn, conversation_id)


def reserve_turn(conn, scope):
    position = conn.scalar(update(conversations).where(*scope)
                           .values(next_turn=conversations.c.next_turn + 1).returning(conversations.c.next_turn))
    if position is None:
        raise Problem(404, "not_found")
    return position - 1


def save_turn(conn, conversation_id, position, text, result, trace):
    conn.execute(insert(turns).values(
        conversation_id=conversation_id, position=position, question=text,
        result=json.dumps(result, ensure_ascii=False), trace_json=json.dumps(trace), created_at=int(time()),
    ))


def record_turn(engine, conversation_id, actor, text, result, trace):
    with engine.begin() as conn:
        position = reserve_turn(conn, turn_owner(conversation_id, actor))
        if conn.scalar(select(conversation_control.c.conversation_id).filter_by(conversation_id=conversation_id)):
            if result["status"] != "staff_handling" and not result.get("urgent") and "service_request" not in result:
                result = waiting_reply(trace["language"], result["request_id"])
                trace = dict(trace, route="staff", outcome="staff_handling", source_ids=[])
        save_turn(conn, conversation_id, position, text, result, trace)
        return result


def waiting_reply(language, request_id):
    message = "Ресепшен отвечает в этом диалоге." if language == "ru" else "Reception is handling this conversation."
    return {"status": "staff_handling", "message": message, "sources": [],
            "request_id": request_id, "next_action": "wait_for_staff"}
