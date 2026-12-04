from alembic import context

from stayops.db import create_database_engine, metadata
from stayops import dialog_store, extension_tables, knowledge, notification_store, request_tables, token_budget  # Register application tables.


def run_migrations():
    with create_database_engine().connect() as connection:
        context.configure(connection=connection, target_metadata=metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations()

