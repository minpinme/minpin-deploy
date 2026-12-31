import json
import socket
import threading
from pathlib import Path

import pytest

from conftest import (
    ENTRY_ID,
    ENTRY_PATH,
    ROOT_CID,
    UPLOAD_ID,
    UPLOAD_PATH,
    VERSIONS,
    Fake,
    batch,
    happy_upload,
)
from minpin_deploy import api
from minpin_deploy.errors import (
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

NAME = "k51qzi5uqu5dlvj2baxnqndepeb86cbk3ng7n3i46uzyxzyqj2xjonzllnv0v8"


def _car(tmp_path: Path) -> Path:
    path = tmp_path / "a.car"
    path.write_bytes(b"car-bytes")
    return path


def _failure(reason: str, details: str = "") -> bytes:
    return json.dumps({"error": {"reason": reason, "details": details}}).encode()


Script = list[tuple[int, dict[str, str], bytes]]


def _upload(server: Fake, path: Path, waits: list[float] | None = None) -> dict[str, object]:
    return api.upload_car(server.url, "tok", path, sleep=(waits if waits is not None else []).append)


def _calls(server: Fake) -> list[tuple[str, str]]:
    """The calls made, each under the served version's mount, spelled as ``/api/v1`` for comparison."""
    mount = f"/api/{server.version}/"
    assert all(seen.path.startswith(mount) for seen in server.seen)
    return [(seen.method, seen.path.replace(mount, "/api/v1/", 1)) for seen in server.seen]


def _chunk(index: int) -> tuple[str, str]:
    return ("PUT", f"{ENTRY_PATH}/chunks/{index}")


@pytest.mark.parametrize("api_version", VERSIONS)
def test_upload_follows_the_chunked_protocol(tmp_path: Path, server: Fake) -> None:
    server.script += happy_upload(root_cid=ROOT_CID)
    status = _upload(server, _car(tmp_path))
    assert status["state"] == "recorded"
    assert status["root_cid"] == ROOT_CID
    assert _calls(server) == [
        ("POST", "/api/v1/uploads"),
        _chunk(0),
        _chunk(1),
        _chunk(2),
        ("POST", f"{ENTRY_PATH}/complete"),
        ("POST", f"{UPLOAD_PATH}/complete"),
    ]
    create, *chunks, _, _ = server.seen
    assert json.loads(create.body) == {"kind": "car", "size": 9}
    assert create.headers["Content-Type"] == "application/json"
    assert [chunk.body for chunk in chunks] == [b"car-", b"byte", b"s"]
    assert [chunk.headers["Content-Length"] for chunk in chunks] == ["4", "4", "1"]
    for seen in server.seen:
        assert seen.headers["Authorization"] == "Bearer tok"
    assert chunks[0].headers["Content-Type"] == "application/octet-stream"


@pytest.mark.parametrize("name", ["", None])
def test_an_unset_name_leaves_the_create_body_alone(tmp_path: Path, server: Fake, name: str | None) -> None:
    server.script += happy_upload()
    extra = {} if name is None else {"name": name}
    api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None, **extra)
    assert server.seen[0].body == b'{"kind": "car", "size": 9}'


@pytest.mark.parametrize("name", ["www-v2026.12.23.2", "-leading", "n" * api.MAX_PIN_NAME_LENGTH, "caf\u00e9 site"])
def test_a_name_is_sent_in_the_create_body(tmp_path: Path, server: Fake, name: str) -> None:
    server.script += happy_upload()
    api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None, name=name)
    assert json.loads(server.seen[0].body) == {"kind": "car", "size": 9, "name": name}


@pytest.mark.parametrize("name", ["n" * 256, "a\nb", "a\tb", "a\x00b", "a\x7fb", "a\x85b"])
def test_an_unusable_name_sends_no_request(tmp_path: Path, server: Fake, name: str) -> None:
    with pytest.raises(DeployError) as refused:
        api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None, name=name)
    assert refused.value.exit_code == EXIT_USAGE
    assert server.seen == []


def test_the_pin_name_limit_is_the_apis() -> None:
    assert api.MAX_PIN_NAME_LENGTH == 255


def test_upload_polls_until_the_batch_is_recorded(tmp_path: Path, server: Fake) -> None:
    *sent, _ = happy_upload()
    server.script += [
        *sent,
        (200, {}, batch("sealed")),
        (200, {}, batch("adding")),
        (500, {}, b"{}"),
        (200, {}, batch("recorded")),
    ]
    waits: list[float] = []
    assert _upload(server, _car(tmp_path), waits)["state"] == "recorded"
    assert waits == [2.0, 4.0, 8.0]
    assert _calls(server)[-3:] == [("GET", UPLOAD_PATH)] * 3


