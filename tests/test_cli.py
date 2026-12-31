import json
import runpy
import sys
from pathlib import Path

import pytest

from conftest import ROOT_CID, Fake, batch, happy_upload, ipfs_calls
from minpin_deploy import cli
from minpin_deploy.errors import EXIT_AUTH, EXIT_BUILD, EXIT_SERVER, EXIT_USAGE
from minpin_deploy.output import Result, make_result, write_github_outputs

NAME = "k51qzi5uqu5dlvj2baxnqndepeb86cbk3ng7n3i46uzyxzyqj2xjonzllnv0v8"
SECRET = "s3cret-token-value"
#: The fake ipfs exports a 1000-byte CAR; at 600-byte chunks that is two PUTs.
UPLOAD_REQUESTS = 5


def _upload(**recorded: object) -> list[tuple[int, dict[str, str], bytes]]:
    return happy_upload(size=1000, chunk_size=600, **recorded)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "site"
    path.mkdir()
    (path / "index.html").write_text("hi")
    monkeypatch.setenv("MINPIN_TOKEN", SECRET)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    return path


def _args(site: Path, fake_ipfs: Path, server: Fake, *extra: str) -> list[str]:
    return [str(site), "--api-url", server.url, "--ipfs-bin", str(fake_ipfs), *extra]


