"""The MinPin pinning API calls: upload one CAR, point one IPNS name."""

import contextlib
import http.client
import json
import re
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from .errors import (
    EXIT_AUTH,
    EXIT_BUSY,
    EXIT_NETWORK,
    EXIT_REJECTED,
    EXIT_SERVER,
    EXIT_TOO_LARGE,
    EXIT_USAGE,
    DeployError,
)

DEFAULT_API_URL = "https://pinning.minpin.me/api/v1"
CAR_CONTENT_TYPE = "application/vnd.ipld.car"

#: Attempts for a 429 or 503 before giving up, and the longest single wait.
MAX_ATTEMPTS = 4
MAX_WAIT_SECONDS = 60.0
_DEFAULT_WAIT_SECONDS = 2.0
_REQUEST_TIMEOUT_SECONDS = 600

_NAME = re.compile(r"k51[a-z0-9]{1,125}")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}

_MESSAGES = {
    400: ("The file was rejected as not a valid CARv1 file.", EXIT_REJECTED),
    401: ("The token was not accepted. Check MINPIN_TOKEN.", EXIT_AUTH),
    403: ("The token cannot do this. It needs the pinning:write scope and a linked pinning account.", EXIT_AUTH),
    404: ("Not found. Check the IPNS name belongs to your account.", EXIT_REJECTED),
    409: ("The account cannot take this now.", EXIT_REJECTED),
    411: ("The server wanted a Content-Length header.", EXIT_REJECTED),
    413: ("The server says the CAR file is over its 100 MB limit.", EXIT_TOO_LARGE),
    415: ("The server did not accept the CAR content type.", EXIT_REJECTED),
    429: ("Too many uploads are running; gave up after retrying.", EXIT_BUSY),
    502: ("The pinning cluster could not store the file.", EXIT_SERVER),
    503: ("The server stayed busy; gave up after retrying.", EXIT_BUSY),
}
_NAME_MESSAGES = {
    400: ("The name update was rejected as invalid.", EXIT_REJECTED),
    401: _MESSAGES[401],
    403: ("The token cannot change names. It needs the pinning:write scope and a linked pinning account.", EXIT_AUTH),
    404: ("The IPNS name was not found. Check it belongs to your account.", EXIT_REJECTED),
    409: ("The name cannot be changed now.", EXIT_REJECTED),
    429: ("Too many requests; gave up after retrying.", EXIT_BUSY),
    503: ("The server stayed busy; gave up after retrying.", EXIT_BUSY),
}
_RETRIED = {429, 503}


