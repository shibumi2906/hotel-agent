from hashlib import sha256
from secrets import compare_digest, token_urlsafe
from threading import Lock
from time import monotonic, time

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import insert, select, update

from stayops.contracts import Problem
from stayops.db import memberships, reservation_links, sessions, users

COOKIE_NAME = "stayops_session"
SESSION_SECONDS = 8 * 60 * 60


def digest(token):
    return sha256(token.encode()).hexdigest()


class Accounts:
    def __init__(self, engine):
        self.engine = engine
        self.hasher = PasswordHasher()
        self.dummy_hash = self.hasher.hash(token_urlsafe())
        self.login_counts = {}
        self.login_window = int(monotonic() // 60)
        self.lock = Lock()

    def limit_login(self, address):
        with self.lock:
            window = int(monotonic() // 60)
            if window != self.login_window:
                self.login_window = window
                self.login_counts.clear()
            count = self.login_counts.get(address, 0)
            if count >= 20:
                remaining = max(1, 60 - int(monotonic() % 60))
                raise Problem(429, "rate_limited", headers={"Retry-After": str(remaining)})
            self.login_counts[address] = count + 1

    def login(self, payload, previous_token, address):
        self.limit_login(address)
        with self.engine.connect() as connection:
            user = connection.execute(
                select(users.c.password_hash, memberships.c.role)
                .join(memberships, memberships.c.user_id == users.c.id)
                .where(users.c.id == payload.username, memberships.c.hotel_id == payload.hotel_id)
            ).mappings().one_or_none()
        try:
            self.hasher.verify(user["password_hash"] if user else self.dummy_hash, payload.password)
        except VerifyMismatchError:
            raise Problem(401, "unauthorized") from None
        if user is None:
            raise Problem(401, "unauthorized")

        token, csrf_token = token_urlsafe(), token_urlsafe()
        now = int(time())
        with self.engine.begin() as connection:
            if previous_token:
                connection.execute(
                    update(sessions).where(
                        sessions.c.token_digest == digest(previous_token),
                        sessions.c.revoked_at.is_(None),
                    ).values(revoked_at=now)
                )
            connection.execute(insert(sessions).values(
                token_digest=digest(token), hotel_id=payload.hotel_id, user_id=payload.username,
                csrf_token=csrf_token, expires_at=now + SESSION_SECONDS,
            ))
        return token, {"hotel_id": payload.hotel_id, "role": user["role"], "csrf_token": csrf_token}

    def find_session(self, token):
        if not token:
            return None
        with self.engine.connect() as connection:
            return connection.execute(
                select(sessions, memberships.c.role)
                .join(memberships, (memberships.c.hotel_id == sessions.c.hotel_id)
                      & (memberships.c.user_id == sessions.c.user_id))
                .where(
                    sessions.c.token_digest == digest(token), sessions.c.revoked_at.is_(None),
                    sessions.c.expires_at > int(time()),
                )
            ).mappings().one_or_none()

    def revoke(self, session):
        with self.engine.begin() as connection:
            connection.execute(
                update(sessions).where(
                    sessions.c.token_digest == session["token_digest"],
                    sessions.c.revoked_at.is_(None),
                ).values(revoked_at=int(time()))
            )

    def owned_reservations(self, session, reservation_id=None):
        if session["role"] != "guest":
            raise Problem(403, "forbidden")
        query = select(reservation_links.c.reservation_id).where(
            reservation_links.c.hotel_id == session["hotel_id"],
            reservation_links.c.user_id == session["user_id"],
        )
        if reservation_id is not None:
            query = query.where(reservation_links.c.reservation_id == reservation_id)
        with self.engine.connect() as connection:
            reservation_ids = connection.execute(query.order_by(
                reservation_links.c.reservation_id
            )).scalars().all()
        if reservation_id is not None and not reservation_ids:
            raise Problem(404, "not_found")
        return reservation_ids


def check_csrf(session, submitted):
    if not submitted or not compare_digest(session["csrf_token"].encode(), submitted.encode()):
        raise Problem(403, "invalid_csrf")

