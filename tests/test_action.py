"""Checks on the composite action and its installer script, which no workflow runs here."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from minpin_deploy.api import DEFAULT_API_URL

ROOT = Path(__file__).resolve().parent.parent
ACTION = (ROOT / "action.yml").read_text()
INSTALLER = (ROOT / "install-kubo.sh").read_text()


def test_action_declares_its_inputs_and_outputs() -> None:
    inputs = ("path", "token", "api-url", "ipns-name", "name", "kubo-version")
    pruning = ("prune-prefix", "prune-keep", "prune-min-age-hours")
    for name in (*inputs, *pruning, "cid", "url", "dnslink"):
        assert re.search(rf"^  {name}:$", ACTION, re.MULTILINE), name
    assert "using: composite" in ACTION


def test_action_uses_no_third_party_actions() -> None:
    assert not re.search(r"^\s*-?\s*uses:", ACTION, re.MULTILINE)


def test_token_is_masked_and_only_reaches_steps_through_env() -> None:
    assert "::add-mask::" in ACTION
    assert ACTION.count("${{ inputs.token }}") == 2
    for line in ACTION.splitlines():
        if "${{ inputs.token }}" in line:
            assert line.strip().startswith("MINPIN_TOKEN:")
    assert "--token" not in ACTION


def test_inputs_are_never_interpolated_into_scripts() -> None:
    in_run = False
    for line in ACTION.splitlines():
        if line.strip().startswith("run:"):
            in_run = True
        elif re.match(r"^\s*(- name|env|shell|id):", line):
            in_run = False
        if in_run:
            assert "${{" not in line


def test_installer_pins_a_sha256_for_every_supported_build() -> None:
    pattern = r"^\s+\d+\.\d+\.\d+-(?:amd64|arm64)\) sha256=([0-9a-f]+) ;;$"
    hashes = re.findall(pattern, INSTALLER, re.MULTILINE)
    assert len(hashes) == 2
    assert all(len(h) == 64 for h in hashes)
    github = "github.com/ipfs/kubo/releases/download"
    assert github in INSTALLER
    assert "dist.ipfs.tech" in INSTALLER
    assert INSTALLER.index(f"https://{github}") < INSTALLER.index("https://dist.ipfs.tech")
    assert "sha256sum --check" in INSTALLER


def test_installer_default_version_is_pinned() -> None:
    default = re.search(r"kubo-version:\n(?:.*\n)*?    default: (\S+)", ACTION)
    assert default is not None
    assert f"{default.group(1)}-amd64)" in INSTALLER


def test_installer_refuses_an_unpinned_version() -> None:
    done = subprocess.run(
        ["bash", str(ROOT / "install-kubo.sh")],
        env={"KUBO_VERSION": "0.0.1", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1
    assert "no pinned checksum" in done.stderr


def _run_installer_with_stub_curl(
    tmp_path: Path,
    github_ok: bool,
    dist_ok: bool,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the installer with a `curl` stub that records URLs and writes a bogus tarball."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    calls = tmp_path / "calls.txt"
    stub = stubs / "curl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'out=""; url=""\n'
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in --output) out="$2"; shift ;; https://*) url="$1" ;; esac\n'
        "  shift\n"
        "done\n"
        f'echo "$url" >> "{calls}"\n'
        'case "$url" in\n'
        f"  https://github.com/*) {'echo not-a-kubo > "$out"' if github_ok else 'exit 28'} ;;\n"
        f"  https://dist.ipfs.tech/*) {'echo not-a-kubo > "$out"' if dist_ok else 'exit 28'} ;;\n"
        "esac\n"
    )
    stub.chmod(0o755)
    done = subprocess.run(
        ["bash", str(ROOT / "install-kubo.sh")],
        env={"KUBO_VERSION": "0.43.2", "PATH": f"{stubs}:/usr/bin:/bin", "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    seen = calls.read_text().split() if calls.exists() else []
    return done, seen


def test_installer_falls_back_to_dist_and_still_checks_the_pin(tmp_path: Path) -> None:
    done, seen = _run_installer_with_stub_curl(tmp_path, github_ok=False, dist_ok=True)
    assert [u.split("/")[2] for u in seen] == ["github.com", "dist.ipfs.tech"]
    assert done.returncode == 1
    assert "Checksum mismatch for https://dist.ipfs.tech" in done.stderr


def test_installer_stops_before_the_checksum_when_both_sources_fail(tmp_path: Path) -> None:
    done, seen = _run_installer_with_stub_curl(tmp_path, github_ok=False, dist_ok=False)
    assert [u.split("/")[2] for u in seen] == ["github.com", "dist.ipfs.tech"]
    assert done.returncode != 0
    assert "Checksum mismatch" not in done.stderr


def test_path_is_required_and_nothing_is_pip_installed() -> None:
    path_input = re.search(r"^  path:\n((?:    .*\n)+)", ACTION, re.MULTILINE)
    assert path_input is not None
    assert "required: true" in path_input.group(1)
    assert "default:" not in path_input.group(1)
    assert "pip" not in ACTION


def _deploy_script() -> str:
    match = re.search(r"- name: Deploy\n(?:.*\n)*?      run: \|\n((?:        .*\n)+)", ACTION)
    assert match is not None
    return "\n".join(line[8:] for line in match.group(1).splitlines()) + "\n"


def test_deploy_runs_python_isolated_not_as_a_module() -> None:
    script = _deploy_script()
    assert "python3 -I -c " in script
    assert "python3 -m" not in script
    assert not re.search(r"^\s*PYTHONPATH=|\bPYTHONPATH=", script, re.MULTILINE)
    assert "PYTHONPATH" not in re.sub(r"#.*", "", script)
    assert '"${GITHUB_ACTION_PATH}/src"' in script


def _run_deploy(tmp_path: Path, workspace: Path, path_input: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if not (bin_dir / "python3").exists():
        (bin_dir / "python3").symlink_to(sys.executable)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GITHUB_ACTION_PATH": str(ROOT),
        "INPUT_PATH": path_input,
        "INPUT_API_URL": "https://pinning.minpin.me/api/v1",
        "INPUT_IPNS_NAME": "",
        "MINPIN_TOKEN": "",  # empty: the CLI exits early with a usage error, no network or ipfs
        "PYTHONPATH": str(workspace),  # must be ignored too
    }
    return subprocess.run(
        ["bash", "-c", _deploy_script()],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_workspace_module_cannot_shadow_the_standard_library(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("json", "argparse", "http"):
        (workspace / f"{name}.py").write_text("print('SHADOWED-MARKER')\nraise SystemExit(99)\n")
    done = _run_deploy(tmp_path, workspace, "site")
    assert "SHADOWED-MARKER" not in done.stdout + done.stderr
    assert done.returncode == 2
    assert "MINPIN_TOKEN" in done.stderr
    assert "minpin-deploy: error" in done.stderr


def test_an_empty_path_input_is_refused_before_python_runs(tmp_path: Path) -> None:
    done = _run_deploy(tmp_path, tmp_path, "")
    assert done.returncode == 2
    assert "::error::" in done.stdout
    assert "minpin-deploy" not in done.stderr


def _tool_arguments(tmp_path: Path, **inputs: str) -> list[str]:
    """The arguments the Deploy step gives the tool after the directory and the API URL."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "python3"
    stub.write_text("#!/usr/bin/env bash\nprintf '%s\\0' \"$@\"\n")
    stub.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GITHUB_ACTION_PATH": str(ROOT),
        "INPUT_PATH": "site",
        "INPUT_API_URL": "https://pinning.minpin.me/api/v1",
        "INPUT_IPNS_NAME": "",
        **inputs,
    }
    done = subprocess.run(["bash", "-c", _deploy_script()], env=env, capture_output=True, text=True, check=True)
    argv = done.stdout.split("\0")[:-1]
    # After -I, -c, the program and the source directory come the tool's own arguments.
    assert argv[4:7] == ["site", "--api-url", env["INPUT_API_URL"]]
    return argv[7:]


