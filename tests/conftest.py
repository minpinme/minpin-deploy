"""Shared fakes: a scripted ``ipfs`` program and a local HTTP server."""

import json
import stat
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT_CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"

_FAKE_IPFS = '''#!{python}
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
'''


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


@dataclass
class Fake:
    """A scripted server: each request takes the next ``(status, headers, body)``."""

    url: str
    script: list[tuple[int, dict[str, str], bytes]] = field(default_factory=list)
    seen: list[Recorded] = field(default_factory=list)


def pin_status(cid: str = ROOT_CID, status: str = "pinning") -> bytes:
    return json.dumps({
        "requestid": "r1", "status": status, "created": "2026-01-01T00:00:00Z",
        "pin": {"cid": cid}, "delegates": ["/dns4/x/tcp/4001/p2p/y"],
    }).encode()


@pytest.fixture
def server() -> Iterator[Fake]:
    holder: list[Fake] = []

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            fake = holder[0]
            length = int(self.headers.get("Content-Length") or 0)
            fake.seen.append(Recorded(self.command, self.path, dict(self.headers.items()), self.rfile.read(length)))
            status, headers, body = fake.script.pop(0)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_PUT = _handle

        def log_message(self, *args: object) -> None:
            return None

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    fake = Fake(url=f"http://127.0.0.1:{httpd.server_port}/api/v1")
    holder.append(fake)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield fake
    httpd.shutdown()
    httpd.server_close()
    thread.join()
