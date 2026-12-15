"""The MinPin pinning API calls: upload one CAR in chunks, point one IPNS name."""

import contextlib
import http.client
import json
import re
import time
import urllib.parse
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from .errors import (
    EXIT_AUTH,
    EXIT_BUILD,
    EXIT_BUSY,
    EXIT_NETWORK,
    EXIT_REJECTED,
    EXIT_SERVER,
    EXIT_TOO_LARGE,
    EXIT_USAGE,
    DeployError,
)

DEFAULT_API_URL = "https://pinning.minpin.me/api/v1"
CHUNK_CONTENT_TYPE = "application/octet-stream"

#: Attempts for a 429 or 503 before giving up, and the longest single wait.
MAX_ATTEMPTS = 4
MAX_WAIT_SECONDS = 60.0
_DEFAULT_WAIT_SECONDS = 2.0
_REQUEST_TIMEOUT_SECONDS = 600

#: Tries for one chunk PUT that fails in passing (no answer, 429 or a 5xx
#: other than 507) before giving up.
CHUNK_ATTEMPTS = 5
#: How long, in all, to wait for the server to pin a sealed upload.
PIN_WAIT_SECONDS = 30 * 60
_POLL_FIRST_SECONDS = 2.0
_POLL_MAX_SECONDS = 30.0
_BLOCK_BYTES = 1024 * 1024
#: Batch states after which nothing more will happen.
_PINNED = "recorded"
_NOT_PINNED = {"failed": "could not pin the upload", "abandoned": "cancelled the upload before pinning it"}

_NAME = re.compile(r"k51[a-z0-9]{1,125}")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}

_MESSAGES = {
    400: ("The upload was refused as invalid.", EXIT_REJECTED),
    401: ("The token was not accepted. Check MINPIN_TOKEN.", EXIT_AUTH),
    403: (
        "The token cannot do this. "
        "Use a pinning API token from the dashboard, or a login resource token "
        "carrying pinning:write, on a linked pinning account.",
        EXIT_AUTH,
    ),
    404: (
        "Not found. Check that --api-url points at a pinning API that offers chunked uploads (/uploads).",
        EXIT_REJECTED,
    ),
    409: ("The account cannot take this upload now.", EXIT_REJECTED),
    410: ("The upload expired before it was finished; deploy again.", EXIT_REJECTED),
    413: ("The server cannot take a CAR file this large.", EXIT_TOO_LARGE),
    429: ("Too many requests; gave up after retrying.", EXIT_BUSY),
    502: ("The pinning cluster could not store the file.", EXIT_SERVER),
    503: ("The server stayed busy with other uploads; gave up after retrying.", EXIT_BUSY),
    507: ("The server has no room to stage the upload now; try again later.", EXIT_BUSY),
}
_NAME_MESSAGES = {
    400: ("The name update was rejected as invalid.", EXIT_REJECTED),
    401: _MESSAGES[401],
    403: (
        "The token cannot change names. "
        "Use a pinning API token from the dashboard, or a login resource token "
        "carrying pinning:write, on a linked pinning account.",
        EXIT_AUTH,
    ),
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
    body: bytes | Iterable[bytes]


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

    A server may refuse a large chunk (413, 429) and close before the body is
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


def _raise_for(response: Response, messages: dict[int, tuple[str, int]] = _MESSAGES) -> NoReturn:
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
    accept: Collection[int] = (),
) -> Response:
    """Send the request, retrying 429 and 503 up to :data:`MAX_ATTEMPTS` times in all.

    Answers *ok* and any status in *accept*; raises for any other.
    """

    attempt = 0
    while True:
        response = _send(make_request())
        if response.status == ok or response.status in accept:
            return response
        attempt += 1
        if response.status not in _RETRIED or attempt >= MAX_ATTEMPTS:
            _raise_for(response, messages)
        sleep(_retry_wait(response, attempt - 1))


def binary_size(count: int) -> str:
    """*count* bytes in binary units (KiB, MiB, GiB), as the dashboard shows sizes."""

    for unit, power in (("GiB", 3), ("MiB", 2), ("KiB", 1)):
        if count >= 1024**power:
            return f"{count / 1024**power:.1f} {unit}"
    return f"{count} B"


