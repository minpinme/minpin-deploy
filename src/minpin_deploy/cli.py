"""The ``minpin-deploy`` command line."""

import argparse
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .api import DEFAULT_API_URL, check_api_url, check_name, check_pin_name, get_name_value, set_name_value, upload_car
from .car import build_car
from .errors import EXIT_OK, EXIT_SERVER, EXIT_USAGE, DeployError
from .output import make_result, write_github_outputs
from .prune import DEFAULT_KEEP, DEFAULT_MIN_AGE_HOURS, UNREADABLE, PrunePolicy, Repoint, clear_marks, prune

TOKEN_VARIABLE = "MINPIN_TOKEN"  # nosec B105


def _directory(text: str) -> Path:
    """An argparse type: a non-empty path (an empty string would silently mean the current directory)."""

    if not text.strip():
        raise argparse.ArgumentTypeError("the directory to deploy is empty; set the path input")
    return Path(text)


def _whole_number(text: str) -> int:
    """An argparse type: a whole number of at most nine digits, with no sign."""

    if not re.fullmatch(r"[0-9]{1,9}", text):
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number of 0 or more")
    return int(text)


def parser() -> argparse.ArgumentParser:
    """The argument parser. The token is deliberately not an argument."""

    cli = argparse.ArgumentParser(
        prog="minpin-deploy",
        description=(
            f"Build a CAR from a directory and upload it to MinPin pinning. Reads the API token from ${TOKEN_VARIABLE}."
        ),
    )
    cli.add_argument("directory", type=_directory, help="the directory to deploy")
    cli.add_argument("--api-url", default=DEFAULT_API_URL, help="pinning API base URL (default: %(default)s)")
    cli.add_argument("--ipns-name", help="custodial IPNS name (k51...) to point at the new root")
    cli.add_argument("--name", default="", help="name shown for the pin")
    cli.add_argument(
        "--prune-prefix",
        default="",
        help=(
            "after the deploy, add the time to the name of each superseded pin whose name starts with this, "
            "and delete those marked long enough ago; before the name moves, remove that time from pins that "
            "may be live; needs --name and --ipns-name"
        ),
    )
    cli.add_argument(
        "--prune-keep",
        type=_whole_number,
        metavar="COUNT",
        help=f"superseded deployments to keep (default: {DEFAULT_KEEP})",
    )
    cli.add_argument(
        "--prune-min-age-hours",
        type=_whole_number,
        metavar="HOURS",
        help=(
            "keep a deployment marked superseded less than this many hours ago; "
            f"use at least the IPNS name's record lifetime (default: {DEFAULT_MIN_AGE_HOURS})"
        ),
    )
    cli.add_argument("--ipfs-bin", default="ipfs", help="path to the Kubo ipfs program (default: %(default)s)")
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return cli


def _prune_policy(args: argparse.Namespace) -> PrunePolicy | None:
    """What to prune, or ``None`` when no prefix turns pruning on; refuse settings that cannot be safe."""

    if not args.prune_prefix.strip():
        if args.prune_keep is not None or args.prune_min_age_hours is not None:
            print(
                "minpin-deploy: warning: nothing will be pruned: "
                "--prune-keep and --prune-min-age-hours need --prune-prefix.",
                file=sys.stderr,
            )
        return None
    if not args.name.startswith(args.prune_prefix):
        raise DeployError("--prune-prefix needs a --name that starts with it.", EXIT_USAGE)
    if not args.ipns_name:
        raise DeployError(
            "--prune-prefix needs --ipns-name: without it, visitors may still be using an older deployment.",
            EXIT_USAGE,
        )
    return PrunePolicy(
        args.prune_prefix,
        DEFAULT_KEEP if args.prune_keep is None else args.prune_keep,
        DEFAULT_MIN_AGE_HOURS if args.prune_min_age_hours is None else args.prune_min_age_hours,
    )


def _repoint(api_url: str, token: str, name: str, cid: str, policy: PrunePolicy | None) -> Repoint:
    """Point *name* at *cid*. With a *policy*, first read what it points at and clear the marks that are false.

    A failure in either is a warning, because the deploy must go on. If the
    value cannot be read, any deployment may be live, so every mark is cleared.
    """

    previous: str | None = UNREADABLE
    cleared = False
    if policy is not None:
        try:
            previous = get_name_value(api_url, token, name)
        except Exception as exc:
            _warn_nothing_deleted(f"could not read the IPNS name: {exc}")
        try:
            clear_marks(api_url, token, policy, previous, cid)
            cleared = True
        except Exception as exc:
            _warn_nothing_deleted(f"could not remove old superseded times: {exc}")
    answer = set_name_value(api_url, token, name, cid)
    return Repoint(previous, answer.headers, cleared)


def _warn_nothing_deleted(reason: str) -> None:
    print(f"minpin-deploy: warning: nothing will be deleted: {reason}", file=sys.stderr)


def _prune_after_deploy(
    api_url: str, token: str, policy: PrunePolicy, pin_id: object, cid: str, repoint: Repoint
) -> None:
    """Prune and report the count. The deploy is already done, so no failure here may fail it."""

    try:
        pruned = prune(api_url, token, policy, pin_id, cid, repoint)
    except Exception as exc:
        print(f"minpin-deploy: warning: deployed, but pruning stopped: {exc}", file=sys.stderr)
        return
    print(f"pruned: {pruned}")


def deploy(args: argparse.Namespace, token: str) -> int:
    """Run one deploy; raises ``DeployError`` on any failure."""

    api_url = check_api_url(args.api_url)
    if args.ipns_name:
        check_name(args.ipns_name)
    check_pin_name(args.name)
    policy = _prune_policy(args)
    with tempfile.TemporaryDirectory(prefix="minpin-deploy-car-") as scratch:
        car_path = Path(scratch) / "site.car"
        cid = build_car(args.directory, car_path, args.ipfs_bin)
        status = upload_car(api_url, token, car_path, name=args.name)
    # The status carries the pinned root only on servers that report it; when
    # it does, it must be the root built here.
    root = status.get("root_cid")
    if root is not None and root != cid:
        raise DeployError("The pinning API pinned a different root than the one built.", EXIT_SERVER)
    repoint = None
    if args.ipns_name:
        repoint = _repoint(api_url, token, args.ipns_name, cid, policy)
    result = make_result(cid, args.ipns_name)
    print(f"cid: {result.cid}\nurl: {result.url}\ndnslink: {result.dnslink}")
    if args.ipns_name:
        print("Name changes can take up to about 120 seconds to show on the gateway.")
    write_github_outputs(result)
    if policy is not None and repoint is not None:
        _prune_after_deploy(api_url, token, policy, status.get("pin_id"), cid, repoint)
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point; returns the exit code."""

    args = parser().parse_args(argv)
    token = os.environ.get(TOKEN_VARIABLE, "").strip()
    try:
        if not token:
            raise DeployError(f"Set the {TOKEN_VARIABLE} environment variable to your API token.", EXIT_USAGE)
        return deploy(args, token)
    except DeployError as exc:
        print(f"minpin-deploy: error: {exc.message}", file=sys.stderr)
        return exc.exit_code


def run() -> None:
    """Console-script wrapper."""

    sys.exit(main())