@pytest.mark.parametrize(
    ("state", "extra", "text"),
    [
        ("failed", {"error": "Not a CARv1 file."}, "could not pin the upload. Not a CARv1 file."),
        ("failed", {"error": ""}, "could not pin the upload."),
        ("abandoned", {}, "cancelled the upload before pinning it."),
    ],
)
def test_a_batch_that_ends_unpinned_fails(
    tmp_path: Path,
    server: Fake,
    state: str,
    extra: dict[str, str],
    text: str,
) -> None:
    *sent, _ = happy_upload()
    server.script += [*sent, (200, {}, batch(state, **extra))]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_SERVER
    assert raised.value.message.endswith(text)


def test_the_wait_for_the_pin_is_bounded(tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "PIN_WAIT_SECONDS", 120)
    *sent, _ = happy_upload()
    server.script += [*sent, (200, {}, batch("sealed")), *[(200, {}, batch("adding"))] * 6]
    waits: list[float] = []
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path), waits)
    assert raised.value.exit_code == EXIT_SERVER
    assert "not pinned after about 2 minutes of polling" in raised.value.message
    assert waits == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]
    assert server.script == []


@pytest.mark.parametrize(
    ("count", "text"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (5 * 1024**2, "5.0 MiB"),
        (3 * 1024**3 // 2, "1.5 GiB"),
    ],
)
def test_binary_size(count: int, text: str) -> None:
    assert api.binary_size(count) == text


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, EXIT_REJECTED),
        (401, EXIT_AUTH),
        (403, EXIT_AUTH),
        (404, EXIT_REJECTED),
        (409, EXIT_REJECTED),
        (413, EXIT_TOO_LARGE),
        (502, EXIT_SERVER),
        (500, EXIT_SERVER),
        (507, EXIT_BUSY),
        (302, EXIT_SERVER),
    ],
)
def test_create_refusals(tmp_path: Path, server: Fake, status: int, code: int) -> None:
    server.script.append((status, {}, _failure("SOME_REASON", "more detail")))
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == code
    assert f"[HTTP {status}]" in raised.value.message
    assert "more detail" in raised.value.message
    assert "SOME_REASON" not in raised.value.message
    assert len(server.seen) == 1


def test_too_large_names_the_size_in_binary_units(tmp_path: Path, server: Fake) -> None:
    big = tmp_path / "big.car"
    big.write_bytes(b"x" * (3 * 1024 * 1024 // 2))
    server.script.append((413, {}, _failure("ERROR", "Too large to stage.")))
    with pytest.raises(DeployError) as raised:
        _upload(server, big)
    assert "a CAR file of 1.5 MiB" in raised.value.message


def test_a_server_without_chunked_uploads_says_so(tmp_path: Path, server: Fake) -> None:
    server.script.append((404, {}, _failure("ERROR", "Not found.")))
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert "chunked uploads (/uploads)" in raised.value.message


def test_unknown_status_says_so(tmp_path: Path, server: Fake) -> None:
    server.script.append((418, {}, b"not json"))
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert "Unexpected answer" in raised.value.message


@pytest.mark.parametrize("body", [b"[]", b"{}", b'{"error": 3}', b'{"error": {}}', b'{"detail": "d"}'])
def test_failure_text_ignores_other_shapes(body: bytes) -> None:
    assert api._failure_text(api.Response(400, {}, body)) == ""


def test_create_retries_429_and_503_honouring_retry_after(tmp_path: Path, server: Fake) -> None:
    server.script += [(429, {"Retry-After": "7"}, b"{}"), (503, {}, b"{}"), *happy_upload()]
    waits: list[float] = []
    _upload(server, _car(tmp_path), waits)
    assert waits == [7.0, 4.0]
    assert _calls(server)[:3] == [("POST", "/api/v1/uploads")] * 3


def test_wait_is_bounded(tmp_path: Path, server: Fake) -> None:
    server.script += [(429, {"Retry-After": "86400"}, b"{}"), *happy_upload()]
    waits: list[float] = []
    _upload(server, _car(tmp_path), waits)
    assert waits == [api.MAX_WAIT_SECONDS]


def test_a_junk_retry_after_falls_back_to_backoff() -> None:
    assert api._retry_wait(api.Response(429, {"Retry-After": "soon"}, b""), 1) == 4.0


@pytest.mark.parametrize(("status", "code"), [(429, EXIT_BUSY), (503, EXIT_BUSY)])
def test_create_retries_give_up(tmp_path: Path, server: Fake, status: int, code: int) -> None:
    server.script += [(status, {"Retry-After": "1"}, _failure("BUSY"))] * api.MAX_ATTEMPTS
    waits: list[float] = []
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path), waits)
    assert raised.value.exit_code == code
    assert len(server.seen) == api.MAX_ATTEMPTS
    assert len(waits) == api.MAX_ATTEMPTS - 1