def test_deploy_prints_cid_url_and_dnslink(
    site: Path,
    fake_ipfs: Path,
    server: Fake,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server.script += _upload()
    assert cli.main(_args(site, fake_ipfs, server)) == 0
    out = capsys.readouterr()
    assert f"cid: {ROOT_CID}" in out.out
    assert f"url: https://{ROOT_CID}.minpin.dev/" in out.out
    assert f"dnslink: dnslink=/ipfs/{ROOT_CID}" in out.out
    assert "120 seconds" not in out.out
    assert SECRET not in out.out + out.err
    assert len(server.seen) == UPLOAD_REQUESTS


def test_deploy_with_an_ipns_name(
    site: Path,
    fake_ipfs: Path,
    server: Fake,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server.script += [*_upload(root_cid=ROOT_CID), (200, {}, b"{}")]
    assert cli.main(_args(site, fake_ipfs, server, "--ipns-name", NAME)) == 0
    out = capsys.readouterr().out
    assert f"dnslink: dnslink=/ipns/{NAME}" in out
    assert "120 seconds" in out
    assert [s.method for s in server.seen] == ["POST", "PUT", "PUT", "POST", "POST", "PUT"]


def test_github_output_file(
    site: Path,
    fake_ipfs: Path,
    server: Fake,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(target))
    server.script += _upload()
    assert cli.main(_args(site, fake_ipfs, server)) == 0
    assert target.read_text() == (
        f"cid={ROOT_CID}\nurl=https://{ROOT_CID}.minpin.dev/\ndnslink=dnslink=/ipfs/{ROOT_CID}\n"
    )


def test_missing_token(
    site: Path, fake_ipfs: Path, server: Fake, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MINPIN_TOKEN", "  ")
    assert cli.main(_args(site, fake_ipfs, server)) == EXIT_USAGE
    assert "MINPIN_TOKEN" in capsys.readouterr().err
    assert server.seen == []


def test_token_is_not_an_argument(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["site", "--token", "x"])
    assert "unrecognized arguments" in capsys.readouterr().err


def test_bad_api_url_fails_before_building(site: Path, fake_ipfs: Path, tmp_path: Path) -> None:
    assert cli.main([str(site), "--api-url", "http://example.com", "--ipfs-bin", str(fake_ipfs)]) == EXIT_USAGE
    assert not (tmp_path / "fake.log").exists()


@pytest.mark.parametrize("empty", ["", "   "])
def test_an_empty_directory_argument_is_a_usage_error(empty: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main([empty])
    assert raised.value.code == EXIT_USAGE
    assert "empty" in capsys.readouterr().err


def test_build_failure_exit_code(site: Path, server: Fake, tmp_path: Path) -> None:
    assert cli.main(_args(site, tmp_path / "absent", server)) == EXIT_BUILD


def test_auth_failure_exit_code(site: Path, fake_ipfs: Path, server: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    server.script.append((401, {}, json.dumps({"error": {"reason": "UNAUTHORIZED"}}).encode()))
    assert cli.main(_args(site, fake_ipfs, server)) == EXIT_AUTH
    err = capsys.readouterr().err
    assert "UNAUTHORIZED" in err
    assert SECRET not in err


def test_a_different_root_is_refused(
    site: Path, fake_ipfs: Path, server: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    server.script += _upload(root_cid="bafyother")
    assert cli.main(_args(site, fake_ipfs, server)) == EXIT_SERVER
    assert "different root" in capsys.readouterr().err
    assert len(server.seen) == UPLOAD_REQUESTS


def test_a_failed_pin_is_refused(site: Path, fake_ipfs: Path, server: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    server.script += [*_upload()[:-1], (200, {}, batch("failed", size=1000, chunk_size=600, error="Not a CAR."))]
    assert cli.main(_args(site, fake_ipfs, server)) == EXIT_SERVER
    assert "could not pin the upload. Not a CAR." in capsys.readouterr().err


def test_name_failure_after_upload(site: Path, fake_ipfs: Path, server: Fake) -> None:
    server.script += [*_upload(), (404, {}, b"{}")]
    assert cli.main(_args(site, fake_ipfs, server, "--ipns-name", NAME)) != 0


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["--version"])
    assert raised.value.code == 0
    assert capsys.readouterr().out.startswith("minpin-deploy ")


def test_run_exits_with_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "main", lambda: 7)
    with pytest.raises(SystemExit) as raised:
        cli.run()
    assert raised.value.code == 7


def test_module_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["minpin-deploy"])
    with pytest.raises(SystemExit) as raised:
        runpy.run_module("minpin_deploy", run_name="__main__")
    assert raised.value.code == 2


def test_result_for_a_name_and_for_a_cid() -> None:
    assert make_result("bafyx", None) == Result("bafyx", "https://bafyx.minpin.dev/", "dnslink=/ipfs/bafyx")
    assert make_result("bafyx", "k51a").dnslink == "dnslink=/ipns/k51a"


def test_github_outputs_skipped_without_the_variable() -> None:
    assert write_github_outputs(Result("c", "u", "d"), env={}) is False


def test_ipfs_never_sees_the_token(
    site: Path,
    fake_ipfs: Path,
    server: Fake,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server.script += _upload()
    for name in ("GITHUB_TOKEN", "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        monkeypatch.setenv(name, SECRET)
    monkeypatch.setenv("KEEP_ME", "kept")
    assert cli.main(_args(site, fake_ipfs, server)) == 0
    calls = ipfs_calls(tmp_path)
    assert len(calls) == 3
    assert SECRET not in json.dumps(calls)
    for call in calls:
        assert call["env"]["KEEP_ME"] == "kept"  # type: ignore[index]


def test_ipns_name_is_validated_before_building(site: Path, fake_ipfs: Path, server: Fake, tmp_path: Path) -> None:
    assert cli.main(_args(site, fake_ipfs, server, "--ipns-name", "bogus")) == EXIT_USAGE
    assert not (tmp_path / "fake.log").exists()
    assert server.seen == []


@pytest.mark.parametrize(
    ("extra", "sent"),
    [((), None), (("--name", ""), None), (("--name", "release 1"), "release 1"), (("--name=-rc1",), "-rc1")],
)
def test_the_name_option_reaches_the_create_body(
    site: Path, fake_ipfs: Path, server: Fake, extra: tuple[str, ...], sent: str | None
) -> None:
    server.script += _upload()
    assert cli.main(_args(site, fake_ipfs, server, *extra)) == 0
    assert json.loads(server.seen[0].body).get("name") == sent


@pytest.mark.parametrize("name", ["n" * 256, "two\nlines"])
def test_a_refused_name_builds_no_car_and_sends_nothing(
    site: Path, fake_ipfs: Path, server: Fake, tmp_path: Path, name: str
) -> None:
    assert cli.main(_args(site, fake_ipfs, server, f"--name={name}")) == EXIT_USAGE
    assert not (tmp_path / "fake.log").exists()
    assert server.seen == []


def test_a_checkout_is_refused(
    site: Path, fake_ipfs: Path, server: Fake, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (site / ".git").mkdir()
    (site / ".git" / "config").write_text("token")
    assert cli.main(_args(site, fake_ipfs, server)) == EXIT_USAGE
    assert ".git" in capsys.readouterr().err
    assert not (tmp_path / "fake.log").exists()
    assert server.seen == []
