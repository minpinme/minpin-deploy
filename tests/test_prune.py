"""Pruning: which pins are marked and deleted, which never are, and that no failure in it fails a deploy.

Every "is kept" test also lists a pin that may go, so a prune that did
nothing at all cannot pass it.
"""

import base64
import hashlib
import json
import urllib.parse
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest

from conftest import ROOT_CID, VERSIONS, Fake, Recorded, happy_upload
from minpin_deploy import cli, prune
from minpin_deploy.errors import EXIT_REJECTED, EXIT_USAGE, DeployError
from minpin_deploy.prune import UNREADABLE, PrunePolicy, Repoint, _digest, _timestamp, pins_url

NAME = "k51qzi5uqu5dlvj2baxnqndepeb86cbk3ng7n3i46uzyxzyqj2xjonzllnv0v8"
TOKEN = "s3cret-token-value"
NOW = datetime(2026, 12, 20, 12, 0, 0, 123456, tzinfo=timezone.utc)
POLICY = PrunePolicy("www-")
Answer = tuple[int, dict[str, str], bytes]
GONE: Answer = (202, {}, b"")
RENAMED: Answer = (200, {}, b"{}")
#: The answer to the repoint, 90 seconds after the new pin was made; marks are a second past it.
MOVED = {"Date": format_datetime(NOW + timedelta(seconds=90), usegmt=True)}
MARK = " (superseded 2026-12-20T12:01:31Z)"


def _multihash(label: str) -> bytes:
    return b"\x12\x20" + hashlib.sha256(label.encode()).digest()


def cid_v1(label: str, head: bytes = b"\x01\x70") -> str:
    return "b" + base64.b32encode(head + _multihash(label)).decode().rstrip("=").lower()


def cid_v0(label: str) -> str:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number, text = int.from_bytes(_multihash(label), "big"), ""
    while number:
        number, digit = divmod(number, 58)
        text = alphabet[digit] + text
    return text


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


def marked(hours: float, name: str = "www-v1") -> str:
    return f"{name} (superseded {NOW - timedelta(hours=hours):%Y-%m-%dT%H:%M:%SZ})"


def listed(
    requestid: str, cid: str, created: object, name: object = "www-v1", status: str = "pinned"
) -> dict[str, object]:
    return {
        "requestid": requestid,
        "status": status,
        "created": created,
        "pin": {"cid": cid, "name": name},
        "delegates": ["/ip4/203.0.113.1/tcp/4001/p2p/QmServicePeerId"],
    }


NEW = listed("new", ROOT_CID, ago(0))
#: The deployment that was live until the new one: marked, and never deleted.
PREVIOUS = listed("previous", cid_v1("previous"), ago(240))
#: Marked 240 hours ago, outside the kept count: the pin that may go.
OLD = listed("old", cid_v1("old"), ago(480), marked(240))
OLDER = listed("older", cid_v1("older"), ago(720), marked(480))
WAS_LIVE = f"/ipfs/{cid_v1('previous')}"


def page(*pins: dict[str, object], count: object = None) -> Answer:
    return 200, {}, json.dumps({"count": len(pins) if count is None else count, "results": pins}).encode()


def deletes(server: Fake) -> list[str]:
    return [seen.path for seen in server.seen if seen.method == "DELETE"]


def renames(server: Fake) -> dict[str, str]:
    """The new names sent, by requestid."""
    return {
        seen.path.removeprefix("/api/v1/pins/"): json.loads(seen.body)["name"]
        for seen in server.seen
        if seen.method == "PATCH"
    }


def rename_all(seen: Recorded) -> Answer | None:
    return RENAMED if seen.method == "PATCH" else None


def run(
    server: Fake,
    *script: Answer | None,
    policy: PrunePolicy = POLICY,
    pin_id: object = "new",
    previous: str | None = WAS_LIVE,
    headers: Mapping[str, str] = MOVED,
    root: str = ROOT_CID,
    cleared: bool = True,
) -> int:
    """Prune once; renames succeed unless the test set ``server.live`` itself."""
    server.script += script
    server.live = server.live or rename_all
    repoint = Repoint(previous, dict(headers), cleared)
    return prune.prune(server.url, TOKEN, policy, pin_id, root, repoint, sleep=lambda _: None)


def refuses(
    server: Fake, *script: Answer, match: str, pin_id: object = "new", headers: Mapping[str, str] = MOVED
) -> list[str]:
    """Run a prune that must raise; return the renames and deletes it sent, which must be none."""
    with pytest.raises(DeployError, match=match):
        run(server, *script, GONE, GONE, GONE, pin_id=pin_id, headers=headers)
    return [seen.path for seen in server.seen if seen.method != "GET"]


def scripted_renames(server: Fake) -> None:
    """Let the script answer renames too."""
    server.live = lambda seen: None


# What is asked


def test_the_list_request_names_every_status_and_carries_the_token(server: Fake) -> None:
    assert run(server, page(NEW)) == 0
    (seen,) = server.seen
    path, _, query = seen.path.partition("?")
    assert (seen.method, path) == ("GET", "/pins")
    assert urllib.parse.parse_qs(query) == {
        "name": ["www-"],
        "match": ["partial"],
        "status": ["queued,pinning,pinned,failed"],
        "limit": ["1000"],
    }
    assert seen.headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("api_url", "expected"),
    [
        ("https://pinning.minpin.me/api/v1", "https://pinning.minpin.me/pins"),
        ("http://localhost:8080/api/v1", "http://localhost:8080/pins"),
        ("https://example.com/pinning/api/v1", "https://example.com/pinning/pins"),
        ("https://pinning.minpin.me/api/v2", "https://pinning.minpin.me/pins"),
        ("https://pinning.minpin.me/api/v2/", "https://pinning.minpin.me/pins"),
        ("https://example.com/pinning/api/v1/", "https://example.com/pinning/pins"),
        ("https://example.com/pinning/api/v2", "https://example.com/pinning/pins"),
        ("https://example.com/pinning/api/v2/", "https://example.com/pinning/pins"),
        ("https://example.com/pinning/api/v3", "https://example.com/pins"),
        ("https://example.com/custom", "https://example.com/pins"),
        ("https://example.com", "https://example.com/pins"),
    ],
)
def test_the_pins_url_stays_on_the_api_host(api_url: str, expected: str) -> None:
    assert pins_url(api_url) == expected


