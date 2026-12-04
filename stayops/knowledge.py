"""Versioned knowledge, scoped retrieval, and stable source references."""

import csv
import io
import re
import unicodedata
from collections import Counter
from datetime import UTC, date, datetime
from hashlib import blake2b
from math import sqrt
from uuid import uuid4

from sqlalchemy import (
    CheckConstraint, Column, Date, ForeignKey, Integer, String, Table, Text, UniqueConstraint,
    func, insert, literal_column, or_, select, update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from stayops.contracts import Problem
from stayops.db import metadata

documents = Table(
    "knowledge_documents", metadata,
    Column("id", String(64), primary_key=True),
    Column("hotel_id", String(64), ForeignKey("hotels.id"), nullable=False),
    Column("source_key", String(96), nullable=False),
    Column("language", String(2), nullable=False),
    Column("next_version", Integer, nullable=False),
    UniqueConstraint("hotel_id", "source_key", "language", name="knowledge_document_identity"),
)
versions = Table(
    "knowledge_versions", metadata,
    Column("id", String(64), primary_key=True),
    Column("document_id", String(64), ForeignKey("knowledge_documents.id"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("kind", String(20), nullable=False),
    Column("visibility", String(10), nullable=False),
    Column("owner_id", String(64), ForeignKey("users.id"), nullable=False),
    Column("valid_from", Date, nullable=False),
    Column("valid_until", Date),
    Column("status", String(10), nullable=False),
    CheckConstraint("status IN ('preview','published','withdrawn')", name="knowledge_version_status"),
    UniqueConstraint("document_id", "version", name="knowledge_version_number"),
)
chunks = Table(
    "knowledge_chunks", metadata,
    Column("id", String(64), primary_key=True),
    Column("version_id", String(64), ForeignKey("knowledge_versions.id"), nullable=False, index=True),
    Column("position", Integer, nullable=False),
    Column("heading", Text, nullable=False),
    Column("question_key", Text),
    Column("body", Text, nullable=False),
)

MAX_FILE = 96 * 1024
MAX_CHUNKS = 80
SOURCE_KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,95}")
WORD = re.compile(r"[^\W_]+", re.UNICODE)
STOP = set("a an are at can do for have how i is it me of on the there to we what when where you"
           " в во где для до есть и из как когда ли мне мы на о по с сколько у что я".split())
CONCEPTS = {
    "parking": ("park", "carpark", "garage", "vehicle", "парков", "стоян", "машин", "автомобил"),
    "breakfast": ("breakfast", "завтрак"),
    "checkin": ("checkin", "arrival", "заселен", "заезд"),
    "checkout": ("checkout", "departure", "выезд"),
    "wifi": ("wifi", "internet", "интернет", "вайфай"),
    "luggage": ("luggage", "baggage", "багаж"),
    "shuttle": ("shuttle", "трансфер"),
}


def words(text):
    return WORD.findall(unicodedata.normalize("NFKC", text).casefold().replace("ё", "е"))


def question_key(text):
    return " ".join(words(text))


def concept_for(word):
    return next((key for key, aliases in CONCEPTS.items()
                 if any(word.startswith(alias) for alias in aliases)), None)


def parse_source(data, kind, language):
    if not data or len(data) > MAX_FILE or language not in ("en", "ru"):
        raise Problem(422, "invalid_knowledge_file")
    try:
        text = data.decode("utf-8-sig")
        if "\x00" in text:
            raise ValueError
        if kind == "faq_csv":
            rows = csv.DictReader(io.StringIO(text), strict=True)
            fields = rows.fieldnames
            if fields not in (["question", "answer"], ["question", "answer", "language"]):
                raise ValueError
            items = []
            seen = set()
            for row in rows:
                heading = (row["question"] or "").strip()
                body = (row["answer"] or "").strip()
                key = question_key(heading)
                if (None in row or not key or not body or key in seen or len(heading) > 400
                        or len(body) > 1800 or row.get("language", language) != language):
                    raise ValueError
                items.append({"heading": heading, "body": body, "question_key": key})
                seen.add(key)
        elif kind == "document_markdown":
            items, heading, pending = [], "", []
            for line in text.splitlines() + [""]:
                title = re.fullmatch(r"#{1,6}\s+(.{1,400})", line)
                if (title or not line.strip()) and pending:
                    body = "\n".join(pending)
                    items.extend(
                        {"heading": heading, "body": body[offset:offset + 1800], "question_key": None}
                        for offset in range(0, len(body), 1800)
                    )
                    pending.clear()
                if title:
                    heading = title[1].strip()
                elif line.strip():
                    pending.append(line.strip())
        else:
            raise ValueError
    except (UnicodeError, csv.Error, ValueError):
        raise Problem(422, "invalid_knowledge_file") from None
    if not items or len(items) > MAX_CHUNKS:
        raise Problem(422, "invalid_knowledge_file")
    return items


def visible_to(role):
    if role == "visitor":
        return ("public",)
    if role == "guest":
        return ("public", "guest")
    return ("public", "guest", "staff")


def scoped_chunks(hotel_id, role, on_date):
    return (
        select(chunks, versions.c.version, versions.c.valid_from, documents.c.language, documents.c.source_key)
        .join(versions, versions.c.id == chunks.c.version_id)
        .join(documents, documents.c.id == versions.c.document_id)
        .where(
            documents.c.hotel_id == hotel_id,
            versions.c.visibility.in_(visible_to(role)),
            versions.c.status == "published",
            versions.c.valid_from <= on_date,
            or_(versions.c.valid_until.is_(None), versions.c.valid_until > on_date),
        )
    )


def source_ref(row):
    return {"id": row["id"], "version": row["version"], "url": "/knowledge/" + row["id"]}


def seed_knowledge(conn, data):
    dialect_insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    owners = {item["hotel_id"]: item["id"] for item in data["actors"] if item["role"] == "admin"}
    for item in data["knowledge"]:
        doc_id = "demo-" + item["id"]
        language = item["lang"]
        is_faq = "question" in item
        kind = "faq_csv" if is_faq else "document_markdown"
        inserted = conn.execute(dialect_insert(documents).values(
            id=doc_id, hotel_id=item["hotel_id"],
            source_key=item["id"].split("-v1-")[0], language=language, next_version=2,
        ).on_conflict_do_nothing().returning(documents.c.id)).scalar()
        if inserted is None:
            continue
        conn.execute(insert(versions).values(
            id=item["id"], document_id=doc_id, version=item["version"], kind=kind,
            visibility=item["visibility"], owner_id=owners[item["hotel_id"]],
            valid_from=date(1970, 1, 1), status=item["status"],
        ))
        if is_faq:
            parsed = [{"heading": item["question"], "body": item["answer"],
                       "question_key": question_key(item["question"])}]
        else:
            parsed = parse_source(item["markdown"].encode(), kind, language)
        base = item.get("fragment_id", item["id"])
        conn.execute(insert(chunks), [
            dict(row, id=base if position == 1 else f"{base}-{position}",
                 position=position, version_id=item["id"])
            for position, row in enumerate(parsed, start=1)
        ])


def make_vector(text):
    vector = Counter()
    for word in words(text):
        if word in STOP:
            continue
        concept = concept_for(word)
        key = concept or word
        component = int.from_bytes(blake2b(key.encode(), digest_size=2).digest())
        vector[component] += 3 if concept else 1
    return vector


def cosine(left, right):
    norm = sqrt(sum(value ** 2 for value in left.values()) * sum(value ** 2 for value in right.values()))
    return sum(value * right[key] for key, value in left.items()) / norm if norm else 0


class Knowledge:
    def __init__(self, engine):
        self.engine = engine

    def create_preview(self, hotel_id, owner_id, source_key, kind, language, visibility, data,
                       valid_from=None, valid_until=None):
        if not SOURCE_KEY.fullmatch(source_key) or visibility not in ("public", "guest", "staff"):
            raise Problem(422, "invalid_source_metadata")
        items = parse_source(data, kind, language)
        start = valid_from or datetime.now(UTC).date()
        if valid_until is not None and valid_until <= start:
            raise Problem(422, "invalid_source_dates")
        dialect_insert = pg_insert if self.engine.dialect.name == "postgresql" else sqlite_insert
        version_id = uuid4().hex
        with self.engine.begin() as conn:
            conn.execute(dialect_insert(documents).values(
                id=uuid4().hex, hotel_id=hotel_id, source_key=source_key, language=language, next_version=1,
            ).on_conflict_do_nothing(index_elements=["hotel_id", "source_key", "language"]))
            doc = conn.execute(update(documents).where(
                documents.c.hotel_id == hotel_id, documents.c.source_key == source_key,
                documents.c.language == language,
            ).values(next_version=documents.c.next_version + 1).returning(
                documents.c.id, documents.c.next_version,
            )).one()
            number = doc.next_version - 1
            conn.execute(insert(versions).values(
                id=version_id, document_id=doc.id, version=number, kind=kind,
                visibility=visibility, owner_id=owner_id, valid_from=start,
                valid_until=valid_until, status="preview",
            ))
            conn.execute(insert(chunks), [
                dict(item, id=f"{version_id}-{position}", version_id=version_id, position=position)
                for position, item in enumerate(items, start=1)
            ])
        return {"id": version_id, "version": number, "status": "preview",
                "preview": items[0]["body"][:500]}

    def change_status(self, hotel_id, version_id, status):
        with self.engine.begin() as conn:
            document_id = conn.scalar(select(versions.c.document_id).join(documents).where(
                versions.c.id == version_id, documents.c.hotel_id == hotel_id,
            ))
            if document_id is None:
                raise Problem(404, "not_found")
            # Serialize changes even when no version of the document is currently published.
            conn.execute(update(documents).where(documents.c.id == document_id).values(
                next_version=documents.c.next_version
            ))
            row = conn.execute(select(versions).where(versions.c.id == version_id)).mappings().one()
            if row["status"] == status:
                return {"id": version_id, "version": row["version"], "status": status}
            if status == "published":
                if row["status"] != "preview":
                    raise Problem(409, "knowledge_version_conflict")
                today = datetime.now(UTC).date()
                if row["valid_from"] > today or (row["valid_until"] and row["valid_until"] <= today):
                    raise Problem(409, "knowledge_version_not_effective")
                active = conn.scalar(select(versions.c.version).where(
                    versions.c.document_id == document_id, versions.c.status == "published",
                ))
                if active is not None and active > row["version"]:
                    raise Problem(409, "knowledge_version_conflict")
                conn.execute(update(versions).where(
                    versions.c.document_id == document_id, versions.c.status == "published",
                ).values(status="withdrawn"))
            elif row["status"] != "published":
                raise Problem(409, "knowledge_version_conflict")
            conn.execute(update(versions).where(versions.c.id == version_id).values(status=status))
        return {"id": version_id, "version": row["version"], "status": status}

    def cite(self, hotel_id, role, chunk_id, today):
        with self.engine.connect() as conn:
            row = conn.execute(scoped_chunks(hotel_id, role, today).where(
                chunks.c.id == chunk_id
            )).mappings().one_or_none()
        if row is None:
            raise Problem(404, "not_found")
        return row

    def exact(self, hotel_id, role, text, language, today):
        with self.engine.connect() as conn:
            rows = conn.execute(scoped_chunks(hotel_id, role, today).where(
                chunks.c.question_key == question_key(text), documents.c.language == language,
            ).order_by(versions.c.valid_from.desc(), chunks.c.id)).mappings().all()
        if not rows:
            return None, False
        latest = [row for row in rows if row["valid_from"] == rows[0]["valid_from"]]
        if len({row["body"] for row in latest}) > 1:
            return None, True
        return latest[0], False

    def faq_options(self, hotel_id, role, text, language, today):
        key = question_key(text)
        if not key:
            return []
        with self.engine.connect() as conn:
            rows = conn.execute(scoped_chunks(hotel_id, role, today).where(
                chunks.c.question_key.startswith(key + " ", autoescape=True), documents.c.language == language,
            ).order_by(chunks.c.question_key, chunks.c.id).limit(15)).mappings().all()
        headings = {}
        for row in rows:
            headings.setdefault(row["question_key"], row["heading"])
        return list(headings.values())

    def search(self, hotel_id, role, text, language, today, mode="hybrid"):
        query_words = set(words(text)) - STOP
        if not query_words:
            return []
        query_concepts = {concept_for(word) for word in query_words} - {None}

        def topical(row):
            return not query_concepts or any(concept_for(word) in query_concepts
                                             for word in words(row["heading"] + " " + row["body"]))

        scoped = scoped_chunks(hotel_id, role, today)
        with self.engine.connect() as conn:
            if self.engine.dialect.name == "postgresql":
                config = literal_column("'simple'")
                index = func.to_tsvector(config, chunks.c.heading + literal_column("' '") + chunks.c.body)
                match = func.to_tsquery(config, " | ".join(sorted(query_words)))
                lexical = conn.execute(scoped.where(index.op("@@")(match)).order_by(
                    func.ts_rank_cd(index, match).desc(), chunks.c.id
                ).limit(40)).mappings().all()
            else:
                candidates = conn.execute(scoped.limit(700)).mappings().all()
                scores = [(len(query_words & set(words(row["heading"] + " " + row["body"]))), row)
                          for row in candidates]
                lexical = [row for score, row in sorted(scores, key=lambda item: -item[0]) if score][:40]
            lexical = [row for row in lexical if topical(row)]
            if mode == "lexical":
                return lexical[:5]
            candidates = conn.execute(scoped.order_by(chunks.c.id).limit(700)).mappings().all()
        query_vector = make_vector(text)
        semantic = [(cosine(query_vector, make_vector(row["heading"] + " " + row["body"])), row)
                    for row in candidates if topical(row)]
        semantic = [row for score, row in sorted(semantic, key=lambda item: -item[0]) if score >= 0.19]
        scores, indexed = Counter(), {}
        for ranking in (lexical, semantic):
            for rank, row in enumerate(ranking[:40], start=1):
                scores[row["id"]] += 1 / (12 + rank)
                indexed[row["id"]] = row
        ids = sorted(scores, key=lambda key: (-scores[key], indexed[key]["language"] != language, key))
        return [indexed[key] for key in ids[:5]]