@pytest.mark.parametrize(
    "body",
    [
        b"<html>",
        b"[1]",
        b"{}",
        json.dumps({"id": UPLOAD_ID, "chunk_size": 4, "entries": []}).encode(),
        json.dumps({"id": UPLOAD_ID, "chunk_size": 4, "entries": [{"id": ENTRY_ID}]}).encode(),
        json.dumps({"id": UPLOAD_ID, "chunk_size": 4, "entries": None}).encode(),
        json.dumps({"id": 7, "chunk_size": 4, "entries": [{"id": ENTRY_ID, "chunk_count": 3}]}).encode(),
        json.dumps({"id": UPLOAD_ID, "chunk_size": 0, "entries": [{"id": ENTRY_ID, "chunk_count": 3}]}).encode(),
        json.dumps({"id": UPLOAD_ID, "chunk_size": "4", "entries": [{"id": ENTRY_ID, "chunk_count": 3}]}).encode(),
        json.dumps({"id": UPLOAD_ID, "chunk_size": 4, "entries": [{"id": ENTRY_ID, "chunk_count": 3.0}]}).encode(),
        json.dumps({"id": UPLOAD_ID, "chunk_size": True, "entries": [{"id": ENTRY_ID, "chunk_count": 9}]}).encode(),
        json.dumps({"id": UPLOAD_ID, "chunk_size": 9, "entries": [{"id": ENTRY_ID, "chunk_count": True}]}).encode(),
        batch(chunk_size=4, size=20),
    ],
)
def test_an_unusable_plan_is_an_error(tmp_path: Path, server: Fake, body: bytes) -> None:
    server.script.append((201, {}, body))
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_SERVER
    assert {method for method, _ in _calls(server)} <= {"POST", "DELETE"}
    assert len(server.seen) <= 2


def test_ids_are_quoted_into_the_path(tmp_path: Path, server: Fake) -> None:
    plan = json.dumps({"id": "a/../b", "chunk_size": 9, "entries": [{"id": "c?d", "chunk_count": 1}]}).encode()
    server.script += [(201, {}, plan), (409, {}, _failure("ERROR")), (204, {}, b"")]
    with pytest.raises(DeployError):
        _upload(server, _car(tmp_path))
    assert _calls(server)[1:] == [
        ("PUT", "/api/v1/uploads/a%2F..%2Fb/entries/c%3Fd/chunks/0"),
        ("DELETE", "/api/v1/uploads/a%2F..%2Fb"),
    ]


def test_a_passing_chunk_failure_is_sent_again(tmp_path: Path, server: Fake) -> None:
    create, first, *rest = happy_upload()
    server.script += [create, (503, {"Retry-After": "3"}, b"{}"), (200, {}, batch()), first, *rest]
    waits: list[float] = []
    _upload(server, _car(tmp_path), waits)
    assert waits == [3.0]
    assert _calls(server)[1:4] == [_chunk(0), ("GET", UPLOAD_PATH), _chunk(0)]
    assert server.seen[3].body == b"car-"


def test_a_chunk_the_server_already_holds_is_not_sent_again(tmp_path: Path, server: Fake) -> None:
    create, _, *rest = happy_upload()
    server.script += [create, (502, {}, b"{}"), (200, {}, batch(received=[0])), *rest]
    waits: list[float] = []
    _upload(server, _car(tmp_path), waits)
    assert waits == [2.0]
    assert _calls(server)[1:4] == [_chunk(0), ("GET", UPLOAD_PATH), _chunk(1)]


@pytest.mark.parametrize(
    "status_answer",
    [
        (500, {}, b"{}"),
        (200, {}, b"{}"),
        (200, {}, json.dumps({"entries": "x"}).encode()),
        (200, {}, json.dumps({"entries": [3, {"id": "other", "received": [0]}, {"id": ENTRY_ID}]}).encode()),
    ],
)
def test_an_unhelpful_status_means_send_again(
    tmp_path: Path,
    server: Fake,
    status_answer: tuple[int, dict[str, str], bytes],
) -> None:
    create, first, *rest = happy_upload()
    server.script += [create, (429, {}, b"{}"), status_answer, first, *rest]
    _upload(server, _car(tmp_path))
    assert _calls(server)[1:4] == [_chunk(0), ("GET", UPLOAD_PATH), _chunk(0)]


