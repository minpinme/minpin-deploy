"""Mark the deployments a new one supersedes, and delete those marked long enough ago.

When a deployment stopped being live is written, never inferred: after the
IPNS name moves, each superseded pin is renamed with a dated label, and only a
pin already carrying an old enough label may be deleted.

A label on the live deployment is false: the name was moved back to it. Such a
label is removed before the name moves on, because a run that stops between
the move and the new labels leaves no trace of what was live. Unlabeled, the
pin is kept.

Deleting a pin cannot be undone, so every doubt keeps the pin: a list that is
not whole, a creation time or CID that cannot be read, a new pin missing from
the list, or a false label that may remain deletes nothing it touches.
"""

import base64
import re
import sys
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from .api import _MESSAGES, MAX_PIN_NAME_LENGTH, _json_call, _json_object, request_with_retry
from .errors import EXIT_AUTH, EXIT_BUSY, EXIT_NETWORK, EXIT_SERVER, DeployError

DEFAULT_KEEP = 1
DEFAULT_MIN_AGE_HOURS = 48
#: The most pins the API lists in one page.
PAGE_LIMIT = 1000
#: The longest all retries of :func:`clear_marks` may wait together: the name waits for it to move.
MAX_CLEAR_WAIT_SECONDS = 120.0
#: Stands for a name's value that could not be read. Like any value that is
#: not a CID, it does not say which deployment was live.
UNREADABLE = ""
#: Every status the API has. It lists only ``pinned`` when none is named, which
#: would hide a new pin that is still queued, and an old one that failed.
_STATUSES = "queued,pinning,pinned,failed"
#: The account API's mounts; the Pinning Service API sits beside them.
_API_PATHS = ("/api/v1", "/api/v2")

_PRUNE_MESSAGES = {status: _MESSAGES[status] for status in (401, 429)} | {
    403: ("The token cannot list, rename, or delete pins.", EXIT_AUTH),
    503: ("The server stayed busy; gave up after retrying.", EXIT_BUSY),
}
#: Failures the next rename or delete would only meet again.
_HOPELESS = {EXIT_AUTH, EXIT_BUSY, EXIT_NETWORK}

#: Safe as one path segment as it stands: a ``..`` must never reach a PATCH or DELETE.
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]+")
_TIMESTAMP = re.compile(r"(\d{4}-\d\d-\d\d)[Tt](\d\d:\d\d:\d\d)(?:\.(\d+))?([Zz]|[+-]\d\d:\d\d)", re.ASCII)
#: The label a superseded pin's name ends with. Labels in a row are one, read by the last, so removing it leaves none.
_LABEL = re.compile(r"(?: \(superseded (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\))+\Z", re.ASCII)
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


@dataclass(frozen=True)
class PrunePolicy:
    """Which superseded deployments may be deleted."""

    prefix: str
    keep: int = DEFAULT_KEEP
    min_age_hours: int = DEFAULT_MIN_AGE_HOURS


@dataclass(frozen=True)
class Repoint:
    """The move of the IPNS name: its value before, and the headers of the answer that moved it.

    *previous* is ``None`` for a name that never pointed at anything, and
    :data:`UNREADABLE` when unknown. *cleared* says that :func:`clear_marks`
    finished before the move; without it nothing is deleted.
    """

    previous: str | None
    headers: dict[str, str]
    cleared: bool


@dataclass(frozen=True)
class _Pin:
    """One listed pin; ``created`` is ``None`` when it could not be read."""

    requestid: str
    cid: str
    name: str | None
    status: object
    created: datetime | None


def pins_url(api_url: str) -> str:
    """The pins collection served beside *api_url*, always on the same host.

    The Pinning Service API sits where ``/api/v1`` and ``/api/v2`` do, so
    either ending is replaced. An *api_url* with neither says nothing about
    where pins are, so the host's root is used.
    """

    parts = urllib.parse.urlsplit(api_url)
    path = parts.path.rstrip("/")
    base = next((path.removesuffix(ending) for ending in _API_PATHS if path.endswith(ending)), "")
    return f"{parts.scheme}://{parts.netloc}{base}/pins"