def test_a_redirect_is_refused_and_never_followed(server: Fake) -> None:
    assert refuses(server, (302, {"Location": f"{server.url}/elsewhere"}, b""), match="HTTP 302") == []
    assert len(server.seen) == 1


# What is deleted, and what never is


def test_superseded_deployments_past_the_kept_one_go_oldest_first(server: Fake) -> None:
    assert run(server, page(NEW, PREVIOUS, OLD, OLDER), GONE, GONE) == 2
    assert deletes(server) == ["/pins/older", "/pins/old"]


@pytest.mark.parametrize("name", [None, 7, "", "my-www-backup", "WWW-v1", "ww"])
def test_a_pin_not_named_with_the_prefix_is_kept(server: Fake, name: object) -> None:
    other = listed("other", cid_v1("other"), ago(600), name=marked(300, name) if isinstance(name, str) else name)
    assert run(server, page(NEW, PREVIOUS, OLD, other), GONE, GONE) == 1
    assert deletes(server) == ["/pins/old"]
    assert set(renames(server)) == {"previous"}


def test_a_pin_with_no_name_field_is_kept_and_takes_no_place(server: Fake) -> None:
    unnamed = listed("unnamed", cid_v1("unnamed"), ago(100))
    unnamed["pin"] = {"cid": cid_v1("unnamed")}
    assert run(server, page(NEW, unnamed, PREVIOUS, OLD), GONE, GONE) == 1
    assert deletes(server) == ["/pins/old"]
    assert set(renames(server)) == {"previous"}


@pytest.mark.parametrize("spelling", [cid_v1("site"), cid_v0("site"), cid_v1("site").upper()])
@pytest.mark.parametrize("name", ["www-v0", marked(500)])
def test_other_pins_of_the_new_root_are_kept_in_any_spelling(server: Fake, spelling: str, name: str) -> None:
    pins = page(listed("new", cid_v1("site"), ago(0)), PREVIOUS, OLD, listed("same", spelling, ago(600), name))
    assert run(server, pins, GONE, GONE, policy=PrunePolicy("www-", 0, 0), root=cid_v0("site")) == 1
    assert deletes(server) == ["/pins/old"]
    assert set(renames(server)) == {"previous"}


@pytest.mark.parametrize(
    "cid",
    [
        "zdj7WbTaiJT1fgatdet9Ei9iDB5hdCxkbVyhyh8YTUnXMiwYi",
        "b!!!",
        "",
        "Qm" + "0" * 44,
        "Qmshort",
        cid_v1("raw", b"\x01\x55"),
        # dag-pb, but with a BLAKE3 multihash of the same length.
        "b" + base64.b32encode(b"\x01\x70\x1e\x20" + bytes(32)).decode().rstrip("=").lower(),
        cid_v1("old")[:-8],
    ],
)
def test_a_pin_whose_cid_cannot_be_compared_is_kept(server: Fake, cid: str) -> None:
    assert _digest(cid) is None
    odd = listed("odd", cid, ago(600), marked(300))
    assert run(server, page(NEW, PREVIOUS, OLD, odd), GONE, GONE) == 1
    assert deletes(server) == ["/pins/old"]
    assert set(renames(server)) == {"previous"}


@pytest.mark.parametrize(
    ("keep", "gone"), [(0, ["older", "old"]), (1, ["older", "old"]), (2, ["older"]), (3, []), (9, [])]
)
def test_the_previous_deployment_takes_the_first_kept_place(server: Fake, keep: int, gone: list[str]) -> None:
    policy = PrunePolicy("www-", keep, 0)
    assert run(server, page(NEW, PREVIOUS, OLD, OLDER), GONE, GONE, policy=policy) == len(gone)
    assert deletes(server) == [f"/pins/{name}" for name in gone]


def test_kept_places_go_by_mark_not_by_creation(server: Fake) -> None:
    """A name moved back to an old pin makes that one the later to stop being live."""
    returned = listed("returned", cid_v1("returned"), ago(900), marked(100))
    assert run(server, page(NEW, PREVIOUS, OLD, returned), GONE, GONE, policy=PrunePolicy("www-", 2)) == 1
    assert deletes(server) == ["/pins/old"]


def test_deployments_with_equal_marks_are_kept_together(server: Fake) -> None:
    ties = [listed(f"tie{label}", cid_v1(label), ago(300), marked(100)) for label in "abc"]
    assert run(server, page(NEW, PREVIOUS, *ties, OLD), GONE, GONE, GONE, policy=PrunePolicy("www-", 2, 0)) == 1
    assert deletes(server) == ["/pins/old"]


def test_an_unmarked_deployment_is_marked_and_kept_whatever_the_settings(server: Fake) -> None:
    """The first run on an account deletes nothing."""
    pins = [listed(f"pin{hours}", cid_v1(str(hours)), ago(hours), f"www-{hours}") for hours in (500, 900)]
    assert run(server, page(NEW, PREVIOUS, *pins), GONE, GONE, policy=PrunePolicy("www-", 0, 0)) == 0
    assert deletes(server) == []
    assert renames(server) == {"previous": f"www-v1{MARK}", "pin500": f"www-500{MARK}", "pin900": f"www-900{MARK}"}


@pytest.mark.parametrize("api_version", VERSIONS)
def test_a_rename_carries_the_token_and_only_the_name(server: Fake) -> None:
    run(server, page(NEW, PREVIOUS))
    seen = server.seen[-1]
    assert (seen.method, seen.path) == ("PATCH", f"/api/{server.version}/pins/previous")
    assert json.loads(seen.body) == {"name": f"www-v1{MARK}"}
    assert seen.headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(("hours", "gone"), [(47.9, 0), (48, 1), (-5, 0)])
def test_age_counts_from_the_mark(server: Fake, hours: float, gone: int) -> None:
    # Marks hold whole seconds, so the new pin is made on one: 48 hours is then exact.
    new = listed("new", ROOT_CID, NOW.replace(microsecond=0).isoformat())
    pin = listed("pin", cid_v1("pin"), ago(900), marked(hours))
    assert run(server, page(new, PREVIOUS, pin), GONE, policy=PrunePolicy("www-", 0)) == gone


