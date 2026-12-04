"""Poll the external ticket simulator and reconcile pending confirmations."""

import argparse
import logging
import os
from time import sleep

from sqlalchemy.exc import SQLAlchemyError

from stayops.db import create_database_engine
from stayops.external_requests import ExternalServiceRequestProvider, configured_client
from stayops.fixtures import load_demo


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--once", action="store_true", help="Run one synchronization pass")
    cli.add_argument("--interval", type=int, default=os.getenv("STAYOPS_EXTERNAL_POLL_SECONDS", "5"))
    args = cli.parse_args()
    if args.interval < 1:
        cli.error("--interval must be positive")
    client = configured_client()
    if client is None:
        cli.error("Set STAYOPS_EXTERNAL_URL and STAYOPS_EXTERNAL_TOKEN")
    logging.basicConfig(level=logging.INFO)
    engine = create_database_engine()
    provider = ExternalServiceRequestProvider(engine, None, load_demo(), client=client)
    try:
        while True:
            try:
                provider.tick()
            except SQLAlchemyError:
                if args.once:
                    raise
                logging.warning("External ticket projection database unavailable; retrying on the next poll")
            if args.once:
                return
            sleep(args.interval)
    finally:
        client.http.close()
        engine.dispose()


if __name__ == "__main__":
    main()