def _timestamp(value: object) -> datetime | None:
    """Read an RFC 3339 timestamp, or ``None``. Python 3.10's ``fromisoformat`` alone reads fewer forms."""

    match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    day, clock, fraction, offset = match.groups()
    offset = "+00:00" if offset in "Zz" else offset
    try:
        text = f"{day}T{clock}.{(fraction or '')[:6]:0<6}{offset}"
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _digest(cid: str) -> bytes | None:
    """The SHA-256 digest inside a directory's CID, the same for its v0 and v1 spellings.

    ``None`` for any CID of another form; a pin holding one is never deleted.
    """

    try:
        if cid.startswith("Qm") and len(cid) == 46:
            number = 0
            for char in cid:
                number = number * 58 + _BASE58.index(char)
            multihash = number.to_bytes(34, "big")
        elif cid[:1] in ("b", "B"):
            body = cid[1:].upper()
            raw = base64.b32decode(body + "=" * (-len(body) % 8))
            multihash = raw[2:] if raw[:2] == b"\x01\x70" else b""
        else:
            return None
    except ValueError:
        return None
    return multihash[2:] if len(multihash) == 34 and multihash[:2] == b"\x12\x20" else None


def _read_pin(item: object) -> _Pin:
    """Read one ``PinStatus`` object."""

    pin = item.get("pin") if isinstance(item, dict) else None
    if isinstance(item, dict) and isinstance(pin, dict):
        requestid, cid, name = item.get("requestid"), pin.get("cid"), pin.get("name")
        if isinstance(requestid, str) and _REQUEST_ID.fullmatch(requestid) and isinstance(cid, str):
            named = name if isinstance(name, str) else None
            return _Pin(requestid, cid, named, item.get("status"), _timestamp(item.get("created")))
    raise DeployError("The pinning API listed a pin this tool cannot read.", EXIT_SERVER)


def _read_page(page: dict[str, Any]) -> tuple[int, list[_Pin]]:
    """The pins of one ``PinResults`` page, and how many its query matches in all."""

    count, results = page.get("count"), page.get("results")
    if not isinstance(count, int) or isinstance(count, bool) or not isinstance(results, list):
        raise DeployError("The pinning API answered with a list of pins this tool cannot read.", EXIT_SERVER)
    return count, [_read_pin(item) for item in results]


def _list_pins(url: str, token: str, prefix: str, sleep: Callable[[float], None]) -> list[_Pin]:
    """Every pin whose name contains *prefix*, or ``DeployError`` if the list cannot be read whole.

    ``before`` is strict, so each page asks from just after the oldest time
    seen: pins sharing that time are listed again rather than skipped.
    """

    query = {"name": prefix, "match": "partial", "status": _STATUSES, "limit": str(PAGE_LIMIT)}
    found: dict[str, _Pin] = {}
    total = None
    while True:
        make = _json_call("GET", f"{url}?{urllib.parse.urlencode(query)}", token)
        response = request_with_retry(make, sleep, ok=200, messages=_PRUNE_MESSAGES)
        count, pins = _read_page(_json_object(response))
        total = count if total is None else total
        seen = len(found)
        found.update({pin.requestid: pin for pin in pins})
        if count <= len(pins) and len(found) >= total:
            return list(found.values())
        times = [pin.created for pin in pins if pin.created is not None]
        if count <= len(pins) or len(found) == seen or len(times) < len(pins):
            raise DeployError("The list of pins could not be read to its end.", EXIT_SERVER)
        query["before"] = (min(times) + timedelta(microseconds=1)).isoformat()


def _marked_at(pins: list[_Pin]) -> datetime | None:
    """When the deployment *pins* hold was marked superseded: its newest mark, or ``None`` unless all have one."""

    labels = [_LABEL.search(pin.name or "") for pin in pins]
    times = [_timestamp(label.group(1)) if label else None for label in labels]
    read = [time for time in times if time is not None]
    return max(read) if len(read) == len(times) else None


