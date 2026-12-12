"""The ``minpin-deploy`` command line."""

import argparse
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .api import DEFAULT_API_URL, check_api_url, check_name, set_name_value, upload_car
from .car import build_car
from .errors import EXIT_OK, EXIT_SERVER, EXIT_USAGE, DeployError
from .output import make_result, write_github_outputs

TOKEN_VARIABLE = "MINPIN_TOKEN"  # nosec B105


def _directory(text: str) -> Path:
    """An argparse type: a non-empty path (an empty string would silently mean the current directory)."""

    if not text.strip():
        raise argparse.ArgumentTypeError("the directory to deploy is empty; set the path input")
    return Path(text)


def parser() -> argparse.ArgumentParser:
    """The argument parser. The token is deliberately not an argument."""

    cli = argparse.ArgumentParser(
        prog="minpin-deploy",
        description=(
            "Build a CAR from a directory and upload it to MinPin pinning. "
            f"Reads the API token from ${TOKEN_VARIABLE}."
        ),
    )
    cli.add_argument("directory", type=_directory, help="the directory to deploy")
    cli.add_argument("--api-url", default=DEFAULT_API_URL, help="pinning API base URL (default: %(default)s)")
    cli.add_argument("--ipns-name", help="custodial IPNS name (k51...) to point at the new root")
    cli.add_argument("--ipfs-bin", default="ipfs", help="path to the Kubo ipfs program (default: %(default)s)")
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return cli


def deploy(args: argparse.Namespace, token: str) -> int:
    """Run one deploy; raises ``DeployError`` on any failure."""

    api_url = check_api_url(args.api_url)
    if args.ipns_name:
        check_name(args.ipns_name)
    with tempfile.TemporaryDirectory(prefix="minpin-deploy-car-") as scratch:
        car_path = Path(scratch) / "site.car"
        cid = build_car(args.directory, car_path, args.ipfs_bin)
        status = upload_car(api_url, token, car_path)
    pin = status.get("pin")
    if not isinstance(pin, dict) or pin.get("cid") != cid:
        raise DeployError("The pinning API pinned a different root than the one built.", EXIT_SERVER)
    if status.get("status") == "failed":
        raise DeployError("The pinning API reports the pin as failed.", EXIT_SERVER)
    if args.ipns_name:
        set_name_value(api_url, token, args.ipns_name, cid)
    result = make_result(cid, args.ipns_name)
    print(f"cid: {result.cid}\nurl: {result.url}\ndnslink: {result.dnslink}")
    if args.ipns_name:
        print("Name changes can take up to about 120 seconds to show on the gateway.")
    write_github_outputs(result)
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
