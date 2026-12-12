# MinPin Deploy

Deploy a directory to [MinPin](https://minpin.me) pinning from a terminal or a GitHub workflow. `minpin-deploy` packs the directory into a CAR file with [Kubo](https://github.com/ipfs/kubo), uploads it, and prints the root CID, the gateway URL, and the DNSLink value for your domain.

The build runs offline in a throwaway IPFS repository. Nothing leaves your machine until the upload.

## Use in GitHub Actions

```yaml
- uses: actions/checkout@v4
- uses: minpinme/minpin-deploy@v1
  id: deploy
  with:
    path: dist
    token: ${{ secrets.MINPIN_TOKEN }}
    ipns-name: k51...
- run: echo "Deployed ${{ steps.deploy.outputs.url }}"
```

The action installs a pinned Kubo release, checks it against a SHA-256 value stored in the action, and runs the command line tool straight from the action's own files (it uses only the Python standard library, so nothing is installed from PyPI). It uses no other actions. The `ipfs` child processes run without the token or other CI credentials in their environment. The tool refuses to deploy a directory that contains a `.git` entry, so a repository checkout is never published by accident. The API token is masked in the log and is passed to the tool through the environment only.

### Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `path` | Yes | | Directory to deploy, such as your build output. A directory with a `.git` entry anywhere inside is refused. |
| `token` | Yes | | API token with the `pinning:write` scope. Store it as a secret. |
| `api-url` | No | `https://pinning.minpin.me/api/v1` | Pinning API base URL. |
| `ipns-name` | No | empty | Custodial IPNS name (`k51...`) to point at the new root. |
| `kubo-version` | No | `0.43.2` | Kubo version to install. Only versions whose checksum is pinned in the action work. |

### Outputs

| Output | Description |
|---|---|
| `cid` | Root CID of the deployed directory. |
| `url` | Gateway URL, `https://<cid>.minpin.dev/`. |
| `dnslink` | DNSLink TXT record value: `dnslink=/ipfs/<cid>`, or `dnslink=/ipns/<name>` when `ipns-name` is set. |

## Use on the Command Line

Install [Kubo](https://docs.ipfs.tech/install/command-line/) so that `ipfs` is on your path, then install the tool with Python 3.10 or later. The tool refuses a directory that contains a `.git` entry anywhere inside it.

```sh
pip install git+https://github.com/minpinme/minpin-deploy@v1
export MINPIN_TOKEN=...   # your API token
minpin-deploy ./dist --ipns-name k51...
```

The token is read from `MINPIN_TOKEN` only. There is no option for it, so it never appears in your shell history or process list.

| Option | Description |
|---|---|
| `--api-url URL` | Pinning API base URL. Must be `https`, except for a loopback address. |
| `--ipns-name NAME` | Custodial IPNS name to point at the new root. |
| `--ipfs-bin PATH` | Path to the `ipfs` program, if it is not on your path. |

Output:

```
cid: bafy...
url: https://bafy....minpin.dev/
dnslink: dnslink=/ipfs/bafy...
```

Inside GitHub Actions the tool also appends `cid`, `url`, and `dnslink` to `$GITHUB_OUTPUT`.

Hidden files, such as `.well-known/`, are included in the build. Point the tool at your build output, not at a project root.

## Limits and Behavior

- **100 MB limit.** The CAR file may be at most 100 MB (100,000,000 bytes). The tool refuses a larger file before it uploads anything. Split the content into smaller directories, or pin it by CID instead.
- **Busy servers.** The tool retries a 429 or 503 answer a few times, waiting as long as the `Retry-After` header says (never more than 60 seconds), then gives up.
- **No redirects.** The tool never follows a redirect, so your API token cannot be sent to another host.
- **Propagation.** An IPNS name change can take up to about 120 seconds to show on the gateway. The CID URL works as soon as the upload finishes.
- **DNSLink.** Publish the `dnslink` value as a TXT record at `_dnslink.<your domain>`.

## Exit Codes

| Code | Meaning |
|---|---|
| 0 | Deployed. |
| 2 | Bad usage: missing `MINPIN_TOKEN`, bad directory, bad `--api-url`, or bad `--ipns-name`. |
| 3 | The Kubo build failed or `ipfs` was not found. |
| 4 | The CAR file is over 100 MB. |
| 5 | The API token was refused (401 or 403). |
| 6 | The API refused the request (400, 404, 409, 411, or 415). The message names the reason. |
| 7 | The server stayed busy (429 or 503) after retries. |
| 8 | The pinning cluster failed (502) or answered unexpectedly. |
| 9 | The API could not be reached. |

## Development

```sh
pip install pytest pytest-cov pytest-timeout
pytest
```

The tests fake `ipfs` and the HTTP server, so they need neither Kubo nor a network.
