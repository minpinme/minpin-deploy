from pathlib import Path

import pytest

from conftest import ROOT_CID, ipfs_calls
from minpin_deploy import car
from minpin_deploy.errors import EXIT_BUILD, EXIT_TOO_LARGE, EXIT_USAGE, DeployError


def _site(tmp_path: Path) -> Path:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("hi")
    return site


def test_build_runs_offline_with_a_throwaway_repo(tmp_path: Path, fake_ipfs: Path) -> None:
    out = tmp_path / "out.car"
    root = car.build_car(_site(tmp_path), out, str(fake_ipfs))
    assert root == ROOT_CID
    assert out.stat().st_size == 1000
    calls = ipfs_calls(tmp_path)
    firsts = [list(c["args"][:2]) for c in calls]  # type: ignore[index]
    assert firsts == [["init", "--profile=test"], ["add", "-r"], ["dag", "export"]]
    add = calls[1]["args"]
    for flag in ("--cid-version=1", "--raw-leaves", "--quieter", "--offline", "--hidden"):
        assert flag in add  # type: ignore[operator]
    assert calls[2]["args"] == ["dag", "export", ROOT_CID]
    repo = calls[0]["ipfs_path"]
    assert len({c["ipfs_path"] for c in calls}) == 1
    assert not Path(str(repo)).exists()


def test_build_rejects_a_missing_directory(tmp_path: Path, fake_ipfs: Path) -> None:
    with pytest.raises(DeployError) as raised:
        car.build_car(tmp_path / "nope", tmp_path / "o.car", str(fake_ipfs))
    assert raised.value.exit_code == EXIT_USAGE


def test_build_reports_a_missing_ipfs(tmp_path: Path) -> None:
    with pytest.raises(DeployError) as raised:
        car.build_car(_site(tmp_path), tmp_path / "o.car", str(tmp_path / "absent"))
    assert raised.value.exit_code == EXIT_BUILD
    assert "Cannot find the ipfs program" in raised.value.message


@pytest.mark.parametrize("step", ["init", "add", "dag"])
def test_build_reports_an_ipfs_failure(
    tmp_path: Path, fake_ipfs: Path, monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    monkeypatch.setenv("FAKE_FAIL", step)
    with pytest.raises(DeployError) as raised:
        car.build_car(_site(tmp_path), tmp_path / "o.car", str(fake_ipfs))
    assert raised.value.exit_code == EXIT_BUILD
    assert f"ipfs {step} failed (exit 1): boom" in raised.value.message


def test_build_reports_a_timeout(tmp_path: Path, fake_ipfs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(car, "_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setenv("FAKE_SLEEP", "init")
    with pytest.raises(DeployError) as raised:
        car.build_car(_site(tmp_path), tmp_path / "o.car", str(fake_ipfs))
    assert "took longer" in raised.value.message


def test_build_rejects_a_non_cid_root(tmp_path: Path, fake_ipfs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_ROOT", "bad\nvalue")
    with pytest.raises(DeployError) as raised:
        car.build_car(_site(tmp_path), tmp_path / "o.car", str(fake_ipfs))
    assert raised.value.exit_code == EXIT_BUILD


def test_build_refuses_an_oversize_car(tmp_path: Path, fake_ipfs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CAR_SIZE", str(car.MAX_CAR_BYTES + 1))
    with pytest.raises(DeployError) as raised:
        car.build_car(_site(tmp_path), tmp_path / "o.car", str(fake_ipfs))
    assert raised.value.exit_code == EXIT_TOO_LARGE
    assert "100 MB" in raised.value.message


def test_size_limit_is_inclusive() -> None:
    car.check_size(car.MAX_CAR_BYTES)
    with pytest.raises(DeployError):
        car.check_size(car.MAX_CAR_BYTES + 1)


@pytest.mark.parametrize("marker", ["dir", "file"])
def test_build_refuses_git_data_anywhere(tmp_path: Path, fake_ipfs: Path, marker: str) -> None:
    site = _site(tmp_path)
    nested = site / "a" / "b"
    nested.mkdir(parents=True)
    if marker == "dir":
        (nested / ".git").mkdir()
    else:
        (nested / ".git").write_text("gitdir: elsewhere")
    with pytest.raises(DeployError) as raised:
        car.build_car(site, tmp_path / "o.car", str(fake_ipfs))
    assert raised.value.exit_code == EXIT_USAGE
    assert str(nested / ".git") in raised.value.message
    assert not (tmp_path / "fake.log").exists()


def test_build_allows_other_dot_names(tmp_path: Path, fake_ipfs: Path) -> None:
    site = _site(tmp_path)
    (site / ".github").mkdir()
    (site / ".gitignore").write_text("x")
    assert car.build_car(site, tmp_path / "o.car", str(fake_ipfs)) == ROOT_CID
