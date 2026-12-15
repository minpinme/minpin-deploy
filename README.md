# MinPin Deploy

Deploy a directory to [MinPin](https://minpin.me) pinning from a terminal or a GitHub workflow. `minpin-deploy` packs the directory into a CAR file with [Kubo](https://github.com/ipfs/kubo), uploads it, and prints the root CID, the gateway URL, and the DNSLink value for your domain.

The build runs offline in a throwaway IPFS repository. Nothing leaves your machine until the upload.

`minpin-deploy` uploads through the pinning API's chunked, resumable uploads (`/uploads`).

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
| `token` | Yes | | MinPin pinning API token from the dashboard, or a login resource token carrying `pinning:write`. Store it as a secret. |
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

- **No size cap in the tool.** The tool uploads a CAR file of any size. The server refuses one that would pass your storage limit (409), is larger than it can take (413), or has no staging space (507).
- **Chunked upload.** The tool opens an upload, sends the CAR file in pieces of the size the server chooses, reading each piece from disk as it goes, then waits up to 30 minutes for the server to pin it. If anything fails before the upload is complete, the tool cancels it, so the storage it reserved is freed at once.
- **Resume.** A piece that fails in passing (no answer, 429, or a 5xx other than 507) is sent again, up to five tries with growing waits. Before each retry the tool asks the server which pieces it already holds, and skips one that arrived.
- **Busy servers.** The tool retries a 429 or 503 answer a few times, waiting as long as the `Retry-After` header says (never more than 60 seconds), then gives up.
- **Storage.** The server refuses an upload that would pass your storage limit or your free shared storage; the message gives the sizes in binary units (MiB, GiB).
- **No redirects.** The tool never follows a redirect, so your API token cannot be sent to another host.
- **Propagation.** An IPNS name change can take up to about 120 seconds to show on the gateway. The CID URL works as soon as the upload finishes.
- **DNSLink.** Publish the `dnslink` value as a TXT record at `_dnslink.<your domain>`.

## Exit Codes

| Code | Meaning |
|---|---|
| 0 | Deployed. |
| 2 | Bad usage: missing `MINPIN_TOKEN`, bad directory, bad `--api-url`, or bad `--ipns-name`. |
| 3 | The Kubo build failed or `ipfs` was not found. |
| 4 | The CAR file is larger than the server can take (413). |
| 5 | The API token was refused (401 or 403). |
| 6 | The API refused the request (400, 404, 409, or 410), for example a storage limit, an expired upload, or a wrong `--api-url`. The message names the reason. |
| 7 | The server stayed busy (429 or 503) after retries, or has no room to stage the upload now (507). |
| 8 | The pinning cluster failed (502), could not pin the upload, did not pin it within 30 minutes, or answered unexpectedly. |
| 9 | The API could not be reached. |

## Development

```sh
pip install pytest pytest-cov pytest-timeout
pytest
```

The tests fake `ipfs` and the HTTP server, so they need neither Kubo nor a network.
