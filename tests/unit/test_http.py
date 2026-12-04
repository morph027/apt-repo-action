"""HTTP edge cases the integration tests do not reach: redirect policy, retries."""

from __future__ import annotations

import http.server
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

import pytest

from apt_repo_action import http as fetching


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: ClassVar[dict[str, tuple[int, dict[str, str], bytes]]] = {}
    hits: ClassVar[dict[str, int]] = {}
    sequence: ClassVar[dict[str, list[tuple[int, dict[str, str]]]]] = {}

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        self.hits[path] = self.hits.get(path, 0) + 1
        if self.sequence.get(path):
            code, headers = self.sequence[path].pop(0)
            body = b""
        else:
            code, headers, body = self.routes.get(path, (404, {}, b"not found"))
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v.replace("{port}", str(self.server.server_address[1])))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server(serve: Callable[..., http.server.ThreadingHTTPServer]) -> str:
    _Handler.routes = {}
    _Handler.hits = {}
    _Handler.sequence = {}
    return f"http://127.0.0.1:{serve(_Handler).server_address[1]}/"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(fetching, "_sleep", slept.append)
    return slept


def test_redirect_policy() -> None:
    assert fetching.redirect_protocols("HTTPS://a.invalid/") == ("https",)
    assert fetching.redirect_protocols("http://a.invalid/") == ("http", "https")
    handler = fetching._RedirectHandler(("https",))
    req = urllib.request.Request("https://a.invalid/x")
    for target in ("http://a.invalid/y", "HTTP://a.invalid/y"):
        with pytest.raises(fetching.RedirectRefused):
            handler.redirect_request(req, None, 302, "Found", {}, target)
    new = handler.redirect_request(req, None, 302, "Found", {}, "HTTPS://b.invalid/y")
    assert new is not None
    plain = fetching._RedirectHandler(("http", "https"))
    with pytest.raises(fetching.RedirectRefused):
        plain.redirect_request(urllib.request.Request("http://a.invalid/x"), None, 302, "Found", {}, "ftp://a/y")


def test_refused_redirect_is_not_followed(server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # an https base URL only allows https redirects, simulated with a plain http server
    monkeypatch.setattr(fetching, "redirect_protocols", lambda _url: ("https",))
    _Handler.routes["/old"] = (302, {"Location": "http://127.0.0.1:{port}/new"}, b"")
    response = fetching.fetch(f"{server}old", tmp_path / "x")
    assert response.status == 0 and "refused" in response.error and "\n" not in response.error
    assert "/new" not in _Handler.hits
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize(
    ("sequence", "status", "hits", "sleeps"),
    [
        # transient errors are retried
        ([(503, {}), (429, {})], 200, 3, [1.0, 2.0]),
        # at most two retries, Retry-After honoured up to 30 s
        ([(500, {"Retry-After": "3"}), (599, {"Retry-After": "86400"}), (504, {})], 504, 3, [3.0, 30.0]),
        # no retry for a 404
        ([(404, {})], 404, 1, []),
    ],
)
def test_fetch_retries(
    server: str,
    tmp_path: Path,
    no_sleep: list[float],
    sequence: list[tuple[int, dict[str, str]]],
    status: int,
    hits: int,
    sleeps: list[float],
) -> None:
    _Handler.routes["/p"] = (200, {}, b"ok")
    _Handler.sequence["/p"] = list(sequence)
    response = fetching.fetch(f"{server}p", tmp_path / "p")
    assert response == fetching.Response(status)
    assert (tmp_path / "p").exists() is response.ok
    assert _Handler.hits["/p"] == hits
    assert no_sleep == sleeps


def test_network_errors_are_retried(tmp_path: Path, no_sleep: list[float]) -> None:
    # nothing listens on port 9 (discard) of localhost
    response = fetching.fetch("http://127.0.0.1:9/x", tmp_path / "x")
    assert response.status == 0 and response.error
    assert no_sleep == [1.0, 2.0]
