"""Build a CARv1 file from a directory with a local Kubo, offline."""

import os
import re
import subprocess  # nosec B404
import tempfile
from pathlib import Path

from .errors import EXIT_BUILD, EXIT_USAGE, DeployError

_TIMEOUT_SECONDS = 600
_CID = re.compile(r"^[A-Za-z0-9]{10,200}$")

#: Credentials the ipfs child processes never need, so they never get them.
_SECRET_VARIABLES = ("MINPIN_TOKEN", "GITHUB_TOKEN", "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")


def child_env(repo: str) -> dict[str, str]:
    """The environment for ipfs: this process's, minus credentials, with a throwaway repo."""

    env = {key: value for key, value in os.environ.items() if key not in _SECRET_VARIABLES}
    env["IPFS_PATH"] = repo
    return env


def refuse_git_data(directory: Path) -> None:
    """Refuse a directory with a ``.git`` entry anywhere in it.

    Publishing a checkout would publish its history and, on a CI runner, the
    credentials stored in ``.git/config``. Nothing is excluded silently.
    """

    for current, dirs, files in os.walk(directory):
        if ".git" in dirs or ".git" in files:
            raise DeployError(
                f"{Path(current) / '.git'} is git data, which would be published. "
                "Deploy a build output directory, not a repository checkout.",
                EXIT_USAGE,
            )


def _run(ipfs: str, args: list[str], env: dict[str, str], stdout: int = subprocess.PIPE) -> str:
    """Run one ipfs command and return its standard output, or raise ``DeployError``."""

    try:
        # argv is a list run without a shell, and this module builds the arguments.
        # nosemgrep: dangerous-subprocess-use-audit
        done = subprocess.run(  # nosec B603
            [ipfs, *args],
            env=env,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        raise DeployError(f"Cannot find the ipfs program ({ipfs}). Install Kubo or set --ipfs-bin.", EXIT_BUILD)
    except subprocess.TimeoutExpired:
        raise DeployError(f"ipfs {args[0]} took longer than {_TIMEOUT_SECONDS} seconds.", EXIT_BUILD)
    if done.returncode != 0:
        detail = (done.stderr or "").strip()[-500:]
        raise DeployError(f"ipfs {args[0]} failed (exit {done.returncode}): {detail}", EXIT_BUILD)
    return done.stdout if isinstance(done.stdout, str) else ""


def build_car(directory: Path, car_path: Path, ipfs: str = "ipfs") -> str:
    """Write the CAR of *directory* to *car_path*; return its root CID.

    The build is offline and uses a throwaway repository, so it never touches
    the network or any existing IPFS repository.
    """

    if not directory.is_dir():
        raise DeployError(f"{directory} is not a directory.", EXIT_USAGE)
    refuse_git_data(directory)
    with tempfile.TemporaryDirectory(prefix="minpin-deploy-ipfs-") as repo:
        env = child_env(repo)
        _run(ipfs, ["init", "--profile=test"], env)
        root = _run(
            ipfs,
            ["add", "-r", "--hidden", "--cid-version=1", "--raw-leaves", "--quieter", "--offline", str(directory)],
            env,
        ).strip()
        if not _CID.match(root):
            raise DeployError("ipfs add did not print a root CID.", EXIT_BUILD)
        with car_path.open("wb") as handle:
            _run(ipfs, ["dag", "export", root], env, stdout=handle.fileno())
    return root
