"""The MinPin pinning API calls: upload one CAR in chunks, point one IPNS name."""

import contextlib
import http.client
import json
import re
import time
import unicodedata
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

DEFAULT_API_URL = "https://pinning.minpin.me/api/v2"
CHUNK_CONTENT_TYPE = "application/octet-stream"
#: The longest pin name the API takes, in characters.
MAX_PIN_NAME_LENGTH = 255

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
#: Refusals told apart by the server's code (spelled as ``/api/v1`` does; see :func:`_refusal`),
#: ahead of the status's own message.
_REASON_MESSAGES = {
    "PAID_PLAN_REQUIRED": (
        "IPNS names need a paid MinPin plan; the token is fine. Upgrade the account, then deploy again.",
        EXIT_REJECTED,
    ),
}
#: Batch states from which the server will pin the upload without further help.
_SEALED_OR_LATER = {"sealed", "adding", _PINNED}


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


def check_pin_name(name: str) -> None:
    """Refuse a pin name that is too long or holds a control character."""

    if len(name) > MAX_PIN_NAME_LENGTH or any(unicodedata.category(char) == "Cc" for char in name):
        raise DeployError(
            f"--name must be at most {MAX_PIN_NAME_LENGTH} characters and hold no control characters.", EXIT_USAGE
        )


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
        # Not an old-Python misuse: this tool requires 3.10+ and sets a timeout.
        # nosemgrep: httpsconnection-detected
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
    wait = float(given) if given.isdigit() else _DEFAULT_WAIT_SECONDS * (2**attempt)
    return min(wait, MAX_WAIT_SECONDS)


@dataclass(frozen=True)
class _Refusal:
    """What an error body says, whichever version of the API sent it."""

    #: The code in capitals, as ``/api/v1`` spells it; ``/api/v2`` sends it in lower case.
    reason: str
    details: str
    #: The ``missing`` member as sent, unchecked.
    missing: object


def _refusal(response: Response) -> _Refusal | None:
    """Read the server's refusal, or ``None`` if the body has neither documented shape.

    ``/api/v1`` answers ``{"error": {"reason", "details", ...}}`` and
    ``/api/v2`` answers ``{"error": <code>, "detail", ...}``. An ``api-url``
    may name either, so both are read.
    """

    try:
        body = json.loads(response.body)
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, dict):
        reason, details, missing = error.get("reason"), error.get("details"), error.get("missing")
    else:
        reason, details, missing = error, body.get("detail"), body.get("missing")
    if not isinstance(reason, str):
        return None
    return _Refusal(reason.upper(), str(details or ""), missing)


def _failure_reason(response: Response) -> str:
    """The server's code for a refusal, or ``""``."""

    refusal = _refusal(response)
    return refusal.reason if refusal else ""


def _failure_text(response: Response) -> str:
    """The server's own explanation of a refusal: its sentence, else its code.

    The code is left out beside a sentence, so that a refusal reads the same
    from both versions: they name some conditions differently (``/api/v1``
    calls most upload refusals ``ERROR``) but explain them in the same words.
    """

    refusal = _refusal(response)
    return (refusal.details or refusal.reason) if refusal else ""