@pytest.mark.parametrize(
    "name",
    [
        "www-v1 (superseded)",
        "www-v1 (superseded yesterday)",
        "www-v1 (superseded 2026-01-01)",
        "www-v1 (superseded 2026-01-01T00:00:00)",
        "www-v1 (superseded 2026-01-01T00:00:00Z) again",
        "www-v1 (superseded 2026-01-01T00:00:00Z)\n",
        "www-v1(superseded 2026-01-01T00:00:00Z)",
    ],
)
def test_text_that_is_not_the_whole_label_is_no_mark_and_stays_in_the_name(server: Fake, name: str) -> None:
    pin = listed("pin", cid_v1("pin"), ago(900), name)
    assert run(server, page(NEW, PREVIOUS, pin), GONE, policy=PrunePolicy("www-", 0, 0)) == 0
    assert renames(server)["pin"] == name + MARK


def test_a_label_with_an_impossible_time_is_no_mark_and_is_replaced(server: Fake) -> None:
    pin = listed("pin", cid_v1("pin"), ago(900), "www-v1 (superseded 2026-13-01T00:00:00Z)")
    assert run(server, page(NEW, PREVIOUS, pin), GONE, policy=PrunePolicy("www-", 0, 0)) == 0
    assert renames(server)["pin"] == f"www-v1{MARK}"


@pytest.mark.parametrize("hours", [0, -1])
def test_a_pin_not_older_than_the_new_one_is_neither_marked_nor_deleted(server: Fake, hours: int) -> None:
    peer = listed("peer", cid_v1("peer"), ago(hours), marked(300))
    plain = listed("plain", cid_v1("plain"), ago(hours))
    policy = PrunePolicy("www-", 0, 0)
    assert run(server, page(peer, plain, NEW, PREVIOUS, OLD), GONE, GONE, policy=policy) == 1
    assert deletes(server) == ["/pins/old"]
    assert set(renames(server)) == {"previous"}


def test_a_deployment_with_an_unmarked_pin_is_kept_and_marked_whole(server: Fake) -> None:
    """Content deployed again has a new pin with no mark, so the old pin's mark no longer counts."""
    again = listed("again", cid_v1("again"), ago(100))
    before = listed("before", cid_v0("again"), ago(600), marked(300))
    assert run(server, page(NEW, PREVIOUS, OLD, again, before), GONE, GONE, policy=PrunePolicy("www-", 0, 0)) == 1
    assert deletes(server) == ["/pins/old"]
    assert renames(server) == {id_: f"www-v1{MARK}" for id_ in ("previous", "again", "before")}


@pytest.mark.parametrize(("newest", "gone"), [(47, 0), (49, 2)])
def test_a_deployment_goes_whole_and_by_its_newest_mark(server: Fake, newest: int, gone: int) -> None:
    twins = [
        listed("one", cid_v1("twin"), ago(600), marked(300)),
        listed("two", cid_v0("twin"), ago(500), marked(newest)),
    ]
    assert run(server, page(NEW, PREVIOUS, *twins), GONE, GONE) == gone
    assert sorted(deletes(server)) == ["/pins/one", "/pins/two"][:gone]


@pytest.mark.parametrize("status", ["failed", "queued", "pinning", "novel"])
def test_a_deployment_that_never_pinned_uses_no_place(server: Fake, status: str) -> None:
    broken = listed("broken", cid_v1("broken"), ago(300), marked(100), status=status)
    policy = PrunePolicy("www-", 2)
    assert run(server, page(NEW, PREVIOUS, broken, OLD, OLDER), GONE, GONE, policy=policy) == 1
    assert deletes(server) == ["/pins/older"]


def test_a_previous_deployment_that_never_pinned_uses_no_place(server: Fake) -> None:
    broken = {**PREVIOUS, "status": "failed"}
    assert run(server, page(NEW, broken, OLD, OLDER), GONE, GONE) == 1
    assert deletes(server) == ["/pins/older"]


def test_an_old_failed_pin_goes_like_any_other(server: Fake) -> None:
    broken = listed("broken", cid_v1("broken"), ago(600), marked(300), status="failed")
    assert run(server, page(NEW, PREVIOUS, broken), GONE) == 1
    assert deletes(server) == ["/pins/broken"]


# The deployment that was live until now


@pytest.mark.parametrize("spelling", [cid_v1("back"), cid_v0("back")])
@pytest.mark.parametrize("hours", [600, -1])
def test_the_previous_deployment_is_never_deleted_and_its_old_mark_is_replaced(
    server: Fake, spelling: str, hours: int
) -> None:
    back = listed("back", cid_v1("back"), ago(hours), marked(300))
    policy = PrunePolicy("www-", 0, 0)
    assert run(server, page(NEW, OLD, back), GONE, GONE, policy=policy, previous=f"/ipfs/{spelling}") == 1
    assert deletes(server) == ["/pins/old"]
    assert renames(server) == {"back": f"www-v1{MARK}"}


@pytest.mark.parametrize("value", [None, f"/ipfs/{cid_v1('elsewhere')}", f"/ipfs/{ROOT_CID}"])
def test_a_name_that_pointed_at_no_superseded_pin_protects_none(server: Fake, value: str | None) -> None:
    policy = PrunePolicy("www-", 1, 0)
    assert run(server, page(NEW, PREVIOUS, OLD, OLDER), GONE, GONE, policy=policy, previous=value) == 1
    # No previous deployment to take the kept place, so the newest mark does.
    assert deletes(server) == ["/pins/older"]
    assert set(renames(server)) == {"previous"}


@pytest.mark.parametrize("value", [f"/ipns/{NAME}", "/ipfs/zdj7x", f"/ipfs/{cid_v1('old')}/sub", UNREADABLE])
def test_a_value_that_hides_what_was_live_marks_everything_afresh_and_deletes_nothing(server: Fake, value: str) -> None:
    policy = PrunePolicy("www-", 0, 0)
    assert run(server, page(NEW, PREVIOUS, OLD), GONE, GONE, policy=policy, previous=value) == 0
    assert deletes(server) == []
    assert renames(server) == {"previous": f"www-v1{MARK}", "old": f"www-v1{MARK}"}


def test_marks_that_were_not_cleared_delete_nothing_but_are_written_afresh(server: Fake) -> None:
    policy = PrunePolicy("www-", 0, 0)
    assert run(server, page(NEW, PREVIOUS, OLD), GONE, policy=policy, cleared=False) == 0
    assert deletes(server) == []
    assert renames(server) == {"previous": f"www-v1{MARK}"}