def _headers(token: str, length: int, content_type: str = "application/json") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": content_type,
        "Content-Length": str(length),
    }


def _json_call(method: str, url: str, token: str, payload: object = None) -> Callable[[], Request]:
    """A request maker for a JSON call; *payload* ``None`` sends an empty body."""

    body = b"" if payload is None else json.dumps(payload).encode()

    def make() -> Request:
        return Request(method, url, _headers(token, len(body)), body)

    return make


def _chunk_body(path: Path, offset: int, length: int) -> Iterator[bytes]:
    """Read *length* bytes of *path* from *offset*, a block at a time, so no chunk sits in memory whole."""

    with path.open("rb") as handle:
        handle.seek(offset)
        remaining = length
        while remaining:
            block = handle.read(min(_BLOCK_BYTES, remaining))
            if not block:
                raise DeployError("The CAR file got shorter while it was being uploaded.", EXIT_BUILD)
            remaining -= len(block)
            yield block


@dataclass(frozen=True)
class _Upload:
    """One open batch holding one CAR entry, and how to reach it."""

    url: str
    entry_id: str
    entry_url: str
    token: str
    path: Path
    size: int
    chunk_size: int
    chunk_count: int
    messages: dict[int, tuple[str, int]]
    sleep: Callable[[float], None]