def _raise_for(response: Response, messages: dict[int, tuple[str, int]] = _MESSAGES) -> NoReturn:
    """Raise the ``DeployError`` for a refusal status."""

    message, code = messages.get(response.status, ("", EXIT_SERVER))
    if response.status == 403 and _failure_reason(response) in _REASON_MESSAGES:
        message, code = _REASON_MESSAGES[_failure_reason(response)]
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

    upload_id: str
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
    api_url: str,
    token: str,
    path: Path,
    messages: dict[int, tuple[str, int]],
    sleep: Callable[[float], None],
    name: str,
) -> _Upload:
    """Open a batch for one CAR file of *path*'s size; check the chunk plan the server answers."""

    size = path.stat().st_size
    payload: dict[str, object] = {"kind": "car", "size": size}
    if name:
        payload["name"] = name
    make = _json_call("POST", f"{api_url}/uploads", token, payload)
    plan = _json_object(request_with_retry(make, sleep, ok=201, messages=messages))
    # Read apart from the plan's other fields, so a good id still frees the batch when they are bad.
    opened = plan.get("id")
    try:
        upload_id, chunk_size = plan["id"], plan["chunk_size"]
        (entry,) = plan["entries"]
        entry_id, chunk_count = entry["id"], entry["chunk_count"]
    except (KeyError, TypeError, ValueError):
        upload_id = None
    if not (
        isinstance(upload_id, str)
        and isinstance(entry_id, str)
        and isinstance(chunk_size, int)
        and not isinstance(chunk_size, bool)
        and chunk_size > 0
        and isinstance(chunk_count, int)
        and not isinstance(chunk_count, bool)
        and chunk_count == -(-size // chunk_size)
    ):
        if isinstance(opened, str):
            # The batch is open and holds storage; free it rather than wait out the TTL.
            url = f"{api_url}/uploads/{urllib.parse.quote(opened, safe='')}"
            with contextlib.suppress(DeployError):
                _send(_json_call("DELETE", url, token)())
        raise DeployError("The pinning API answered with an upload plan this tool cannot follow.", EXIT_SERVER)
    url = f"{api_url}/uploads/{urllib.parse.quote(upload_id, safe='')}"
    entry_url = f"{url}/entries/{urllib.parse.quote(entry_id, safe='')}"
    return _Upload(upload_id, url, entry_id, entry_url, token, path, size, chunk_size, chunk_count, messages, sleep)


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

    refusal = _refusal(response)
    if refusal is None or refusal.reason != "UPLOAD_INCOMPLETE" or not isinstance(refusal.missing, list):
        return []
    return [index for index in refusal.missing if isinstance(index, int) and 0 <= index < chunk_count]


def _retry_network(up: _Upload, make: Callable[[], Request], accept: Collection[int] = ()) -> Response:
    """Send an idempotent call, retrying a lost answer up to :data:`CHUNK_ATTEMPTS` times in all."""

    attempt = 0
    while True:
        try:
            return request_with_retry(make, up.sleep, ok=200, messages=up.messages, accept=accept)
        except DeployError as exc:
            attempt += 1
            if exc.exit_code != EXIT_NETWORK or attempt >= CHUNK_ATTEMPTS:
                raise
            up.sleep(_retry_wait(Response(0, {}, b""), attempt - 1))


def _complete_entry(up: _Upload) -> None:
    """Complete the CAR entry; resend any chunk the server says is missing, once."""

    make = _json_call("POST", f"{up.entry_url}/complete", up.token)
    response = _retry_network(up, make, accept={409})
    if response.status == 200:
        return
    missing = _missing(response, up.chunk_count)
    if not missing:
        _raise_for(response, up.messages)
    for index in missing:
        _put_chunk(up, index)
    _retry_network(up, make)


def _cancel(up: _Upload) -> None:
    """Cancel the batch so its reserved storage is freed at once; best effort only."""

    with contextlib.suppress(DeployError):
        _send(_json_call("DELETE", up.url, up.token)())


def _await_pin(up: _Upload, status: dict[str, Any]) -> dict[str, Any]:
    """Poll the sealed batch until the server pins it or gives up.

    Polls for about :data:`PIN_WAIT_SECONDS`: only the poll sleeps count toward
    that budget, so the wall-clock time runs longer when requests are slow or
    retried.
    """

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
                f"The upload was sent but not pinned after about {PIN_WAIT_SECONDS // 60} minutes of polling; "
                "check the dashboard before deploying again.",
                EXIT_SERVER,
            )
        up.sleep(interval)
        waited += interval
        interval = min(interval * 2, _POLL_MAX_SECONDS)
        status = _status_now(up)


def upload_car(
    api_url: str,
    token: str,
    car_path: Path,
    sleep: Callable[[float], None] = time.sleep,
    name: str = "",
) -> dict[str, Any]:
    """Upload *car_path* through the chunked upload API; return the batch status once it is pinned.

    Opens a batch with one CAR entry, PUTs each chunk at the server's chunk
    size straight from the file, completes the entry and the batch, then
    polls until the server reports the batch ``recorded``. A failure before
    the seal is sent cancels it, freeing the storage it reserved. A seal whose
    outcome is unknown never cancels; see :func:`_after_failed_seal`.
    A non-empty *name* is sent as the pin's name.
    """

    check_pin_name(name)
    size = car_path.stat().st_size
    messages = {**_MESSAGES, 413: (f"The server cannot take a CAR file of {binary_size(size)}.", EXIT_TOO_LARGE)}
    up = _open_upload(api_url, token, car_path, messages, sleep, name)
    try:
        for index in range(up.chunk_count):
            _put_chunk(up, index)
        _complete_entry(up)
    except DeployError:
        _cancel(up)
        raise
    seal = _json_call("POST", f"{up.url}/complete", token)
    attempts = 0

    def counted_seal() -> Request:
        nonlocal attempts
        attempts += 1
        return seal()

    try:
        status = _json_object(_retry_network(up, counted_seal))
    except DeployError as exc:
        status = _after_failed_seal(up, seal, exc, attempts)
    return _await_pin(up, status)


