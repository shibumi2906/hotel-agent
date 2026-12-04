"""Atomic simulator ledger for booking writes and definitive rejections."""

import sqlite3
from contextlib import contextmanager
from threading import Lock

from stayops.contracts import ExtensionOutcome


class ExtensionLedger:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.lock = Lock()
        with self.conn:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS extensions (
                    hotel_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    reservation_id TEXT NOT NULL,
                    room_type_id TEXT NOT NULL,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    result TEXT NOT NULL,
                    PRIMARY KEY (hotel_id, operation_id)
                );
                CREATE INDEX IF NOT EXISTS extensions_booking ON extensions (hotel_id, reservation_id, outcome);
                CREATE INDEX IF NOT EXISTS extensions_inventory ON extensions (hotel_id, room_type_id, outcome);
            """)

    @contextmanager
    def transaction(self, *, write=False):
        with self.lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield

    def checkout(self, hotel_id, reservation_id):
        return self.conn.execute("""
            SELECT MAX(end_date) FROM extensions
            WHERE hotel_id = ? AND reservation_id = ? AND outcome = 'applied'
        """, (hotel_id, reservation_id)).fetchone()[0]

    def consumption(self, hotel_id, room_type_id, night):
        return self.conn.execute("""
            SELECT COUNT(*) FROM extensions
            WHERE hotel_id = ? AND room_type_id = ? AND outcome = 'applied'
              AND start_date <= ? AND end_date > ?
        """, (hotel_id, room_type_id, night.isoformat(), night.isoformat())).fetchone()[0]

    def get(self, hotel_id, operation_id):
        stored = self.conn.execute("SELECT result FROM extensions WHERE hotel_id = ? AND operation_id = ?",
                                   (hotel_id, operation_id)).fetchone()
        return ExtensionOutcome.model_validate_json(stored[0]) if stored else None

    def save(self, result, room_type_id):
        quote = result.quote
        self.conn.execute("""
            INSERT INTO extensions
                (hotel_id, operation_id, reservation_id, room_type_id, start_date, end_date, outcome, result)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (result.hotel_id, result.operation_id, quote.reservation_id, room_type_id,
              quote.start_date.isoformat(), quote.end_date.isoformat(), result.outcome, result.model_dump_json()))
