"""Shared fixtures."""

from __future__ import annotations

import http.server
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest


@pytest.fixture
def serve() -> Iterator[Callable[[Callable[..., Any]], http.server.ThreadingHTTPServer]]:
    """Start a local HTTP server (127.0.0.1, free port) for a handler, stopped after the test. A short poll interval
    keeps the shutdown fast."""
    servers: list[http.server.ThreadingHTTPServer] = []

    def start(handler: Callable[..., Any]) -> http.server.ThreadingHTTPServer:
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        servers.append(httpd)
        return httpd

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()