# The marks removed before the name moves


def clear(server: Fake, *script: Answer | None, value: str | None, waits: list[float] | None = None) -> None:
    server.script += script
    server.live = server.live or rename_all
    slept = [] if waits is None else waits
    prune.clear_marks(server.url, TOKEN, POLICY, value, ROOT_CID, sleep=slept.append)


BACK = listed("back", cid_v1("back"), ago(900), marked(300, "www-back"))
IS_BACK = f"/ipfs/{cid_v1('back')}"


@pytest.mark.parametrize("value", [IS_BACK, f"/ipfs/{cid_v0('back')}"])
def test_only_the_live_deployments_marks_are_cleared_on_every_pin_of_it(server: Fake, value: str) -> None:
    twin = listed("twin", cid_v0("back"), "yesterday", marked(200, "www-twin"))
    plain = listed("plain", cid_v1("back"), ago(1))
    other = listed("other", cid_v1("back"), ago(900), marked(300, "my-www-back"))
    unnamed = listed("unnamed", cid_v1("back"), ago(900), None)
    clear(server, page(NEW, OLD, BACK, twin, plain, other, unnamed), value=value)
    assert renames(server) == {"back": "www-back", "twin": "www-twin"}


@pytest.mark.parametrize("value", [f"/ipns/{NAME}", "/ipfs/zdj7x", UNREADABLE])
def test_every_mark_is_cleared_when_the_value_hides_what_is_live(server: Fake, value: str) -> None:
    same = listed("same", ROOT_CID, ago(900), marked(300, "www-same"))
    clear(server, page(NEW, PREVIOUS, BACK, OLD, same), value=value)
    assert renames(server) == {"back": "www-back", "old": "www-v1", "same": "www-same"}


@pytest.mark.parametrize("value", [None, f"/ipfs/{ROOT_CID}"])
def test_a_name_that_serves_no_other_deployment_has_no_mark_to_clear(server: Fake, value: str | None) -> None:
    clear(server, value=value)
    assert server.seen == []


def test_labels_in_a_row_are_all_cleared(server: Fake) -> None:
    clear(server, page(NEW, listed("back", cid_v1("back"), ago(900), marked(300, marked(400)))), value=IS_BACK)
    assert renames(server) == {"back": "www-v1"}


@pytest.mark.parametrize(("answer", "tried"), [((500, {}, b""), ["back", "old"]), ((403, {}, b""), ["back"])])
def test_a_mark_that_stays_is_an_error_after_the_rest_are_tried(server: Fake, answer: Answer, tried: list[str]) -> None:
    scripted_renames(server)
    with pytest.raises(DeployError, match="still has a superseded time"):
        clear(server, page(NEW, BACK, OLD), answer, RENAMED, value=UNREADABLE)
    assert list(renames(server)) == tried