def _repointed_at(repoint: Repoint, created: datetime) -> datetime:
    """The time to mark with: the ``Date`` of the answer that moved the name, or *created* if that is later.

    The new pin's *created* alone is too early, since the old deployment stays
    live until the move. ``Date`` drops the fraction of its second, so the
    mark is one second past it.
    """

    date = {key.lower(): value for key, value in repoint.headers.items()}.get("date", "")
    try:
        moved = parsedate_to_datetime(date)
    except ValueError:
        moved = None
    if moved is None or moved.tzinfo is None:
        raise DeployError("The pinning API did not say when the IPNS name was updated.", EXIT_SERVER)
    return max(moved, created).astimezone(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)


def _find_new(pins: list[_Pin], pin_id: str, root: bytes | None) -> datetime:
    """The creation time of the new pin, which must be listed holding *root*."""

    made = next((pin for pin in pins if pin.requestid == pin_id), None)
    if made is None or made.created is None or root is None or _digest(made.cid) != root:
        raise DeployError("The new pin could not be matched in the list of pins.", EXIT_SERVER)
    return made.created


def _superseded(pins: list[_Pin], prefix: str, root: bytes | None) -> dict[bytes, list[_Pin]]:
    """The pins named with *prefix*, by deployment, without the new *root*'s.

    A deployment is one CID, however many pins hold it. A pin whose CID cannot
    be compared belongs to none, so it is neither marked nor deleted.
    """

    deployments: dict[bytes, list[_Pin]] = {}
    for pin in pins:
        if pin.name is None or not pin.name.startswith(prefix):
            continue
        if pin.created is None:
            raise DeployError("A deployment has a creation time this tool cannot read.", EXIT_SERVER)
        digest = _digest(pin.cid)
        if digest is not None and digest != root:
            deployments.setdefault(digest, []).append(pin)
    return deployments


def _live(value: str | None) -> bytes | None:
    """The digest of the deployment a name with *value* serves; ``None`` if there is none or *value* hides it."""

    return _digest(value.removeprefix("/ipfs/")) if value is not None else None


def _plan(
    deployments: dict[bytes, list[_Pin]], policy: PrunePolicy, now: datetime, previous: str | None
) -> tuple[list[_Pin], list[_Pin]]:
    """The pins to mark, and the pins to delete, oldest mark first. *previous* is the name's value before the deploy.

    The deployment that was live until now is marked afresh, over any old mark,
    and never deleted. If *previous* does not say which one that was, any of
    them may have been, so all are marked afresh and none is deleted.

    Kept places go by mark, newest first, because that is the order in which
    deployments stopped being live; the order they were made in differs once a
    name is moved back or a repoint fails. The previous one is the first. Equal
    marks have no order, so those are kept together. An unmarked deployment is
    kept without using a place, and so is one that never reached ``pinned``.
    """

    live = _live(previous)
    unknown = previous is not None and live is None
    last_live = deployments.get(live, []) if live is not None else []
    to_mark = list(last_live)
    ranked: list[tuple[datetime, list[_Pin]]] = []
    for digest, held in deployments.items():
        marked = _marked_at(held)
        if unknown:
            to_mark += held
        elif digest == live or max(pin.created for pin in held if pin.created is not None) >= now:
            # As new as the new pin: another deploy may be about to make it live.
            continue
        elif marked is None:
            to_mark += held
        else:
            ranked.append((marked, held))
    ranked.sort(key=lambda entry: entry[0], reverse=True)
    doomed: list[_Pin] = []
    kept, last_kept = int(any(pin.status == "pinned" for pin in last_live)), None
    for marked, held in ranked:
        if kept < policy.keep or marked == last_kept:
            last_kept = marked
            kept += any(pin.status == "pinned" for pin in held)
        elif now - marked >= timedelta(hours=policy.min_age_hours):
            doomed = held + doomed
    return to_mark, doomed


def _marked_name(pin: _Pin, when: datetime) -> str | None:
    """*pin*'s name, labeled superseded at *when* over any old label; ``None``, with a warning, if too long."""

    name = f"{_LABEL.sub('', pin.name or '')} (superseded {when:%Y-%m-%dT%H:%M:%SZ})"
    if len(name) > MAX_PIN_NAME_LENGTH:
        _warn(f"the name of pin {pin.requestid} is too long to mark it superseded, so it is never deleted")
        return None
    return name


