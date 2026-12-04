"""HTTP GET into a file, used for the published index and the import.

API:

- ``fetch(url, dest, max_bytes=None) -> Response``: GET with retries (network errors and HTTP 408/429/5xx, after
  1 s and 2 s, Retry-After honoured up to 30 s), the body is aborted beyond ``max_bytes``. Redirects to http are
  refused for an https URL. User info in the URL (``user:pw@``) is sent as HTTP Basic auth to its origin only.
  ``dest`` holds the body only if ``Response.ok``, it is removed otherwise.
- ``Response.ok`` / ``Response.error``: success, or why not ("HTTP 404", the network error, ...; never a password).
- ``redact(text)``: the passwords of all URLs in a text replaced, for messages.
- ``cache_busting(url)``: url with a random query, bypassing CDN caches.
"""

from __future__ import annotations

import base64
import http.client
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

RETRIES = 2
# urllib has no default timeout (it would block forever)
TIMEOUT = 300
MAX_RETRY_AFTER = 30.0

_sleep = time.sleep
# characters urllib/http.client refuse in a URL
_URL_UNSAFE_RE = re.compile(r"[\x00-\x20\x7f]")
# the user info of a URL (everything up to the last "@" of the authority)
_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/?#\s]*)@")


def redact(text: str) -> str:
    """text with the passwords of all URLs in it replaced (``user:***@``, ``***@`` without a password: a token)."""

    def hide(m: re.Match[str]) -> str:
        user, sep, _ = m.group(2).partition(":")
        return f"{m.group(1)}{user}:***@" if sep else f"{m.group(1)}***@"

    return _USERINFO_RE.sub(hide, text)


def cache_busting(url: str) -> str:
    """url with a random query, bypassing CDN caches (e.g. GitHub Pages caches for up to 10 minutes)."""
    return f"{url}?apt-repo-action={secrets.randbelow(1 << 30)}"


def _scheme(url: str) -> str:
    return urllib.parse.urlsplit(url).scheme.lower()


def redirect_protocols(base_url: str) -> tuple[str, ...]:
    """Protocols a redirect may go to: an https URL must not be downgraded."""
    return ("https",) if _scheme(base_url) == "https" else ("http", "https")


def _origin(url: str) -> tuple[str, str, int | None]:
    """(scheme, host, port) of a URL, the port defaulted by scheme."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = -1
    return (scheme, (parts.hostname or "").lower(), port or {"http": 80, "https": 443}.get(scheme))


def split_userinfo(url: str) -> tuple[str, str | None]:
    """(url without user info, the HTTP Basic Authorization header value or None)."""
    parts = urllib.parse.urlsplit(url)
    if "@" not in parts.netloc:
        return url, None
    userinfo, _, hostport = parts.netloc.rpartition("@")
    user, _, password = userinfo.partition(":")
    credentials = f"{urllib.parse.unquote(user)}:{urllib.parse.unquote(password)}".encode()
    return urllib.parse.urlunsplit(parts._replace(netloc=hostport)), f"Basic {base64.b64encode(credentials).decode()}"


class _BasicAuth(urllib.request.BaseHandler):
    """Send the Authorization header only to the origin (scheme, host, port) of the URL that had the user info.

    It is added to every request of that origin (also after a redirect back to it) as an unredirected header:
    urllib's redirect copies only the normal headers, so it never reaches another origin.
    """

    def __init__(self, origin: tuple[str, str, int | None], authorization: str) -> None:
        self.origin = origin
        self.authorization = authorization

    def http_request(self, req: urllib.request.Request) -> urllib.request.Request:
        if _origin(req.full_url) == self.origin:
            req.add_unredirected_header("Authorization", self.authorization)
        else:
            req.remove_header("Authorization")
        return req

    https_request = http_request


class RedirectRefused(urllib.error.URLError):
    """A redirect to a protocol that is not allowed."""


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed: tuple[str, ...]) -> None:
        super().__init__()
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if _scheme(urllib.parse.urljoin(req.full_url, newurl)) not in self.allowed:
            raise RedirectRefused(f"Redirect to {newurl} refused, only {'/'.join(self.allowed)} allowed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# start of the reason of a response larger than max_bytes
TOO_LARGE = "Response larger than the expected"


class TooLarge(OSError):
    """More data than allowed (a response body, a decompressed index), the message is in ``strerror``."""

    def __init__(self, message: str) -> None:
        super().__init__(0, message)


@dataclass(frozen=True)
class Response:
    # HTTP status of the last response, 0 if none was received
    status: int
    # why there is no (complete) response, empty otherwise
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200 and not self.reason

    @property
    def error(self) -> str:
        """Empty if ok, else the reason or "HTTP <status>"."""
        if self.ok:
            return ""
        return self.reason or f"HTTP {self.status}"


def _reason(exc: BaseException) -> str:
    """A one-line reason of a failed request, without passwords."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    text = getattr(reason, "strerror", None) or str(reason) or type(reason).__name__
    return redact(" ".join(str(text).split()))


def _transient(status: int) -> bool:
    return status in (408, 429) or 500 <= status <= 599


def _retry_after(headers) -> float | None:
    value = (headers.get("Retry-After") or "").strip() if headers is not None else ""
    return min(float(value), MAX_RETRY_AFTER) if value.isdigit() else None


def _copy(src, dest: Path, max_bytes: int | None) -> None:
    total = 0
    with open(dest, "wb") as out:
        while chunk := src.read(1 << 20):
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise TooLarge(f"{TOO_LARGE} {max_bytes} bytes")
            out.write(chunk)


def _get(
    opener: urllib.request.OpenerDirector, url: str, dest: Path, max_bytes: int | None
) -> tuple[Response, bool, float | None]:
    """One attempt: (response, retry?, Retry-After)."""
    try:
        with opener.open(url, timeout=TIMEOUT) as response:
            _copy(response, dest, max_bytes)
            return Response(response.status), False, None
    except urllib.error.HTTPError as exc:
        exc.close()
        return Response(exc.code), _transient(exc.code), _retry_after(exc.headers)
    except (RedirectRefused, TooLarge, ValueError) as exc:
        return Response(0, _reason(exc)), False, None
    except (OSError, http.client.HTTPException) as exc:
        return Response(0, _reason(exc)), True, None


def fetch(url: str, dest: Path, max_bytes: int | None = None) -> Response:
    """GET url into the file dest (see the module docstring)."""
    url = _URL_UNSAFE_RE.sub(lambda m: f"%{ord(m.group(0)):02X}", url)
    try:
        url, authorization = split_userinfo(url)
    except ValueError as exc:
        return Response(0, _reason(exc))
    handlers: list[urllib.request.BaseHandler] = [_RedirectHandler(redirect_protocols(url))]
    if authorization:
        handlers.append(_BasicAuth(_origin(url), authorization))
    opener = urllib.request.build_opener(*handlers)
    delay = 1.0
    for attempt in range(RETRIES + 1):
        response, retry, retry_after = _get(opener, url, dest, max_bytes)
        if not retry or attempt == RETRIES:
            break
        _sleep(delay if retry_after is None else retry_after)
        delay *= 2
    if not response.ok:
        dest.unlink(missing_ok=True)
    return response