def _open_upload(
    api_url: str, token: str, path: Path, messages: dict[int, tuple[str, int]], sleep: Callable[[float], None],
) -> _Upload:
    """Open a batch for one CAR file of *path*'s size; check the chunk plan the server answers."""

    size = path.stat().st_size
    make = _json_call("POST", f"{api_url}/uploads", token, {"kind": "car", "size": size})
    plan = _json_object(request_with_retry(make, sleep, ok=201, messages=messages))
    try:
        upload_id, chunk_size = plan["id"], plan["chunk_size"]
        (entry,) = plan["entries"]
        entry_id, chunk_count = entry["id"], entry["chunk_count"]
    except (KeyError, TypeError, ValueError):
        upload_id = None
    if not (
        isinstance(upload_id, str) and isinstance(entry_id, str)
        and isinstance(chunk_size, int) and chunk_size > 0 and chunk_count == -(-size // chunk_size)
    ):
        raise DeployError("The pinning API answered with an upload plan this tool cannot follow.", EXIT_SERVER)
    url = f"{api_url}/uploads/{urllib.parse.quote(upload_id, safe='')}"
    entry_url = f"{url}/entries/{urllib.parse.quote(entry_id, safe='')}"
    return _Upload(url, entry_id, entry_url, token, path, size, chunk_size, chunk_count, messages, sleep)


def _status_now(up: _Upload) -> dict[str, Any]:
    """The batch's status, or ``{}`` when asking failed in a way worth riding out."""

    make = _json_call("GET", up.url, up.token)
    try:
        return _json_object(request_with_retry(make, up.sleep, ok=200, messages=up.messages))
    except DeployError as exc:
        if exc.exit_code in (EXIT_NETWORK, EXIT_BUSY, EXIT_SERVER):
            return {}
        raise


def _received(up: _Upload) -> set[int]:
    """The chunk indices of the CAR entry the server reports as stored."""

    entries = _status_now(up).get("entries")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("id") == up.entry_id:
            received = entry.get("received")
            return {index for index in received if isinstance(index, int)} if isinstance(received, list) else set()
    return set()


def _passing(status: int) -> bool:
    """A chunk answer worth sending again: 429, or a 5xx but 507 (disk full does not pass soon)."""

    return status == 429 or (500 <= status < 600 and status != 507)


def _send_chunk_once(up: _Upload, index: int) -> Response | None:
    """PUT chunk *index* once; ``None`` when no answer came."""

    offset = index * up.chunk_size
    length = min(up.chunk_size, up.size - offset)
    request = Request(
        "PUT",
        f"{up.entry_url}/chunks/{index}",
        _headers(up.token, length, CHUNK_CONTENT_TYPE),
        _chunk_body(up.path, offset, length),
    )
    try:
        return _send(request)
    except DeployError as exc:
        if exc.exit_code != EXIT_NETWORK:
            raise
        return None


def _put_chunk(up: _Upload, index: int) -> None:
    """Store chunk *index*, retrying a passing failure with backoff up to :data:`CHUNK_ATTEMPTS` times.

    Before each retry the status is asked: a chunk the server already holds
    (its answer was lost) is not sent again.
    """

    attempt = 0
    while True:
        response = _send_chunk_once(up, index)
        if response is not None and response.status == 200:
            return
        if response is not None and not _passing(response.status):
            _raise_for(response, up.messages)
        attempt += 1
        if attempt >= CHUNK_ATTEMPTS:
            if response is None:
                raise DeployError(
                    f"Could not reach the pinning API to send chunk {index + 1} of {up.chunk_count} "
                    f"after {CHUNK_ATTEMPTS} tries.",
                    EXIT_NETWORK,
                )
            _raise_for(response, up.messages)
        up.sleep(_retry_wait(response or Response(0, {}, b""), attempt - 1))
        if index in _received(up):
            return


def _missing(response: Response, chunk_count: int) -> list[int]:
    """The chunk indices an ``UPLOAD_INCOMPLETE`` refusal lists, if it is one."""

    try:
        error = json.loads(response.body)["error"]
        listed = error["missing"] if error["reason"] == "UPLOAD_INCOMPLETE" else []
    except (ValueError, KeyError, TypeError):
        return []
    if not isinstance(listed, list):
        return []
    return [index for index in listed if isinstance(index, int) and 0 <= index < chunk_count]


def _complete_entry(up: _Upload) -> None:
    """Complete the CAR entry; resend any chunk the server says is missing, once."""

    make = _json_call("POST", f"{up.entry_url}/complete", up.token)
    response = request_with_retry(make, up.sleep, ok=200, messages=up.messages, accept={409})
    if response.status == 200:
        return
    missing = _missing(response, up.chunk_count)
    if not missing:
        _raise_for(response, up.messages)
    for index in missing:
        _put_chunk(up, index)
    request_with_retry(make, up.sleep, ok=200, messages=up.messages)


def _cancel(up: _Upload) -> None:
    """Cancel the batch so its reserved storage is freed at once; best effort only."""

    with contextlib.suppress(DeployError):
        _send(_json_call("DELETE", up.url, up.token)())


def _await_pin(up: _Upload, status: dict[str, Any]) -> dict[str, Any]:
    """Poll the sealed batch until the server pins it or gives up, waiting at most :data:`PIN_WAIT_SECONDS`."""

    waited = 0.0
    interval = _POLL_FIRST_SECONDS
    while True:
        state = status.get("state")
        if state == _PINNED:
            return status
        if isinstance(state, str) and state in _NOT_PINNED:
            reason = status.get("error")
            detail = f" {reason}" if isinstance(reason, str) and reason else ""
            raise DeployError(f"The pinning API {_NOT_PINNED[state]}.{detail}", EXIT_SERVER)
        if waited >= PIN_WAIT_SECONDS:
            raise DeployError(
                f"The upload was sent but not pinned within {PIN_WAIT_SECONDS // 60} minutes; "
                "check the dashboard before deploying again.",
                EXIT_SERVER,
            )
        up.sleep(interval)
        waited += interval
        interval = min(interval * 2, _POLL_MAX_SECONDS)
        status = _status_now(up)


def upload_car(api_url: str, token: str, car_path: Path, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Upload *car_path* through the chunked upload API; return the batch status once it is pinned.

    Opens a batch with one CAR entry, PUTs each chunk at the server's chunk
    size straight from the file, completes the entry and the batch, then
    polls until the server reports the batch ``recorded``. A failure before
    the batch is sealed cancels it, freeing the storage it reserved.
    """

    size = car_path.stat().st_size
    messages = {**_MESSAGES, 413: (f"The server cannot take a CAR file of {binary_size(size)}.", EXIT_TOO_LARGE)}
    up = _open_upload(api_url, token, car_path, messages, sleep)
    try:
        for index in range(up.chunk_count):
            _put_chunk(up, index)
        _complete_entry(up)
        seal = _json_call("POST", f"{up.url}/complete", token)
        status = _json_object(request_with_retry(seal, sleep, ok=200, messages=messages))
    except DeployError:
        _cancel(up)
        raise
    return _await_pin(up, status)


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
