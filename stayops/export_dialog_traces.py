"""Export technical dialog traces without question text or reservation details."""

import argparse
import json

from sqlalchemy import select

from stayops.db import create_database_engine
from stayops.dialog_store import turns


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=25, choices=range(1, 1001), metavar="[1-1000]")
    parser.add_argument("--conversation-id", help="Export traces for one evaluation conversation")
    options = parser.parse_args()
    engine = create_database_engine()
    try:
        with engine.connect() as connection:
            query = select(turns.c.trace_json)
            if options.conversation_id:
                query = query.where(turns.c.conversation_id == options.conversation_id)
            rows = connection.scalars(query.order_by(
                turns.c.created_at.desc(), turns.c.conversation_id, turns.c.position.desc(),
            ).limit(options.limit))
            for row in rows:
                print(json.dumps(json.loads(row), ensure_ascii=False))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