def _rename_each(
    api_url: str, token: str, names: dict[str, str], failure: str, sleep: Callable[[float], None]
) -> set[int]:
    """Give each pin, by requestid, its new name; return the exit codes of the failures.

    A failure is a warning made from *failure* and the pin's requestid. The
    rest are still tried unless they would fail the same way.
    """

    failures = set()
    for requestid, name in names.items():
        make = _json_call("PATCH", f"{api_url}/pins/{requestid}", token, {"name": name})
        try:
            request_with_retry(make, sleep, ok=200, messages=_PRUNE_MESSAGES)
        except DeployError as exc:
            _warn(f"{failure.format(requestid)}: {exc.message}")
            failures.add(exc.exit_code)
            if exc.exit_code in _HOPELESS:
                break
    return failures


def clear_marks(
    api_url: str,
    token: str,
    policy: PrunePolicy,
    value: str | None,
    cid: str,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Remove the mark from every pin of the deployment that is live, before the name with *value* moves to *cid*.

    If *value* does not say which deployment that is, every mark goes. Nothing
    is sent when the name points nowhere or already at *cid*, because then the
    move ends no other deployment's time as the live one.

    Raises ``DeployError`` if any such mark may remain.
    """

    live = _live(value)
    if value is None or (live is not None and live == _digest(cid)):
        return
    left = MAX_CLEAR_WAIT_SECONDS

    def wait(seconds: float) -> None:
        nonlocal left
        left -= seconds
        if left < 0:
            raise DeployError("The server stayed busy; gave up so the deploy can go on.", EXIT_BUSY)
        sleep(seconds)

    names = {
        pin.requestid: _LABEL.sub("", pin.name)
        for pin in _list_pins(pins_url(api_url), token, policy.prefix, wait)
        if pin.name is not None
        and pin.name.startswith(policy.prefix)
        and _LABEL.search(pin.name)
        and (live is None or _digest(pin.cid) == live)
    }
    if _rename_each(api_url, token, names, "could not remove the superseded time of pin {}", wait):
        raise DeployError("A pin that may be live still has a superseded time.", EXIT_SERVER)


def _warn(text: str) -> None:
    print(f"minpin-deploy: warning: {text}", file=sys.stderr)


def prune(
    api_url: str,
    token: str,
    policy: PrunePolicy,
    pin_id: object,
    cid: str,
    repoint: Repoint,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Mark the deployments superseded by pin *pin_id* of *cid*, delete those due, and return how many pins went.

    Nothing is due when the marks were not cleared before the move.

    Raises ``DeployError`` when what to do cannot be settled, having changed
    nothing. A rename or delete that fails is a warning, and the rest are still
    tried unless they would fail the same way.
    """

    if not isinstance(pin_id, str):
        raise DeployError("The pinning API did not say which pin it made.", EXIT_SERVER)
    url, root = pins_url(api_url), _digest(cid)
    pins = _list_pins(url, token, policy.prefix, sleep)
    now = _find_new(pins, pin_id, root)
    when = _repointed_at(repoint, now)
    to_mark, doomed = _plan(_superseded(pins, policy.prefix, root), policy, now, repoint.previous)
    marks = {pin.requestid: name for pin in to_mark if (name := _marked_name(pin, when)) is not None}
    # Marks go first: a deletion must never use up the chance to write one.
    failures = _rename_each(api_url, token, marks, "could not mark pin {} superseded", sleep)
    if failures & _HOPELESS or not repoint.cleared:
        return 0
    deleted = 0
    for pin in doomed:
        make = _json_call("DELETE", f"{url}/{pin.requestid}", token)
        try:
            # 404: something else deleted it first.
            response = request_with_retry(make, sleep, ok=202, messages=_PRUNE_MESSAGES, accept={404})
        except DeployError as exc:
            _warn(f"could not delete pin {pin.requestid}: {exc.message}")
            if exc.exit_code in _HOPELESS:
                break
            continue
        deleted += response.status == 202
    return deleted
