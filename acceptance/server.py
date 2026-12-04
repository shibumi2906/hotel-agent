"""Run a short-lived ASGI service on a private loopback port."""

from contextlib import contextmanager
from threading import Thread
from time import monotonic, sleep

import uvicorn


@contextmanager
def serve(app):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, access_log=False, log_level="error")
    listener = config.bind_socket()
    server = uvicorn.Server(config)
    process = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    process.start()
    try:
        deadline = monotonic() + 8
        while not server.started and process.is_alive() and monotonic() < deadline:
            sleep(.02)
        if not server.started:
            raise RuntimeError("Local ASGI service failed to start")
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        process.join(8)
        listener.close()