def test_all_retries_of_a_clear_share_one_limit(server: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    """The list and each rename succeed on their third try, so only the shared limit can stop them."""
    scripted_renames(server)
    busy: Answer = (429, {"Retry-After": "30"}, b"")
    waits: list[float] = []
    with pytest.raises(DeployError, match="still has a superseded time"):
        clear(server, busy, busy, page(NEW, BACK, OLD), *[busy, busy, RENAMED] * 2, value=UNREADABLE, waits=waits)
    assert waits == [30, 30, 30, 30]
    assert list(renames(server)) == ["back", "old"]
    assert "could not remove the superseded time of pin old: The server stayed busy" in capsys.readouterr().err


# The time written


@pytest.mark.parametrize(
    ("date", "written"),
    [
        ("Sun, 20 Dec 2026 12:01:30 GMT", "12:01:31"),
        ("Sun, 20 Dec 2026 13:01:30 +0100", "12:01:31"),
        # Earlier than the new pin: the two clocks differ, and the later time wins.
        ("Sun, 20 Dec 2026 11:00:00 GMT", "12:00:01"),
    ],
)
def test_the_mark_is_never_earlier_than_the_repoint(server: Fake, date: str, written: str) -> None:
    run(server, page(NEW, PREVIOUS), headers={"date": date})
    assert renames(server) == {"previous": f"www-v1 (superseded 2026-12-20T{written}Z)"}


@pytest.mark.parametrize("headers", [{}, {"Date": "soon"}, {"Date": "Sun, 20 Dec 2026 12:01:30 -0000"}])
def test_a_repoint_with_no_readable_time_changes_nothing(server: Fake, headers: dict[str, str]) -> None:
    assert refuses(server, page(NEW, PREVIOUS, OLD), match="did not say when", headers=headers) == []


# Renames that fail


def test_a_name_too_long_to_mark_is_left_alone_with_a_warning(server: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    fits = listed("fits", cid_v1("fits"), ago(600), "www-".ljust(255 - len(MARK), "é"))
    long = listed("long", cid_v1("long"), ago(600), "www-".ljust(256 - len(MARK), "é"))
    assert run(server, page(NEW, PREVIOUS, long, fits, OLD), GONE, GONE, policy=PrunePolicy("www-", 0, 0)) == 1
    assert set(renames(server)) == {"previous", "fits"}
    assert len(renames(server)["fits"]) == 255
    assert "warning: the name of pin long is too long" in capsys.readouterr().err


def test_one_failed_rename_does_not_stop_the_rest(server: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    scripted_renames(server)
    other = listed("other", cid_v1("other"), ago(600))
    assert run(server, page(NEW, PREVIOUS, other, OLD), (404, {}, b""), RENAMED, GONE) == 1
    assert list(renames(server)) == ["previous", "other"]
    assert "warning: could not mark pin previous superseded" in capsys.readouterr().err


@pytest.mark.parametrize("answer", [(401, {}, b""), (403, {}, b""), None])
def test_a_rename_failure_the_rest_would_meet_stops_renames_and_deletes(server: Fake, answer: Answer | None) -> None:
    scripted_renames(server)
    other = listed("other", cid_v1("other"), ago(600))
    assert run(server, page(NEW, PREVIOUS, other, OLD), answer, RENAMED, GONE) == 0
    assert list(renames(server)) == ["previous"]
    assert deletes(server) == []


# Lists that are not safe to act on


@pytest.mark.parametrize("created", [None, 5, "", "yesterday", "2026-12-01T00:00:00", "2026-13-01T00:00:00Z"])
def test_an_unreadable_creation_time_deletes_nothing(server: Fake, created: object) -> None:
    odd = listed("odd", cid_v1("odd"), created)
    assert refuses(server, page(NEW, PREVIOUS, OLD, odd), match="creation time") == []


def test_an_unreadable_time_on_a_pin_outside_the_prefix_does_not_matter(server: Fake) -> None:
    other = listed("other", cid_v1("other"), "yesterday", name="my-www-backup")
    assert run(server, page(NEW, PREVIOUS, OLD, other), GONE) == 1


@pytest.mark.parametrize(
    "new",
    [
        listed("stranger", ROOT_CID, ago(0)),
        listed("new", cid_v1("different"), ago(0)),
        listed("new", "zdj7unreadable", ago(0)),
        listed("new", ROOT_CID, "yesterday"),
    ],
)
def test_a_new_pin_that_cannot_be_matched_deletes_nothing(server: Fake, new: dict[str, object]) -> None:
    assert refuses(server, page(new, PREVIOUS, OLD), match="could not be matched") == []


def test_a_new_root_that_cannot_be_compared_deletes_nothing(server: Fake) -> None:
    with pytest.raises(DeployError, match="could not be matched"):
        run(server, page(listed("new", "zdj7x", ago(0)), PREVIOUS, OLD), GONE, root="zdj7x")
    assert [seen.method for seen in server.seen] == ["GET"]


@pytest.mark.parametrize("name", [None, "other", "my-www-v2"])
def test_a_new_pin_listed_without_the_prefix_is_still_matched(server: Fake, name: object) -> None:
    assert run(server, page(listed("new", ROOT_CID, ago(0), name), PREVIOUS, OLD), GONE) == 1
    assert deletes(server) == ["/pins/old"]


def test_an_upload_that_names_no_pin_sends_nothing(server: Fake) -> None:
    assert refuses(server, match="did not say which pin", pin_id=None) == []
    assert server.seen == []


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b"{}",
        b'{"count": 1}',
        b'{"count": true, "results": []}',
        b'{"count": "1", "results": []}',
        b'{"count": 1, "results": [7]}',
        b'{"count": 1, "results": [{"requestid": "a"}]}',
        b'{"count": 1, "results": [{"requestid": "a", "pin": {}}]}',
        b'{"count": 1, "results": [{"requestid": 1, "pin": {"cid": "b"}}]}',
        b'{"count": 1, "results": [{"requestid": "..", "pin": {"cid": "b"}}]}',
        b'{"count": 1, "results": [{"requestid": "", "pin": {"cid": "b"}}]}',
        # Otherwise whole and due, so only its requestid keeps it from being used.
        page(NEW, PREVIOUS, OLD, {**OLDER, "requestid": "a/../b"})[2],
        page(NEW, {**PREVIOUS, "requestid": "a/../b"}, OLD)[2],
    ],
)
def test_a_malformed_list_deletes_nothing(server: Fake, body: bytes) -> None:
    assert refuses(server, (200, {}, body), match="cannot read|not JSON") == []


# Paging


def test_every_page_is_read_and_pins_sharing_the_boundary_time_are_not_lost(server: Fake) -> None:
    tied = listed("tied", cid_v1("tied"), OLD["created"], marked(300))
    pages = [page(NEW, PREVIOUS, count=4), page(PREVIOUS, OLD, count=3), page(OLD, tied, count=2)]
    assert run(server, *pages, GONE, GONE) == 2
    assert sorted(deletes(server)) == ["/pins/old", "/pins/tied"]
    queries = [urllib.parse.parse_qs(seen.path.partition("?")[2]) for seen in server.seen[:3]]
    # `before` is strict, so it is one microsecond past the oldest time seen.
    assert [query.get("before") for query in queries] == [
        None,
        ["2026-12-10T12:00:00.123457+00:00"],
        ["2026-11-30T12:00:00.123457+00:00"],
    ]


@pytest.mark.parametrize(
    "pages",
    [
        [page(NEW, PREVIOUS, OLD, count=9), page(NEW, PREVIOUS, OLD, count=9)],
        [page(NEW, PREVIOUS, OLD, count=9), page(count=6)],
        [page(count=2)],
        # The last page looks final, but fewer pins were seen than the first promised.
        [page(NEW, PREVIOUS, OLD, count=9), page(OLD)],
        [page(NEW, PREVIOUS, OLD, listed("odd", cid_v1("odd"), "yesterday"), count=9)],
    ],
)
def test_a_list_that_cannot_be_read_to_its_end_deletes_nothing(server: Fake, pages: list[Answer]) -> None:
    assert refuses(server, *pages, match="to its end") == []
    assert len(server.seen) == len(pages)


def test_a_failed_second_page_deletes_nothing(server: Fake) -> None:
    assert refuses(server, page(NEW, PREVIOUS, OLD, count=9), (500, {}, b""), match="HTTP 500") == []


# Deletes that fail


def test_one_failed_delete_does_not_stop_the_rest(server: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(server, page(NEW, PREVIOUS, OLD, OLDER), (500, {}, b""), GONE) == 1
    assert deletes(server) == ["/pins/older", "/pins/old"]
    assert "warning: could not delete pin older" in capsys.readouterr().err


def test_a_pin_already_gone_is_neither_counted_nor_warned_about(
    server: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(server, page(NEW, PREVIOUS, OLD, OLDER), (404, {}, b""), GONE) == 1
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(("status", "tries"), [(401, 1), (403, 1), (429, 4)])
def test_a_failure_every_delete_would_meet_stops_the_rest(server: Fake, status: int, tries: int) -> None:
    refusals: list[Answer] = [(status, {}, b"")] * tries
    assert run(server, page(NEW, PREVIOUS, OLD, OLDER), *refusals, GONE) == 0
    assert deletes(server) == ["/pins/older"] * tries


def test_a_dropped_connection_on_one_delete_stops_the_rest(server: Fake) -> None:
    assert run(server, page(NEW, PREVIOUS, OLD, OLDER), None, GONE) == 0
    assert deletes(server) == ["/pins/older"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2020-07-27T17:32:28.276Z", datetime(2020, 7, 27, 17, 32, 28, 276000, timezone.utc)),
        ("2020-07-27T17:32:28z", datetime(2020, 7, 27, 17, 32, 28, 0, timezone.utc)),
        ("2020-07-27T19:32:28.1234567+02:00", datetime(2020, 7, 27, 17, 32, 28, 123456, timezone.utc)),
        ("0001-01-01T00:00:00+02:00", None),
    ],
)
def test_timestamp_forms(text: str, expected: datetime | None) -> None:
    assert _timestamp(text) == expected


# Through the command line


@pytest.fixture
def argv(tmp_path: Path, fake_ipfs: Path, server: Fake, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("hi")
    monkeypatch.setenv("MINPIN_TOKEN", TOKEN)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    server.live = rename_all
    return [str(site), "--api-url", server.url, "--ipfs-bin", str(fake_ipfs)]


#: Marked, but not long enough ago for the default age, nor past two kept places.
FRESH = listed("fresh", cid_v1("fresh"), ago(300), marked(1))
ON = ["--ipns-name", NAME, "--name", "www-v2", "--prune-prefix", "www-"]
UPLOADED = happy_upload(size=1000, chunk_size=600, root_cid=ROOT_CID, pin_id="new")
NAMED: Answer = (200, {}, json.dumps({"name": NAME, "value": WAS_LIVE}).encode())
#: The list read before the name moves, with no mark to clear.
BEFORE = page(NEW, PREVIOUS, OLD)
REPOINTED: Answer = (200, MOVED, b"{}")


@pytest.mark.parametrize("api_version", VERSIONS)
def test_a_deploy_prunes_last_and_reports_the_count(
    argv: list[str], server: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    server.script += [*UPLOADED, NAMED, BEFORE, REPOINTED, page(NEW, PREVIOUS, OLD), GONE]
    assert cli.main([*argv, *ON]) == 0
    assert [seen.method for seen in server.seen[-6:]] == ["GET", "GET", "PUT", "GET", "PATCH", "DELETE"]
    names = f"/api/{server.version}/names/{NAME}"
    assert [server.seen[index].path for index in (-6, -4)] == [names, f"{names}/value"]
    assert deletes(server) == ["/pins/old"]
    out, err = capsys.readouterr()
    assert out.endswith("\npruned: 1\n")
    assert err == ""


@pytest.mark.parametrize(
    "answer",
    [(500, {}, b""), (404, {}, b""), (200, {}, b"nonsense"), (200, {}, b"{}"), (200, {}, b'{"value": 7}'), None],
)
def test_an_unreadable_name_clears_every_mark_deletes_nothing_and_the_deploy_goes_ahead(
    argv: list[str], server: Fake, capsys: pytest.CaptureFixture[str], answer: Answer | None
) -> None:
    unmarked = listed("old", cid_v1("old"), ago(480))
    server.script += [*UPLOADED, answer, BEFORE, REPOINTED, page(NEW, PREVIOUS, unmarked), GONE]
    assert cli.main([*argv, *ON]) == 0
    methods = ["GET", "GET", "PATCH", "PUT", "GET", "PATCH", "PATCH"]
    assert [seen.method for seen in server.seen[len(UPLOADED) :]] == methods
    assert json.loads(server.seen[-5].body) == {"name": "www-v1"}
    assert renames(server) == {"previous": f"www-v1{MARK}", "old": f"www-v1{MARK}"}
    out, err = capsys.readouterr()
    assert "nothing will be deleted: could not read the IPNS name" in err
    assert out.endswith("\npruned: 0\n")


def test_an_unforeseen_clearing_error_still_deploys_and_deletes_nothing(
    argv: list[str], server: Fake, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("surprise")

    monkeypatch.setattr(cli, "clear_marks", broken)
    server.script += [*UPLOADED, NAMED, REPOINTED, page(NEW, PREVIOUS, OLD), GONE]
    assert cli.main([*argv, *ON]) == 0
    assert deletes(server) == []
    assert "nothing will be deleted: could not remove old superseded times: surprise" in capsys.readouterr().err


def test_a_name_with_no_record_yet_is_read_as_pointing_nowhere(argv: list[str], server: Fake) -> None:
    server.script += [*UPLOADED, (200, {}, b'{"value": null}'), REPOINTED, page(NEW, PREVIOUS, OLD), GONE]
    assert cli.main([*argv, *ON, "--prune-keep", "0"]) == 0
    assert deletes(server) == ["/pins/old"]


def test_a_failed_rename_warns_and_the_deploy_still_succeeds(
    argv: list[str], server: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    scripted_renames(server)
    server.script += [*UPLOADED, NAMED, BEFORE, REPOINTED, page(NEW, PREVIOUS), (500, {}, b"")]
    assert cli.main([*argv, *ON]) == 0
    assert "warning: could not mark pin previous superseded" in capsys.readouterr().err


def test_the_keep_and_age_options_reach_the_policy(argv: list[str], server: Fake) -> None:
    server.script += [*UPLOADED, NAMED, BEFORE, REPOINTED, page(NEW, PREVIOUS, FRESH, OLD), GONE, GONE]
    assert cli.main([*argv, *ON, "--prune-keep", "0", "--prune-min-age-hours", "0"]) == 0
    assert deletes(server) == ["/pins/old", "/pins/fresh"]


@pytest.mark.parametrize(
    ("extra", "warned"),
    [
        ([], False),
        (["--prune-prefix", ""], False),
        (["--prune-prefix", "  "], False),
        (["--prune-keep", "0"], True),
        (["--prune-prefix", " ", "--prune-min-age-hours", "0"], True),
    ],
)
def test_no_prefix_sends_nothing_more(
    argv: list[str], server: Fake, capsys: pytest.CaptureFixture[str], extra: list[str], warned: bool
) -> None:
    server.script += [*UPLOADED, REPOINTED, page(NEW, PREVIOUS, OLD), GONE]
    assert cli.main([*argv, "--ipns-name", NAME, "--name", "www-v2", *extra]) == 0
    assert len(server.seen) == len(UPLOADED) + 1
    out, err = capsys.readouterr()
    assert "pruned" not in out
    assert ("nothing will be pruned" in err) is warned


def test_a_failed_name_update_prunes_nothing(argv: list[str], server: Fake) -> None:
    server.script += [*UPLOADED, NAMED, BEFORE, (404, {}, b"{}"), page(NEW, PREVIOUS, OLD), GONE]
    assert cli.main([*argv, *ON]) == EXIT_REJECTED
    assert len(server.seen) == len(UPLOADED) + 3


@pytest.mark.parametrize("answer", [(500, {}, b""), (200, {}, b"nonsense"), None])
def test_a_failed_list_warns_and_the_deploy_still_succeeds(
    argv: list[str], server: Fake, tmp_path: Path, capsys: pytest.CaptureFixture[str], answer: Answer | None
) -> None:
    """``None`` scripts no answer: the server drops the connection."""
    server.script += [*UPLOADED, NAMED, BEFORE, REPOINTED, *([answer] if answer else [])]
    assert cli.main([*argv, *ON]) == 0
    out, err = capsys.readouterr()
    assert "warning: deployed, but pruning stopped" in err
    assert "pruned:" not in out
    assert f"cid={ROOT_CID}\n" in (tmp_path / "outputs").read_text()
    assert deletes(server) == []
    assert TOKEN not in out + err


def test_an_unforeseen_prune_error_still_exits_zero_with_the_outputs_written(
    argv: list[str], server: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    written: list[str] = []

    def broken(*args: object) -> int:
        written.append((tmp_path / "outputs").read_text())
        raise RuntimeError("surprise")

    monkeypatch.setattr(cli, "prune", broken)
    server.script += [*UPLOADED, NAMED, BEFORE, REPOINTED]
    assert cli.main([*argv, *ON]) == 0
    assert "pruning stopped: surprise" in capsys.readouterr().err
    assert f"cid={ROOT_CID}\n" in written[0]


def test_a_failed_delete_warns_and_the_deploy_still_succeeds(
    argv: list[str], server: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    server.script += [*UPLOADED, NAMED, BEFORE, REPOINTED, page(NEW, PREVIOUS, OLD), (500, {}, b"")]
    assert cli.main([*argv, *ON]) == 0
    out, err = capsys.readouterr()
    assert "warning: could not delete pin old" in err
    assert out.endswith("\npruned: 0\n")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--ipns-name", NAME, "--prune-prefix", "www-"], "--name that starts with it"),
        (["--ipns-name", NAME, "--name", "site-1", "--prune-prefix", "www-"], "--name that starts with it"),
        (["--name", "www-v2", "--prune-prefix", "www-"], "needs --ipns-name"),
        (["--name", "www-v2", "--ipns-name", "", "--prune-prefix", "www-"], "needs --ipns-name"),
    ],
)
def test_unsafe_settings_are_refused_before_the_build(
    argv: list[str], server: Fake, tmp_path: Path, capsys: pytest.CaptureFixture[str], options: list[str], message: str
) -> None:
    assert cli.main([*argv, *options]) == EXIT_USAGE
    assert message in capsys.readouterr().err
    assert not (tmp_path / "fake.log").exists()
    assert server.seen == []


@pytest.mark.parametrize("option", ["--prune-keep", "--prune-min-age-hours"])
@pytest.mark.parametrize("value", ["-1", "two", "1.5", "", " ", "²", "1" * 10])
def test_a_bad_number_is_refused_before_the_build(
    argv: list[str], server: Fake, tmp_path: Path, capsys: pytest.CaptureFixture[str], option: str, value: str
) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main([*argv, *ON, f"{option}={value}"])
    assert raised.value.code == EXIT_USAGE
    assert "not a whole number" in capsys.readouterr().err
    assert not (tmp_path / "fake.log").exists()
    assert server.seen == []


# Whole histories, each run a deploy through the command line


class Site:
    """An account and its IPNS name, answering every request a deploy makes from its own state."""

    def __init__(self, argv: list[str], server: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
        self.argv, self.server, self.monkeypatch = argv, server, monkeypatch
        self.value: str | None = None
        self.pins: dict[str, dict[str, object]] = {}
        self.now = NOW
        self.trouble: tuple[str, ...] = ()
        self.moved = False
        server.live = self.answer

    def answer(self, seen: Recorded) -> Answer | None:
        path, _, _ = seen.path.partition("?")
        last = path.rpartition("/")[2]
        if path.startswith("/api/v1/uploads"):
            return None
        if path == f"/api/v1/names/{NAME}":
            return (500, {}, b"") if "read" in self.trouble else (200, {}, json.dumps({"value": self.value}).encode())
        if seen.method == "PUT":
            if "repoint" in self.trouble:
                return 500, {}, b""
            self.moved = True
            self.value = json.loads(seen.body)["value"]
            if "lost" in self.trouble:
                return 502, {}, b""
            return 200, {"Date": format_datetime(self.now, usegmt=True)}, b"{}"
        if not self.moved and {"PATCH": "clear", "GET": "list"}.get(seen.method) in self.trouble:
            return 500, {}, b""
        if seen.method == "PATCH":
            self.pins[last]["pin"] = {"cid": cid_v1(last[0]), "name": json.loads(seen.body)["name"]}
            return RENAMED
        if seen.method == "DELETE":
            del self.pins[last]
            return GONE
        return page(*self.pins.values())

    def deploy(self, label: str, hours: float, *trouble: str) -> set[str]:
        """Deploy content *label* at *hours* on the clock; return the pins left. A pin's id begins with its label.

        *trouble* names what fails: to ``read`` the name, to ``list`` or
        ``clear`` before the move, or to ``repoint``. The move happens but its
        answer is ``lost``, or the run is ``stopped`` right after it.
        """
        self.now, self.trouble, self.moved = NOW + timedelta(hours=hours), trouble, False
        requestid = f"{label}{len(self.server.seen)}"
        self.pins[requestid] = listed(requestid, cid_v1(label), self.now.isoformat(), f"www-{label}")
        self.monkeypatch.setenv("FAKE_ROOT", cid_v1(label))
        self.server.script[:] = happy_upload(size=1000, chunk_size=600, root_cid=cid_v1(label), pin_id=requestid)
        command = [*self.argv, *ON[:2], "--name", f"www-{label}", *ON[4:]]
        if "stopped" in trouble:
            with self.monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
                patched.setattr(cli, "prune", self.stop)
                cli.main(command)
        else:
            assert (cli.main(command) != 0) is bool({"repoint", "lost"} & set(trouble))
        return self.left()

    @staticmethod
    def stop(*args: object) -> int:
        raise KeyboardInterrupt

    def move_by_hand(self, label: str) -> None:
        self.value = f"/ipfs/{cid_v1(label)}"

    def left(self) -> set[str]:
        return {requestid[0] for requestid in self.pins}

    def marks(self) -> set[str]:
        """The labels of the marked pins."""
        return {requestid[0] for requestid, item in self.pins.items() if "superseded" in str(item["pin"])}


@pytest.fixture
def site(argv: list[str], server: Fake, monkeypatch: pytest.MonkeyPatch) -> Site:
    return Site(argv, server, monkeypatch)


def test_history_a_failed_repoint_long_before_the_next_deploy(site: Site) -> None:
    site.deploy("A", 0)
    site.deploy("B", 100, "repoint")
    # A was live until this deploy, 49 hours after B was pinned.
    assert site.deploy("C", 149) == {"A", "B", "C"}
    assert site.deploy("D", 149 + 47.9) == {"A", "B", "C", "D"}
    assert site.deploy("E", 149 + 48.1) == {"C", "D", "E"}


def test_history_the_name_moved_back_by_hand(site: Site) -> None:
    for hours, label in ((0, "A"), (100, "B"), (110, "C")):
        site.deploy(label, hours)
    site.move_by_hand("A")
    # A's mark is 100 hours old here, but it was live until now. B's has come due.
    assert site.deploy("D", 200) == {"A", "C", "D"}
    assert site.deploy("E", 247.9) == {"A", "C", "D", "E"}
    assert site.deploy("F", 248.1) == {"D", "E", "F"}


def test_history_a_failed_repoint_and_then_a_recent_success(site: Site) -> None:
    site.deploy("A", 0)
    site.deploy("B", 100, "repoint")
    site.deploy("C", 159)
    # B was pinned 60 hours ago, but A was live until 1 hour ago.
    assert site.deploy("E", 160) == {"A", "B", "C", "E"}
    assert site.deploy("F", 159 + 48.1) == {"C", "E", "F"}


def test_history_marked_content_deployed_again(site: Site) -> None:
    for hours, label in ((0, "A"), (10, "B"), (100, "A")):
        site.deploy(label, hours)
    assert site.deploy("C", 200) == {"A", "C"}
    assert len([pin for pin in site.pins if pin[0] == "A"]) == 2
    assert site.deploy("D", 247.9) == {"A", "C", "D"}
    assert site.deploy("E", 248.1) == {"C", "D", "E"}


def test_history_labels_never_stack(site: Site) -> None:
    for hours, label in enumerate("ABC"):
        site.deploy(label, hours)
    site.move_by_hand("A")
    site.deploy("D", 5)
    (held,) = [pin["pin"] for requestid, pin in site.pins.items() if requestid[0] == "A"]
    assert held == {"cid": cid_v1("A"), "name": "www-A (superseded 2026-12-20T17:00:01Z)"}


@pytest.fixture
def returned(site: Site) -> Site:
    """A is live again by hand after B and C, and still carries the mark it got 100 hours before."""
    for hours, label in ((0, "A"), (100, "B"), (110, "C")):
        site.deploy(label, hours)
    site.move_by_hand("A")
    assert site.marks() == {"A", "B"}
    return site


@pytest.mark.parametrize("trouble", ["lost", "stopped"])
@pytest.mark.parametrize(("label", "left"), [("D", {"A", "B", "C", "D"}), ("E", {"A", "C", "D", "E"})])
def test_history_a_run_that_ends_after_the_move_and_before_the_marks(
    returned: Site, trouble: str, label: str, left: set[str]
) -> None:
    returned.deploy("D", 200, trouble)
    assert returned.value == f"/ipfs/{cid_v1('D')}"
    assert returned.marks() == {"B"}
    # A was live until 6 minutes ago. With E, B's own mark has come due outside the kept place.
    assert returned.deploy(label, 200.1) == left
    assert "A" in returned.deploy("F", 200.1 + 47.9)
    assert "A" not in returned.deploy("G", 200.1 + 48.1)


@pytest.mark.parametrize("trouble", [("read",), ("read", "lost"), ("read", "stopped")])
def test_history_a_name_that_cannot_be_read_after_a_hand_move(returned: Site, trouble: tuple[str, ...]) -> None:
    assert returned.deploy("D", 200, *trouble) == {"A", "B", "C", "D"}
    assert returned.marks() == ({"A", "B", "C"} if trouble == ("read",) else set())
    assert returned.deploy("E", 200.1) == {"A", "B", "C", "D", "E"}
    assert returned.deploy("F", 200 + 47.9) == {"A", "B", "C", "D", "E", "F"}
    assert returned.deploy("G", 200.1 + 48.1) == {"E", "F", "G"}


@pytest.mark.parametrize("value", [f"/ipns/{NAME}", "/ipfs/zdj7x"])
def test_history_a_value_that_hides_what_is_live_and_a_lost_answer(returned: Site, value: str) -> None:
    returned.value = value
    returned.deploy("D", 200, "lost")
    assert returned.marks() == set()
    assert returned.deploy("E", 200.1) == {"A", "B", "C", "D", "E"}


@pytest.mark.parametrize("trouble", ["clear", "list"])
def test_history_a_clear_that_fails(returned: Site, capsys: pytest.CaptureFixture[str], trouble: str) -> None:
    capsys.readouterr()
    # B is due, but is kept too: this run deletes nothing.
    assert returned.deploy("D", 200, trouble) == {"A", "B", "C", "D"}
    out, err = capsys.readouterr()
    assert "warning: nothing will be deleted: could not remove old superseded times" in err
    assert out.endswith("\npruned: 0\n")
    # A was marked afresh all the same, so the next run is safe.
    assert returned.deploy("E", 200.1) == {"A", "C", "D", "E"}


def test_history_a_failed_repoint_after_a_clear(returned: Site) -> None:
    assert returned.deploy("D", 200, "repoint") == {"A", "B", "C", "D"}
    assert returned.value == f"/ipfs/{cid_v1('A')}"
    assert returned.marks() == {"B"}
    assert returned.deploy("E", 300) == {"A", "C", "D", "E"}


def test_history_the_live_content_deployed_again(returned: Site) -> None:
    """Its old pin keeps its mark, but the new pin has none, so the deployment does not count as marked."""
    assert returned.deploy("A", 200) == {"A", "B", "C"}
    assert returned.deploy("D", 300) == {"A", "D"}
    assert "A" in returned.deploy("E", 347.9)
    assert len([pin for pin in returned.pins if pin[0] == "A"]) == 2
