"""What the tool reports: the CID, gateway URL and DNSLink value."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Result:
    """The three values a deploy produces."""

    cid: str
    url: str
    dnslink: str


def make_result(cid: str, ipns_name: str | None) -> Result:
    """Describe a deploy of *cid*, pointing the name *ipns_name* if one was set."""

    target = f"/ipns/{ipns_name}" if ipns_name else f"/ipfs/{cid}"
    return Result(cid=cid, url=f"https://{cid}.minpin.dev/", dnslink=f"dnslink={target}")


def write_github_outputs(result: Result, env: Mapping[str, str] | None = None) -> bool:
    """Append the outputs to ``$GITHUB_OUTPUT`` when set; return whether it was."""

    path = (os.environ if env is None else env).get("GITHUB_OUTPUT")
    if not path:
        return False
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.write(f"cid={result.cid}\nurl={result.url}\ndnslink={result.dnslink}\n")
    return True