def test_a_refused_status_check_stops_the_upload(tmp_path: Path, server: Fake) -> None:
    create, *_ = happy_upload()
    server.script += [create, (503, {}, b"{}"), (401, {}, _failure("UNAUTHORIZED")), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_AUTH


def test_chunk_retries_give_up_and_cancel(tmp_path: Path, server: Fake) -> None:
    create, *_ = happy_upload()
    server.script.append(create)
    for _ in range(api.CHUNK_ATTEMPTS - 1):
        server.script += [(503, {}, _failure("BUSY")), (200, {}, batch())]
    server.script += [(503, {}, _failure("BUSY")), (204, {}, b"")]
    waits: list[float] = []
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path), waits)
    assert raised.value.exit_code == EXIT_BUSY
    assert [call for call in _calls(server) if call[0] == "PUT"] == [_chunk(0)] * api.CHUNK_ATTEMPTS
    assert waits == [2.0, 4.0, 8.0, 16.0]
    assert _calls(server)[-1] == ("DELETE", UPLOAD_PATH)


@pytest.mark.parametrize(
    ("status", "code"), [(507, EXIT_BUSY), (409, EXIT_REJECTED), (410, EXIT_REJECTED), (400, EXIT_REJECTED)]
)
def test_a_final_chunk_refusal_cancels(tmp_path: Path, server: Fake, status: int, code: int) -> None:
    create, *_ = happy_upload()
    server.script += [create, (status, {}, _failure("ERROR", "why")), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == code
    assert _calls(server) == [("POST", "/api/v1/uploads"), _chunk(0), ("DELETE", UPLOAD_PATH)]


def _drop_puts(monkeypatch: pytest.MonkeyPatch, drops: int, code: int = EXIT_NETWORK) -> list[int]:
    """Make the first *drops* chunk PUTs fail without an answer."""

    real = api._send
    dropped: list[int] = []

    def send(request: api.Request) -> api.Response:
        if request.method == "PUT" and len(dropped) < drops:
            dropped.append(1)
            raise DeployError("Could not reach the pinning API: reset", code)
        return real(request)

    monkeypatch.setattr(api, "_send", send)
    return dropped


def test_a_dropped_chunk_is_sent_again(tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    _drop_puts(monkeypatch, 1)
    create, *rest = happy_upload()
    server.script += [create, (200, {}, batch()), *rest]
    waits: list[float] = []
    assert _upload(server, _car(tmp_path), waits)["state"] == "recorded"
    assert waits == [2.0]


def test_dropped_chunks_give_up(tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    _drop_puts(monkeypatch, api.CHUNK_ATTEMPTS)
    create, *_ = happy_upload()
    server.script += [create, *[(200, {}, batch())] * (api.CHUNK_ATTEMPTS - 1), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_NETWORK
    assert f"chunk 1 of 3 after {api.CHUNK_ATTEMPTS} tries" in raised.value.message


def test_a_local_failure_while_sending_is_not_retried(
    tmp_path: Path,
    server: Fake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _drop_puts(monkeypatch, 1, code=EXIT_BUILD)
    create, *_ = happy_upload()
    server.script += [create, (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_BUILD
    assert _calls(server) == [("POST", "/api/v1/uploads"), ("DELETE", UPLOAD_PATH)]


def test_a_shrinking_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(DeployError) as raised:
        list(api._chunk_body(_car(tmp_path), 4, 10))
    assert raised.value.exit_code == EXIT_BUILD


def test_a_chunk_is_read_in_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "_BLOCK_BYTES", 2)
    assert list(api._chunk_body(_car(tmp_path), 1, 5)) == [b"ar", b"-b", b"y"]


def _incomplete(missing: object) -> bytes:
    return json.dumps({"error": {"reason": "UPLOAD_INCOMPLETE", "details": "1 chunks", "missing": missing}}).encode()


@pytest.mark.parametrize("api_version", VERSIONS)
def test_chunks_the_server_reports_missing_are_resent(tmp_path: Path, server: Fake) -> None:
    create, c0, c1, c2, done, seal = happy_upload()
    missing = server.refusal("UPLOAD_INCOMPLETE", "1 chunks", missing=[1, 99])
    server.script += [create, c0, c1, c2, (409, {}, missing), c1, done, seal]
    _upload(server, _car(tmp_path))
    assert _calls(server)[4:7] == [("POST", f"{ENTRY_PATH}/complete"), _chunk(1), ("POST", f"{ENTRY_PATH}/complete")]
    assert server.seen[5].body == b"byte"


@pytest.mark.parametrize(
    "body",
    [
        _incomplete([]),
        _incomplete("1"),
        _incomplete([7]),
        b"not json",
        _failure("ERROR", "no longer accepts"),
    ],
)
def test_an_entry_complete_conflict_without_missing_chunks_fails(tmp_path: Path, server: Fake, body: bytes) -> None:
    create, c0, c1, c2, *_ = happy_upload()
    server.script += [create, c0, c1, c2, (409, {}, body), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_REJECTED
    assert _calls(server)[-1] == ("DELETE", UPLOAD_PATH)


def test_a_refused_seal_cancels(tmp_path: Path, server: Fake) -> None:
    *sent, _ = happy_upload()
    server.script += [*sent, (410, {}, _failure("ERROR", "expired")), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_REJECTED
    assert "expired" in raised.value.message
    assert _calls(server)[-1] == ("DELETE", UPLOAD_PATH)


def _drop_method(monkeypatch: pytest.MonkeyPatch, method: str, path: str, drops: int) -> list[int]:
    """Make the first *drops* requests of *method* to *path* fail without an answer."""

    real = api._send
    dropped: list[int] = []

    def send(request: api.Request) -> api.Response:
        if request.method == method and request.url.endswith(path) and len(dropped) < drops:
            dropped.append(1)
            raise DeployError("Could not reach the pinning API: reset", EXIT_NETWORK)
        return real(request)

    monkeypatch.setattr(api, "_send", send)
    return dropped


def test_a_lost_seal_answer_is_sent_again(tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    dropped = _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", 1)
    server.script += happy_upload()
    waits: list[float] = []
    assert _upload(server, _car(tmp_path), waits)["state"] == "recorded"
    assert len(dropped) == 1
    assert waits == [2.0]
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


def test_a_lost_entry_complete_answer_is_sent_again(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped = _drop_method(monkeypatch, "POST", f"{ENTRY_PATH}/complete", 1)
    server.script += happy_upload()
    assert _upload(server, _car(tmp_path))["state"] == "recorded"
    assert len(dropped) == 1


def test_a_seal_that_never_answers_is_resent_on_open_and_never_cancels(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped = _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", 99)
    *sent, _ = happy_upload()
    server.script += [*sent, (200, {}, batch("open")), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_NETWORK
    assert UPLOAD_ID in raised.value.message
    assert "not cancelled" in raised.value.message
    assert len(dropped) == 2 * api.CHUNK_ATTEMPTS
    assert _calls(server)[-1] == ("GET", UPLOAD_PATH)
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


def test_a_lost_seal_on_an_open_batch_is_sealed_again(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", api.CHUNK_ATTEMPTS)
    *sent, _ = happy_upload()
    server.script += [*sent, (200, {}, batch("open")), (200, {}, batch("sealed")), (200, {}, batch("recorded"))]
    assert _upload(server, _car(tmp_path))["state"] == "recorded"
    assert _calls(server)[-3:] == [("GET", UPLOAD_PATH), ("POST", f"{UPLOAD_PATH}/complete"), ("GET", UPLOAD_PATH)]
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


def test_a_refused_second_seal_is_reported_without_a_cancel(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", api.CHUNK_ATTEMPTS)
    *sent, _ = happy_upload()
    server.script += [*sent, (200, {}, batch("open")), (410, {}, _failure("ERROR", "expired")), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_REJECTED
    assert "expired" in raised.value.message
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


@pytest.mark.parametrize(
    "status",
    [(500, {}, b"{}"), (404, {}, b"{}"), (200, {}, b"not json"), (200, {}, batch("mystery"))],
)
def test_a_lost_seal_with_an_unknown_state_never_cancels(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch, status: tuple[int, dict[str, str], bytes]
) -> None:
    _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", 99)
    *sent, _ = happy_upload()
    server.script += [*sent, status, (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_NETWORK
    assert UPLOAD_ID in raised.value.message
    assert "check the dashboard" in raised.value.message.lower()
    assert _calls(server)[-1] == ("GET", UPLOAD_PATH)
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


def test_a_lost_seal_with_an_unreachable_status_never_cancels(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = api._send

    def send(request: api.Request) -> api.Response:
        if request.method == "GET" or (request.method == "POST" and request.url.endswith(f"{UPLOAD_PATH}/complete")):
            raise DeployError("Could not reach the pinning API: reset", EXIT_NETWORK)
        return real(request)

    monkeypatch.setattr(api, "_send", send)
    *sent, _ = happy_upload()
    server.script += [*sent, (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_NETWORK
    assert UPLOAD_ID in raised.value.message
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


def test_a_lost_seal_on_a_failed_batch_reports_the_failure(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", 99)
    *sent, _ = happy_upload()
    server.script += [*sent, (200, {}, batch("failed", error="Not a CARv1 file.")), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_SERVER
    assert raised.value.message.endswith("Not a CARv1 file.")
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


@pytest.mark.parametrize("refusal", [401, 403, 409, 410])
def test_a_seal_refused_after_a_lost_attempt_never_cancels(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch, refusal: int
) -> None:
    _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", 1)
    *sent, _ = happy_upload()
    server.script += [*sent, (refusal, {}, b"{}"), (200, {}, batch("sealed")), (200, {}, batch("recorded"))]
    assert _upload(server, _car(tmp_path))["state"] == "recorded"
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


def test_a_seal_refused_after_a_busy_answer_never_cancels(tmp_path: Path, server: Fake) -> None:
    *sent, _ = happy_upload()
    server.script += [*sent, (503, {}, b"{}"), (401, {}, b"{}"), (401, {}, b"{}"), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_NETWORK
    assert "not cancelled" in raised.value.message
    assert "MINPIN_TOKEN" in raised.value.message
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


def test_a_second_seal_refused_for_its_token_is_reported_as_unknown(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", api.CHUNK_ATTEMPTS)
    *sent, _ = happy_upload()
    server.script += [*sent, (200, {}, batch("open")), (401, {}, b"{}"), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_NETWORK
    assert "not cancelled" in raised.value.message
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


@pytest.mark.parametrize("state", ["sealed", "adding", "recorded"])
def test_a_batch_sealed_despite_a_failed_seal_is_waited_on(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    _drop_method(monkeypatch, "POST", f"{UPLOAD_PATH}/complete", 99)
    *sent, _ = happy_upload()
    server.script += [*sent, (200, {}, batch(state)), (200, {}, batch("recorded"))]
    assert _upload(server, _car(tmp_path))["state"] == "recorded"
    assert ("DELETE", UPLOAD_PATH) not in _calls(server)


def test_a_plainly_refused_seal_cancels_without_asking_the_state(tmp_path: Path, server: Fake) -> None:
    *sent, _ = happy_upload()
    server.script += [*sent, (410, {}, _failure("ERROR", "expired")), (200, {}, batch("open")), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert "expired" in raised.value.message
    assert _calls(server)[-2:] == [("POST", f"{UPLOAD_PATH}/complete"), ("DELETE", UPLOAD_PATH)]


@pytest.mark.parametrize(
    "entries",
    [None, [], [{"id": ENTRY_ID}], [{"chunk_count": 3}], "x"],
)
def test_a_plan_with_a_good_id_and_bad_entries_cancels_the_batch(tmp_path: Path, server: Fake, entries: object) -> None:
    plan = json.dumps({"id": UPLOAD_ID, "chunk_size": 4, "entries": entries}).encode()
    server.script += [(201, {}, plan), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert "cannot follow" in raised.value.message
    assert _calls(server) == [("POST", "/api/v1/uploads"), ("DELETE", UPLOAD_PATH)]


def test_a_refused_plan_cancels_the_batch_it_opened(tmp_path: Path, server: Fake) -> None:
    plan = json.dumps({"id": UPLOAD_ID, "chunk_size": 0, "entries": [{"id": ENTRY_ID, "chunk_count": 3}]}).encode()
    server.script += [(201, {}, plan), (204, {}, b"")]
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert raised.value.exit_code == EXIT_SERVER
    assert _calls(server) == [("POST", "/api/v1/uploads"), ("DELETE", UPLOAD_PATH)]


def test_a_refused_plan_without_an_id_sends_no_cancel(tmp_path: Path, server: Fake) -> None:
    server.script.append((201, {}, b"{}"))
    with pytest.raises(DeployError):
        _upload(server, _car(tmp_path))
    assert _calls(server) == [("POST", "/api/v1/uploads")]


def test_a_failed_plan_cancel_keeps_the_plan_error(
    tmp_path: Path, server: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_method(monkeypatch, "DELETE", UPLOAD_PATH, 1)
    plan = json.dumps({"id": UPLOAD_ID, "chunk_size": 0, "entries": [{"id": ENTRY_ID, "chunk_count": 3}]}).encode()
    server.script.append((201, {}, plan))
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert "cannot follow" in raised.value.message


def test_a_failed_cancel_keeps_the_first_error(tmp_path: Path, server: Fake) -> None:
    real = api._send

    def send(request: api.Request) -> api.Response:
        if request.method == "DELETE":
            raise DeployError("Could not reach the pinning API: gone", EXIT_NETWORK)
        return real(request)

    create, *_ = happy_upload()
    server.script += [create, (409, {}, _failure("ERROR", "first"))]
    api._send = send  # type: ignore[assignment]
    try:
        with pytest.raises(DeployError) as raised:
            _upload(server, _car(tmp_path))
    finally:
        api._send = real  # type: ignore[assignment]
    assert "first" in raised.value.message


def test_unreachable_server(tmp_path: Path, server: Fake) -> None:
    url = server.url.replace(server.url.split(":")[2].split("/")[0], "1")
    with pytest.raises(DeployError) as raised:
        api.upload_car(url, "tok", _car(tmp_path), sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_NETWORK


def test_redirects_are_not_followed(tmp_path: Path, server: Fake) -> None:
    server.script.append((307, {"Location": "http://127.0.0.1:1/elsewhere"}, b""))
    with pytest.raises(DeployError) as raised:
        _upload(server, _car(tmp_path))
    assert "[HTTP 307]" in raised.value.message
    assert len(server.seen) == 1


def _early_answer_server(status: int) -> tuple[socket.socket, int]:
    """A server that answers *status* as soon as it has the headers, then closes without reading the body."""

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            seen = b""
            while b"\r\n\r\n" not in seen:
                seen += conn.recv(4096)
            body = _failure("EARLY")
            conn.sendall(
                f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
            )

    threading.Thread(target=serve, daemon=True).start()
    return listener, listener.getsockname()[1]


@pytest.mark.parametrize("status", [413, 401])
def test_an_early_answer_while_sending_a_chunk_is_read(tmp_path: Path, status: int) -> None:
    size = 40_000_000
    big = tmp_path / "big.car"
    big.write_bytes(b"x" * size)
    listener, port = _early_answer_server(status)
    request = api.Request(
        "PUT", f"http://127.0.0.1:{port}/api/v1/x", {"Content-Length": str(size)}, api._chunk_body(big, 0, size)
    )
    with listener:
        response = api._send(request)
    assert response.status == status
    assert b"EARLY" in response.body


def test_a_protocol_error_is_a_network_error(tmp_path: Path) -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"garbage\r\n\r\n")

    threading.Thread(target=serve, daemon=True).start()
    with listener, pytest.raises(DeployError) as raised:
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/api/v1"
        api.upload_car(url, "tok", _car(tmp_path), sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_NETWORK


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://pinning.minpin.me/api/v1", True),
        ("https://pinning.minpin.me/api/v1/", True),
        ("http://127.0.0.1:8080/api/v1", True),
        ("http://localhost/api/v1", True),
        ("http://pinning.minpin.me/api/v1", False),
        ("ftp://pinning.minpin.me", False),
        ("https:///nohost", False),
        ("pinning.minpin.me", False),
        ("https://pinning.minpin.me:abc/api/v1", False),
        ("https://pinning.minpin.me:99999/api/v1", False),
        ("http://127.0.0.1:port/api/v1", False),
        ("https://pinning.minpin.me:8443/api/v1", True),
    ],
)
def test_api_url_check(url: str, ok: bool) -> None:
    if ok:
        assert api.check_api_url(url) == url.rstrip("/")
    else:
        with pytest.raises(DeployError) as raised:
            api.check_api_url(url)
        assert raised.value.exit_code == EXIT_USAGE


@pytest.mark.parametrize("api_version", VERSIONS)
def test_set_name_value(server: Fake) -> None:
    server.script.append((200, {}, b"{}"))
    api.set_name_value(server.url, "tok", NAME, ROOT_CID, sleep=lambda s: None)
    (seen,) = server.seen
    assert (seen.method, seen.path) == ("PUT", f"/api/{server.version}/names/{NAME}/value")
    assert json.loads(seen.body) == {"value": f"/ipfs/{ROOT_CID}"}
    assert seen.headers["Content-Type"] == "application/json"
    assert seen.headers["Authorization"] == "Bearer tok"


@pytest.mark.parametrize("name", ["", "12D3KooW", "k51/../x", "k51ABC", "/ipns/k51abc", NAME + "\n"])
def test_set_name_value_validates_the_name(server: Fake, name: str) -> None:
    with pytest.raises(DeployError) as raised:
        api.set_name_value(server.url, "tok", name, ROOT_CID, sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_USAGE
    assert server.seen == []


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (404, EXIT_REJECTED),
        (409, EXIT_REJECTED),
        (403, EXIT_AUTH),
        (400, EXIT_REJECTED),
    ],
)
def test_set_name_value_refusals(server: Fake, status: int, code: int) -> None:
    server.script.append((status, {}, _failure("NAME_DELEGATED")))
    with pytest.raises(DeployError) as raised:
        api.set_name_value(server.url, "tok", NAME, ROOT_CID, sleep=lambda s: None)
    assert raised.value.exit_code == code
    assert "NAME_DELEGATED" in raised.value.message


def test_name_refusals_do_not_use_the_upload_wording(server: Fake) -> None:
    server.script.append((400, {}, b"{}"))
    with pytest.raises(DeployError) as raised:
        api.set_name_value(server.url, "tok", NAME, ROOT_CID, sleep=lambda s: None)
    assert "CARv1" not in raised.value.message
    assert "name" in raised.value.message


@pytest.mark.parametrize("api_version", VERSIONS)
def test_a_paid_plan_refusal_is_not_a_token_problem(server: Fake) -> None:
    server.script.append((403, {}, server.refusal("PAID_PLAN_REQUIRED", "IPNS names need a paid plan")))
    with pytest.raises(DeployError) as raised:
        api.set_name_value(server.url, "tok", NAME, ROOT_CID, sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_REJECTED
    assert "paid" in raised.value.message
    assert "pinning:write" not in raised.value.message


def test_a_403_without_the_documented_shape_is_a_token_problem(server: Fake) -> None:
    server.script.append((403, {}, b"nope"))
    with pytest.raises(DeployError) as raised:
        api.set_name_value(server.url, "tok", NAME, ROOT_CID, sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_AUTH


class _Recorder:
    """Stands in for an http.client connection class and records how it was built."""

    def __init__(self, kind: str, built: list[tuple[str, tuple[object, ...], dict[str, object]]]) -> None:
        self.kind = kind
        self.built = built

    def __call__(self, *args: object, **kwargs: object) -> "_Recorder":
        self.built.append((self.kind, args, kwargs))
        return self

    def request(self, *args: object, **kwargs: object) -> None:
        raise OSError("stop here")

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://pinning.minpin.me/api/v1/x", "https"),
        ("http://127.0.0.1:8080/api/v1/x", "http"),
        ("http://localhost/api/v1/x", "http"),
        ("http://[::1]:8080/api/v1/x", "http"),
    ],
)
def test_https_is_verified_and_http_is_loopback_only(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    kind: str,
) -> None:
    built: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(api.http.client, "HTTPSConnection", _Recorder("https", built))
    monkeypatch.setattr(api.http.client, "HTTPConnection", _Recorder("http", built))
    with pytest.raises(DeployError):
        api._send(api.Request("GET", url, {}, b""))
    ((used, args, kwargs),) = built
    assert used == kind
    if kind == "https":
        # The default context verifies the certificate chain and the host name.
        assert kwargs.get("context") is None
        assert "check_hostname" not in kwargs
        assert args[0] == "pinning.minpin.me"
    else:
        assert args[0] in {"127.0.0.1", "localhost", "::1"}
    assert api.check_api_url(url.rsplit("/x", 1)[0])


def test_the_default_https_context_verifies() -> None:
    import http.client
    import ssl

    conn = http.client.HTTPSConnection("pinning.minpin.me")
    context = conn._context  # type: ignore[attr-defined]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize("api_version", VERSIONS)
@pytest.mark.parametrize("value", [None, f"/ipfs/{ROOT_CID}"])
def test_get_name_value(server: Fake, value: str | None) -> None:
    server.script.append((200, {}, json.dumps({"name": NAME, "value": value}).encode()))
    assert api.get_name_value(server.url, "tok", NAME, sleep=lambda s: None) == value
    assert [seen.path for seen in server.seen] == [f"/api/{server.version}/names/{NAME}"]


@pytest.mark.parametrize(
    ("status", "v1", "v2"),
    [
        (403, ("PAID_PLAN_REQUIRED", "Upgrade."), ("paid_plan_required", "Upgrade.")),
        (409, ("INSUFFICIENT_FUNDS", "Over."), ("insufficient_funds", "Over.")),
        (404, ("ERROR", "No such upload."), ("upload_not_found", "No such upload.")),
        (400, ("ERROR", "Bad size."), ("invalid_size", "Bad size.")),
        (401, ("UNAUTHORIZED", ""), ("unauthorized", "")),
    ],
)
def test_both_versions_give_the_same_message_and_exit_code(
    status: int, v1: tuple[str, str], v2: tuple[str, str]
) -> None:
    bodies = [_failure(*v1), json.dumps({"error": v2[0], "detail": v2[1], "status": status}).encode()]
    raised = []
    for body in bodies:
        with pytest.raises(DeployError) as error:
            api._raise_for(api.Response(status, {}, body))
        raised.append((error.value.message, error.value.exit_code))
    assert raised[0] == raised[1]
    assert (v1[1] or v1[0]) in raised[0][0]
