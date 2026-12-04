import os

from argon2 import PasswordHasher
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from stayops.db import create_database_engine, hotels, memberships, reservation_links, users
from stayops.fixtures import load_demo
from stayops.knowledge import seed_knowledge


def seed(engine, data, password):
    insert = postgres_insert if engine.dialect.name == "postgresql" else sqlite_insert
    actors = [actor for actor in data["actors"] if actor["role"] != "visitor"]
    hasher = PasswordHasher()
    accounts = [
        {"id": actor_id, "password_hash": hasher.hash(password)}
        for actor_id in dict.fromkeys(actor["id"] for actor in actors)
    ]
    rows_by_table = {
        hotels: [{key: hotel[key] for key in ("id", "name", "timezone", "currency")}
                 for hotel in data["hotels"]],
        users: accounts,
        memberships: [{"hotel_id": actor["hotel_id"], "user_id": actor["id"], "role": actor["role"]}
                      for actor in actors],
        reservation_links: [
            {"hotel_id": link["hotel_id"], "user_id": link["guest_id"],
             "reservation_id": link["reservation_id"]}
            for link in data["guest_reservation_links"]
        ],
    }
    with engine.begin() as connection:
        for table, rows in rows_by_table.items():
            connection.execute(
                insert(table).on_conflict_do_nothing(index_elements=list(table.primary_key.columns)),
                rows,
            )
        seed_knowledge(connection, data)


if __name__ == "__main__":
    database = create_database_engine()
    try:
        seed(database, load_demo(), os.getenv("STAYOPS_DEMO_PASSWORD", "synthetic-example-only"))
    finally:
        database.dispose()
