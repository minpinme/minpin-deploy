import json
import socket
import threading
from pathlib import Path

import pytest

from conftest import ROOT_CID, Fake, pin_status
from minpin_deploy import api
from minpin_deploy.errors import (
    EXIT_AUTH,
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


def test_upload_sends_the_documented_request(tmp_path: Path, server: Fake) -> None:
    server.script.append((202, {}, pin_status()))
    status = api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None)
    assert status["pin"]["cid"] == ROOT_CID
    (seen,) = server.seen
    assert (seen.method, seen.path) == ("POST", "/api/v1/upload")
    assert seen.headers["Authorization"] == "Bearer tok"
    assert seen.headers["Content-Type"] == "application/vnd.ipld.car"
    assert seen.headers["Content-Length"] == "9"
    assert seen.body == b"car-bytes"


@pytest.mark.parametrize(("status", "code"), [
    (400, EXIT_REJECTED), (401, EXIT_AUTH), (403, EXIT_AUTH), (409, EXIT_REJECTED), (411, EXIT_REJECTED),
    (413, EXIT_TOO_LARGE), (415, EXIT_REJECTED), (502, EXIT_SERVER), (500, EXIT_SERVER), (302, EXIT_SERVER),
])
def test_upload_maps_refusals(tmp_path: Path, server: Fake, status: int, code: int) -> None:
    server.script.append((status, {}, _failure("SOME_REASON", "more detail")))
    with pytest.raises(DeployError) as raised:
        api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None)
    assert raised.value.exit_code == code
    assert f"[HTTP {status}]" in raised.value.message
    assert "SOME_REASON more detail" in raised.value.message
    assert len(server.seen) == 1


def test_unknown_status_says_so(tmp_path: Path, server: Fake) -> None:
    server.script.append((418, {}, b"not json"))
    with pytest.raises(DeployError) as raised:
        api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None)
    assert "Unexpected answer" in raised.value.message


@pytest.mark.parametrize("body", [b"[]", b'{"error": 3}', b'{"error": {}}'])
def test_failure_text_ignores_other_shapes(body: bytes) -> None:
    assert api._failure_text(api.Response(400, {}, body)) == ""


def test_429_retries_honouring_retry_after(tmp_path: Path, server: Fake) -> None:
    server.script += [(429, {"Retry-After": "7"}, b"{}"), (503, {}, b"{}"), (202, {}, pin_status())]
    waits: list[float] = []
    status = api.upload_car(server.url, "tok", _car(tmp_path), sleep=waits.append)
    assert status["status"] == "pinning"
    assert waits == [7.0, 4.0]
    assert [s.body for s in server.seen] == [b"car-bytes"] * 3


def test_wait_is_bounded(tmp_path: Path, server: Fake) -> None:
    server.script += [(429, {"Retry-After": "86400"}, b"{}"), (202, {}, pin_status())]
    waits: list[float] = []
    api.upload_car(server.url, "tok", _car(tmp_path), sleep=waits.append)
    assert waits == [api.MAX_WAIT_SECONDS]


def test_a_junk_retry_after_falls_back_to_backoff() -> None:
    assert api._retry_wait(api.Response(429, {"Retry-After": "soon"}, b""), 1) == 4.0


def test_retries_give_up(tmp_path: Path, server: Fake) -> None:
    server.script += [(429, {"Retry-After": "1"}, _failure("BUSY"))] * api.MAX_ATTEMPTS
    waits: list[float] = []
    with pytest.raises(DeployError) as raised:
        api.upload_car(server.url, "tok", _car(tmp_path), sleep=waits.append)
    assert raised.value.exit_code == EXIT_BUSY
    assert len(server.seen) == api.MAX_ATTEMPTS
    assert len(waits) == api.MAX_ATTEMPTS - 1


def test_503_gives_up_as_busy(tmp_path: Path, server: Fake) -> None:
    server.script += [(503, {}, b"{}")] * api.MAX_ATTEMPTS
    with pytest.raises(DeployError) as raised:
        api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_BUSY


def test_non_json_success_is_an_error(tmp_path: Path, server: Fake) -> None:
    server.script.append((202, {}, b"<html>"))
    with pytest.raises(DeployError) as raised:
        api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_SERVER


def test_json_array_success_is_an_error(tmp_path: Path, server: Fake) -> None:
    server.script.append((202, {}, b"[1]"))
    with pytest.raises(DeployError):
        api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None)


def test_unreachable_server(tmp_path: Path, server: Fake) -> None:
    url = server.url.replace(server.url.split(":")[2].split("/")[0], "1")
    with pytest.raises(DeployError) as raised:
        api.upload_car(url, "tok", _car(tmp_path), sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_NETWORK


def test_redirects_are_not_followed(tmp_path: Path, server: Fake) -> None:
    server.script.append((307, {"Location": "http://127.0.0.1:1/elsewhere"}, b""))
    with pytest.raises(DeployError) as raised:
        api.upload_car(server.url, "tok", _car(tmp_path), sleep=lambda s: None)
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


@pytest.mark.parametrize(("status", "code"), [(413, EXIT_TOO_LARGE), (401, EXIT_AUTH)])
def test_an_early_answer_while_sending_is_read(tmp_path: Path, status: int, code: int) -> None:
    big = tmp_path / "big.car"
    big.write_bytes(b"x" * 40_000_000)
    listener, port = _early_answer_server(status)
    with listener, pytest.raises(DeployError) as raised:
        api.upload_car(f"http://127.0.0.1:{port}/api/v1", "tok", big, sleep=lambda s: None)
    assert raised.value.exit_code == code
    assert "EARLY" in raised.value.message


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


@pytest.mark.parametrize(("url", "ok"), [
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
])
def test_api_url_check(url: str, ok: bool) -> None:
    if ok:
        assert api.check_api_url(url) == url.rstrip("/")
    else:
        with pytest.raises(DeployError) as raised:
            api.check_api_url(url)
        assert raised.value.exit_code == EXIT_USAGE


def test_set_name_value(server: Fake) -> None:
    server.script.append((200, {}, b"{}"))
    api.set_name_value(server.url, "tok", NAME, ROOT_CID, sleep=lambda s: None)
    (seen,) = server.seen
    assert (seen.method, seen.path) == ("PUT", f"/api/v1/names/{NAME}/value")
    assert json.loads(seen.body) == {"value": f"/ipfs/{ROOT_CID}"}
    assert seen.headers["Content-Type"] == "application/json"
    assert seen.headers["Authorization"] == "Bearer tok"


@pytest.mark.parametrize("name", ["", "12D3KooW", "k51/../x", "k51ABC", "/ipns/k51abc", NAME + "\n"])
def test_set_name_value_validates_the_name(server: Fake, name: str) -> None:
    with pytest.raises(DeployError) as raised:
        api.set_name_value(server.url, "tok", name, ROOT_CID, sleep=lambda s: None)
    assert raised.value.exit_code == EXIT_USAGE
    assert server.seen == []


@pytest.mark.parametrize(("status", "code"), [
    (404, EXIT_REJECTED), (409, EXIT_REJECTED), (403, EXIT_AUTH), (400, EXIT_REJECTED),
])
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


@pytest.mark.parametrize(("url", "kind"), [
    ("https://pinning.minpin.me/api/v1/x", "https"),
    ("http://127.0.0.1:8080/api/v1/x", "http"),
    ("http://localhost/api/v1/x", "http"),
    ("http://[::1]:8080/api/v1/x", "http"),
])
def test_https_is_verified_and_http_is_loopback_only(
    monkeypatch: pytest.MonkeyPatch, url: str, kind: str,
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