def _unsure_of_seal(up: _Upload, cause: DeployError) -> DeployError:
    """The error for a seal whose outcome could not be learned; the batch is left alone."""

    return DeployError(
        f"{cause.message} The upload {up.upload_id} was sent in full, but whether the server sealed it is "
        "unknown, so it was not cancelled: it may still be pinned. Check the dashboard before deploying "
        "again; an upload that was never sealed expires on its own.",
        EXIT_NETWORK,
    )


def _after_failed_seal(up: _Upload, seal: Callable[[], Request], exc: DeployError, attempts: int) -> dict[str, Any]:
    """Decide what a failed seal leaves; return a status for :func:`_await_pin` or raise.

    The rule: when the only seal request sent (*attempts* is 1) was plainly
    refused (any answer that is not a lost one, a busy one or a 5xx), nothing
    was sealed, so the batch is cancelled to free its storage, as before the
    seal. A refusal after an earlier attempt was lost, busy or a 5xx proves
    less: a 401 or 403 can come from the token check, which runs before the
    server looks at the batch, so the earlier attempt may have sealed it.
    Once a seal's outcome is unknown, the tool never cancels: the server's
    cancel abandons a ``sealed`` batch and deletes its
    staged files, and an unlocked status read can show ``open`` while a seal
    whose answer was lost still waits on the row lock. So the status is read:
    ``sealed`` or later, ``failed`` or ``abandoned`` go to the pin wait,
    which reports each; ``open`` is sealed again, which is safe because the
    server answers a sealed batch unchanged and takes the same row lock, so
    it lands after any seal still in flight; anything else, or a status that
    cannot be read, raises naming the upload and leaves it to finish or to
    expire on its TTL.
    """

    if attempts == 1 and exc.exit_code not in (EXIT_NETWORK, EXIT_BUSY, EXIT_SERVER):
        _cancel(up)
        raise exc
    try:
        status = _status_now(up)
    except DeployError:
        status = {}
    state = status.get("state")
    if isinstance(state, str) and (state in _SEALED_OR_LATER or state in _NOT_PINNED):
        return status
    if state != "open":
        raise _unsure_of_seal(up, exc) from exc
    try:
        return _json_object(_retry_network(up, seal))
    except DeployError as again:
        if again.exit_code in (EXIT_NETWORK, EXIT_BUSY, EXIT_SERVER, EXIT_AUTH):
            raise _unsure_of_seal(up, again) from again
        raise


def get_name_value(api_url: str, token: str, name: str, sleep: Callable[[float], None] = time.sleep) -> str | None:
    """What the IPNS *name* points at now, or ``None`` when it has never pointed at anything."""

    check_name(name)
    make = _json_call("GET", f"{api_url}/names/{name}", token)
    answer = _json_object(request_with_retry(make, sleep, ok=200, messages=_NAME_MESSAGES))
    value = answer.get("value", 0)
    if value is None or isinstance(value, str):
        return value
    raise DeployError("The pinning API did not say what the IPNS name points at.", EXIT_SERVER)


def set_name_value(
    api_url: str, token: str, name: str, cid: str, sleep: Callable[[float], None] = time.sleep
) -> Response:
    """Point the custodial IPNS *name* at ``/ipfs/<cid>``; return the server's answer."""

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

    return request_with_retry(make, sleep, ok=200, messages=_NAME_MESSAGES)


def _json_object(response: Response) -> dict[str, Any]:
    """Decode a JSON object body or raise ``DeployError``."""

    try:
        value = json.loads(response.body)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise DeployError("The pinning API answered with something that is not JSON.", EXIT_SERVER)
    return value