@dataclass(frozen=True)
class Request:
    """One HTTP request to send. Redirects are never followed, so the token stays with this host."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes | BinaryIO


@dataclass(frozen=True)
class Response:
    """One HTTP answer, already read."""

    status: int
    headers: dict[str, str]
    body: bytes


def check_name(name: str) -> None:
    """Refuse an IPNS name that is not base36 starting with k51."""

    if not _NAME.fullmatch(name):
        raise DeployError("--ipns-name must be a base36 IPNS name starting with k51.", EXIT_USAGE)


def check_api_url(api_url: str) -> str:
    """Return *api_url* without a trailing slash; allow plain http only on loopback."""

    parsed = urllib.parse.urlsplit(api_url)
    secure = parsed.scheme == "https" and bool(parsed.hostname)
    local = parsed.scheme == "http" and parsed.hostname in _LOOPBACK
    if not (secure or local):
        raise DeployError("--api-url must be an https URL.", EXIT_USAGE)
    try:
        parsed.port
    except ValueError:
        raise DeployError("--api-url has a port that is not a number from 0 to 65535.", EXIT_USAGE) from None
    return api_url.rstrip("/")


def _send(request: Request) -> Response:
    """Send *request* once; HTTP error statuses are answers, not exceptions.

    A server may refuse a large upload (413, 429) and close before the body is
    fully sent. When the send breaks that way, the answer is still read.
    """

    parts = urllib.parse.urlsplit(request.url)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    conn: http.client.HTTPConnection
    if parts.scheme == "https":
        # No context argument: the default context verifies the certificate and the host name.
        conn = http.client.HTTPSConnection(str(parts.hostname), parts.port, timeout=_REQUEST_TIMEOUT_SECONDS)
    else:
        conn = http.client.HTTPConnection(str(parts.hostname), parts.port, timeout=_REQUEST_TIMEOUT_SECONDS)
    try:
        try:
            conn.request(request.method, target, body=request.body, headers=request.headers)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the server may have answered early; if not, getresponse() fails below
        reply = conn.getresponse()
        return Response(reply.status, dict(reply.getheaders()), reply.read())
    except (OSError, http.client.HTTPException) as exc:
        raise DeployError(f"Could not reach the pinning API: {exc}", EXIT_NETWORK)
    finally:
        conn.close()


def _retry_wait(response: Response, attempt: int) -> float:
    """Seconds to wait before retrying: Retry-After if usable, else backoff; bounded."""

    given = {key.lower(): value for key, value in response.headers.items()}.get("retry-after", "")
    wait = float(given) if given.isdigit() else _DEFAULT_WAIT_SECONDS * (2 ** attempt)
    return min(wait, MAX_WAIT_SECONDS)


def _failure_text(response: Response) -> str:
    """The server's own explanation of a refusal, if it sent the documented shape."""

    try:
        error = json.loads(response.body)["error"]
        parts = [str(error["reason"]), str(error.get("details", ""))]
    except (ValueError, KeyError, TypeError):
        return ""
    return " ".join(part for part in parts if part)


def _raise_for(response: Response, messages: dict[int, tuple[str, int]] = _MESSAGES) -> None:
    """Raise the ``DeployError`` for a refusal status."""

    message, code = messages.get(response.status, ("", EXIT_SERVER))
    if not message:
        message = f"Unexpected answer from the pinning API (HTTP {response.status})."
    detail = _failure_text(response)
    raise DeployError(f"{message} {detail}".strip() + f" [HTTP {response.status}]", code)


def request_with_retry(
    make_request: Callable[[], Request],
    sleep: Callable[[float], None],
    ok: int,
    messages: dict[int, tuple[str, int]] = _MESSAGES,
) -> Response:
    """Send the request, retrying 429 and 503 up to :data:`MAX_ATTEMPTS` times in all."""

    attempt = 0
    while True:
        response = _send(make_request())
        if response.status == ok:
            return response
        attempt += 1
        if response.status not in _RETRIED or attempt >= MAX_ATTEMPTS:
            _raise_for(response, messages)
        sleep(_retry_wait(response, attempt - 1))


def upload_car(api_url: str, token: str, car_path: Path, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Upload *car_path*; return the pin status the server answers with."""

    size = car_path.stat().st_size
    with contextlib.ExitStack() as stack:

        def make() -> Request:
            # A fresh file object each attempt: a retry must send the file from byte zero.
            handle = stack.enter_context(car_path.open("rb"))
            return Request(
                "POST",
                f"{api_url}/upload",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": CAR_CONTENT_TYPE,
                    "Content-Length": str(size),
                    "Accept": "application/json",
                },
                body=handle,
            )

        response = request_with_retry(make, sleep, ok=202)
    return _json_object(response)


def set_name_value(api_url: str, token: str, name: str, cid: str, sleep: Callable[[float], None] = time.sleep) -> None:
    """Point the custodial IPNS *name* at ``/ipfs/<cid>``."""

    check_name(name)
    body = json.dumps({"value": f"/ipfs/{cid}"}).encode()

    def make() -> Request:
        return Request(
            "PUT",
            f"{api_url}/names/{name}/value",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            body=body,
        )

    request_with_retry(make, sleep, ok=200, messages=_NAME_MESSAGES)


def _json_object(response: Response) -> dict[str, Any]:
    """Decode a JSON object body or raise ``DeployError``."""

    try:
        value = json.loads(response.body)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise DeployError("The pinning API answered with something that is not JSON.", EXIT_SERVER)
    return value