@pytest.mark.parametrize(
    ("name", "added"),
    [("", []), ("release 1", ["--name=release 1"]), ("-rc1 $(id)", ["--name=-rc1 $(id)"])],
)
def test_the_name_input_is_passed_as_one_word_only_when_set(tmp_path: Path, name: str, added: list[str]) -> None:
    assert _tool_arguments(tmp_path, INPUT_NAME=name) == added


@pytest.mark.parametrize(
    ("values", "added"),
    [
        (("", "", ""), []),
        (("www-", "", ""), ["--prune-prefix=www-"]),
        (("-a $(id)", "-1", "x y"), ["--prune-prefix=-a $(id)", "--prune-keep=-1", "--prune-min-age-hours=x y"]),
        (("", "3", "0"), ["--prune-keep=3", "--prune-min-age-hours=0"]),
    ],
)
def test_the_pruning_inputs_are_passed_as_one_word_each_only_when_set(
    tmp_path: Path, values: tuple[str, str, str], added: list[str]
) -> None:
    prefix, keep, age = values
    inputs = {"INPUT_PRUNE_PREFIX": prefix, "INPUT_PRUNE_KEEP": keep, "INPUT_PRUNE_MIN_AGE_HOURS": age}
    assert _tool_arguments(tmp_path, **inputs) == added


@pytest.mark.parametrize("name", ["prune-prefix", "prune-keep", "prune-min-age-hours"])
def test_the_pruning_inputs_are_off_by_default_and_reach_the_script_through_env(name: str) -> None:
    declared = re.search(rf"^  {name}:\n((?:    .*\n)+)", ACTION, re.MULTILINE)
    assert declared is not None
    assert 'default: ""' in declared.group(1)
    assert f"INPUT_{name.upper().replace('-', '_')}: ${{{{ inputs.{name} }}}}" in ACTION


def test_the_name_input_reaches_the_script_through_env() -> None:
    assert "INPUT_NAME: ${{ inputs.name }}" in ACTION


def test_the_action_and_the_command_line_share_the_default_api_url() -> None:
    assert f"default: {DEFAULT_API_URL}\n" in ACTION
    assert DEFAULT_API_URL.endswith("/api/v2")
