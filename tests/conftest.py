"""Shared fakes: a scripted ``ipfs`` program and a local HTTP server."""

import json
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT_CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"

_FAKE_IPFS = """#!{python}
import json, os, sys, time
args = sys.argv[1:]
log = os.environ["FAKE_LOG"]
with open(log, "a") as handle:
    record = {{"args": args, "ipfs_path": os.environ.get("IPFS_PATH"), "env": dict(os.environ)}}
    handle.write(json.dumps(record) + "\\n")
if os.environ.get("FAKE_FAIL") == args[0]:
    sys.stderr.write("boom")
    sys.exit(1)
if os.environ.get("FAKE_SLEEP") == args[0]:
    time.sleep(30)
if args[0] == "add":
    print(os.environ.get("FAKE_ROOT", "{root}"))
elif args[:2] == ["dag", "export"]:
    sys.stdout.buffer.write(b"x" * int(os.environ.get("FAKE_CAR_SIZE", "1000")))
"""


@pytest.fixture
def fake_ipfs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An executable stand-in for Kubo; its calls are logged to ``fake.log``."""

    script = tmp_path / "bin" / "ipfs"
    script.parent.mkdir()
    script.write_text(_FAKE_IPFS.format(python=sys.executable, root=ROOT_CID))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "fake.log"))
    return script


def ipfs_calls(tmp_path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in (tmp_path / "fake.log").read_text().splitlines()]


@dataclass
class Recorded:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


#: ``None`` drops the connection without an answer.
Answer = tuple[int, dict[str, str], bytes] | None


@dataclass
class Fake:
    """A scripted server: each request takes the next ``(status, headers, body)``, unless *live* answers it."""

    url: str
    version: str = "v1"
    script: list[Answer] = field(default_factory=list)
    live: Callable[[Recorded], Answer] | None = None
    seen: list[Recorded] = field(default_factory=list)

    def refusal(self, reason: str, details: str = "", **extra: object) -> bytes:
        """An error body in the shape of the version served; *reason* as ``/api/v1`` spells it."""
        if self.version == "v1":
            return json.dumps({"error": {"reason": reason, "details": details, **extra}}).encode()
        flat = {"error": reason.lower(), "detail": details, "status": 0, "title": "", **extra}
        return json.dumps(flat).encode()


VERSIONS = ["v1", "v2"]


UPLOAD_ID = "5f0c8c1e-1111-4222-8333-444455556666"
ENTRY_ID = "6a1d9d2f-7777-4888-9999-aaaabbbbcccc"
UPLOAD_PATH = f"/api/v1/uploads/{UPLOAD_ID}"
ENTRY_PATH = f"{UPLOAD_PATH}/entries/{ENTRY_ID}"


def batch(
    state: str = "open", size: int = 9, chunk_size: int = 4, received: list[int] | None = None, **extra: object
) -> bytes:
    """A batch body as the chunked upload routes answer it, holding one CAR entry."""

    entry = {
        "id": ENTRY_ID,
        "path": "upload.car",
        "kind": "file",
        "size": size,
        "chunk_count": -(-size // chunk_size),
        "received": received or [],
        "completed": False,
    }
    return json.dumps(
        {
            "id": UPLOAD_ID,
            "kind": "car",
            "state": state,
            "declared_bytes": size,
            "chunk_size": chunk_size,
            "expires_at": "2026-01-02T00:00:00+00:00",
            "entries": [entry],
            **extra,
        }
    ).encode()


def ok_chunk(index: int) -> tuple[int, dict[str, str], bytes]:
    return 200, {}, json.dumps({"entry_id": ENTRY_ID, "index": index}).encode()


def happy_upload(size: int = 9, chunk_size: int = 4, **recorded: object) -> list[tuple[int, dict[str, str], bytes]]:
    """The answers to a whole upload: create, every chunk, entry complete, seal (already recorded)."""

    count = -(-size // chunk_size)
    return [
        (201, {}, batch(size=size, chunk_size=chunk_size)),
        *(ok_chunk(index) for index in range(count)),
        (200, {}, b"{}"),
        (200, {}, batch("recorded", size=size, chunk_size=chunk_size, **recorded)),
    ]


@pytest.fixture
def api_version() -> str:
    """The API version ``server`` serves; a test runs against both by parametrizing this with ``VERSIONS``."""
    return "v1"


@pytest.fixture
def server(api_version: str) -> Iterator[Fake]:
    holder: list[Fake] = []

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            fake = holder[0]
            length = int(self.headers.get("Content-Length") or 0)
            fake.seen.append(Recorded(self.command, self.path, dict(self.headers.items()), self.rfile.read(length)))
            answer = (fake.live(fake.seen[-1]) if fake.live else None) or fake.script.pop(0)
            if answer is None:
                self.close_connection = True
                return
            status, headers, body = answer
            self.send_response_only(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

        def log_message(self, *args: object) -> None:
            return None

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    fake = Fake(url=f"http://127.0.0.1:{httpd.server_port}/api/{api_version}", version=api_version)
    holder.append(fake)
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield fake
    httpd.shutdown()
    httpd.server_close()
    thread.join()
