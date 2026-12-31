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
    name: ${{ github.ref_name }}
- run: echo "Deployed ${{ steps.deploy.outputs.url }}"
```

The action installs a pinned Kubo release, checks it against a SHA-256 value stored in the action, and runs the command line tool straight from the action's own files (it uses only the Python standard library, so nothing is installed from PyPI). It uses no other actions. The `ipfs` child processes run without the token or other CI credentials in their environment. The tool refuses to deploy a directory that contains a `.git` entry, so a repository checkout is never published by accident. The API token is masked in the log and is passed to the tool through the environment only.

### Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `path` | Yes | | Directory to deploy, such as your build output. A directory with a `.git` entry anywhere inside is refused. |
| `token` | Yes | | MinPin pinning API token from the dashboard, or a login resource token carrying `pinning:write`. Store it as a secret. |
| `api-url` | No | `https://pinning.minpin.me/api/v2` | Pinning API base URL. A `/api/v1` URL works too. |
| `ipns-name` | No | empty | Custodial IPNS name (`k51...`) to point at the new root. |
| `name` | No | empty | Name shown for the pin, up to 255 characters, with no control characters. |
| `prune-prefix` | No | empty | Mark superseded deployments whose pin name starts with this text, and delete them later. Marking renames the pin. Empty changes nothing. See [Delete Superseded Deployments](#delete-superseded-deployments). |
| `prune-keep` | No | `1` | How many superseded deployments to keep. |
| `prune-min-age-hours` | No | `48` | Keep a deployment marked superseded less than this many hours ago. Use at least your IPNS name's record lifetime. |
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
| `--api-url URL` | Pinning API base URL. The default is `https://pinning.minpin.me/api/v2`, and a `/api/v1` URL works too. Must be `https`, except for a loopback address. |
| `--ipns-name NAME` | Custodial IPNS name to point at the new root. |
| `--name NAME` | Name shown for the pin, up to 255 characters, with no control characters. Write `--name=NAME` if it begins with `-`. |
| `--prune-prefix TEXT` | Mark superseded deployments whose pin name starts with this text, and delete them later. Marking renames the pin. Needs `--name` and `--ipns-name`. |
| `--prune-keep COUNT` | How many superseded deployments to keep. The default is 1. |
| `--prune-min-age-hours HOURS` | Keep a deployment marked superseded less than this many hours ago. Use at least your IPNS name's record lifetime. The default is 48. |
| `--ipfs-bin PATH` | Path to the `ipfs` program, if it is not on your path. |

Output:

```
cid: bafy...
url: https://bafy....minpin.dev/
dnslink: dnslink=/ipfs/bafy...
```

Inside GitHub Actions the tool also appends `cid`, `url`, and `dnslink` to `$GITHUB_OUTPUT`.

Hidden files, such as `.well-known/`, are included in the build. Point the tool at your build output, not at a project root.

## Delete Superseded Deployments

Each deploy adds a pin, and old pins count toward your storage until you delete them. Set a prefix, and after each successful deploy the tool marks the deployments it replaced and deletes those marked long enough ago:

```yaml
- uses: minpinme/minpin-deploy@v1
  with:
    path: dist
    token: ${{ secrets.MINPIN_TOKEN }}
    ipns-name: k51...
    name: site-${{ github.sha }}
    prune-prefix: site-
```

**Your pins get renamed.** The tool adds the time a deployment was superseded to the end of its pin's name, such as `site-1a2b3c (superseded 2026-12-25T10:00:00Z)`. It reads that time back on later deploys, so do not edit it, except as [How the Time Is Written](#how-the-time-is-written) says. It removes the time from a deployment that your name was moved back to. The first deploy with a prefix only marks pins and deletes nothing.

**Deleting a pin cannot be undone.** Choose a prefix that only this site's deployments use. The tool treats every pin whose name starts with it as a deployment of this site, however the pin was made.

A pin is deleted only when all of these are true:

- Its name starts with the prefix, matching case. A pin without a name is never deleted.
- It is older than the new pin, and it holds a different CID.
- It is outside the superseded deployments you keep (`prune-keep`).
- It was not the deployment your IPNS name pointed at just before this deploy.
- Its name carries a superseded time at least `prune-min-age-hours` before the new pin was made. A pin without a readable time is never deleted.
- Before the name moved, the tool could read what it pointed at, and could remove the superseded time from every pin of that deployment.

### Choose the Minimum Age

Set `prune-min-age-hours` to at least your IPNS name's `record_lifetime`. Resolvers (the software that looks up IPNS names) may keep using the old record until it expires. A visitor behind one of them still needs the old deployment. The lifetime can be from 24 hours to 365 days, and is 48 hours by default, like `prune-min-age-hours`. The API gives it in seconds at `/api/v2/names/<name>`.

### How the Time Is Written

The time comes from the `Date` header of the server's answer to the name update, plus one second because the header leaves out fractions. If the new pin was made later than that by the server's clock, that time is used instead. Your runner's clock plays no part.

Just before it moves the name, the tool removes the superseded time, if there is one, from every pin of the deployment the name points at. That deployment is live, so an old time on it is wrong. If the run then stops before it marks the pin, the pin has no time and is kept until a later deploy marks it with its own, later time.

What else to know:

- **Identical builds.** Pins with the same CID are one deployment and use one place in `prune-keep`. They are kept or deleted together, by the newest superseded time among them. If any of them has no superseded time, none is deleted. Deploying old content again therefore keeps its older pins until it is superseded again.
- **Kept deployments.** The deployment your name pointed at just before this deploy takes the first place in `prune-keep`. The rest go to those with the latest superseded times. Deployments with the same time are kept together, so more than `prune-keep` may stay.
- **Unfinished pins.** Only a deployment that reached the `pinned` status uses a place in `prune-keep`, so a failed one never pushes out the last good one.
- **An IPNS name is required.** Without `ipns-name`, nothing tells the tool that visitors have moved to the new deployment, so it refuses the prefix. It also refuses a prefix that `name` does not start with. Both stop the run before the build.
- **Failed name updates.** If a deploy pinned its files but the name update failed, nothing is marked or deleted in that run. The deployment that was live may have lost an old superseded time, which only keeps it longer. The next deploy that prunes marks the pins that are then superseded and have no time. The pin of the failed deploy is one of them, unless the name points at it by then, and it can then use a place in `prune-keep`.
- **Moving the name by hand.** You can point the name back at an older deployment. The next deploy sees that it is live, removes its old superseded time, and writes a new one after the name has moved. A deploy without `prune-prefix` also counts as a move by hand: it moves the name, but removes no superseded time and writes none. A deployment that was live can keep its old time and be deleted early when:
  - You move the name by hand more than once between successful deploys that prune. The tool sees only the last move, not a deployment that was live in between.
  - A deploy warns that it could not remove old superseded times, and then it also fails, is canceled, or warns that it could not mark a pin or that pruning stopped.

  If that happens, before you deploy again, remove the ` (superseded ...)` ending from the name of any pin that was live.
- **Names that hide what is live.** If the name's value cannot be read, or is another IPNS name or a CID the tool cannot compare, any deployment may be live. The tool then removes the superseded time from all of them before the name moves, gives all of them a new one after, and deletes nothing in that run.
- **Long names.** The superseded time adds 34 characters, and a pin name can hold 255. A pin whose name is longer than 221 characters is not marked, so it is never deleted. The tool prints a warning for it.
- **Pruning never fails a deploy.** Any problem is printed as a warning and the exit code stays 0. If old superseded times could not be removed before the name moves, the name still moves, superseded pins are still marked, and nothing is deleted in that run. That step waits at most two minutes in all for a busy server. Marking and deleting come last. If the time of the name's update, the full list of pins, or a pin's creation time cannot be read then, nothing is marked or deleted. A pin that could not be marked or deleted is left for the next deploy.
- **One change at a time.** Do not run two deploys of the same site at once, and do not move the name by hand while a deploy runs: the tool may then delete a deployment that was just live. In GitHub Actions, use a `concurrency` group.
- **Where pins are listed.** The tool uses the IPFS Pinning Service API (`/pins`) on the host of `api-url`, in the place of its `/api/v2` or `/api/v1` ending, or at the root of the host when there is neither.

The output ends with the number of pins deleted, such as `pruned: 2`.

## Limits and Behavior

- **No size cap in the tool.** The tool uploads a CAR file of any size. The server refuses one that would pass your storage limit (409), is larger than it can take (413), or has no staging space (507).
- **Chunked upload.** The tool opens an upload, sends the CAR file in pieces of the size the server chooses, reading each piece from disk as it goes, then polls for about 30 minutes for the server to pin it. If anything fails before the upload is complete, the tool cancels it, so the storage it reserved is freed at once.
- **Resume.** A piece that fails in passing (no answer, 429, or a 5xx other than 507) is sent again, up to five tries with growing waits. Before each retry the tool asks the server which pieces it already holds, and skips one that arrived. The calls that complete a file and seal the upload are sent again the same way when their answer is lost; if sealing still gets no clear answer, or is refused after an earlier try failed, the tool never cancels the upload. It asks the server for the upload's state: it waits for the pin when the server sealed it, and seals it again when it is still open. When the state cannot be read, the tool stops, names the upload, and asks you to check the dashboard; an upload that was never sealed expires on its own.
- **Busy servers.** The tool retries a 429 or 503 answer a few times, waiting as long as the `Retry-After` header says (never more than 60 seconds), then gives up.
- **Storage.** The server refuses an upload that would pass your storage limit or your unused storage; the message gives the sizes in binary units (MiB, GiB).
- **No redirects.** The tool never follows a redirect, so your API token cannot be sent to another host.
- **Propagation.** An IPNS name change can take up to about 120 seconds to show on the gateway. The CID URL works as soon as the upload finishes.
- **DNSLink.** Publish the `dnslink` value as a TXT record at `_dnslink.<your domain>`.

## Exit Codes

| Code | Meaning |
|---|---|
| 0 | Deployed. A pruning problem is only a warning. |
| 2 | Bad usage: missing `MINPIN_TOKEN`, bad directory, bad `--api-url`, bad `--ipns-name`, bad `--name`, or bad pruning options. |
| 3 | The Kubo build failed or `ipfs` was not found. |
| 4 | The CAR file is larger than the server can take (413). |
| 5 | The API token was refused (401 or 403). |
| 6 | The API refused the request (400, 404, 409, or 410, or a 403 saying an IPNS name needs a paid plan), for example a storage limit, an expired upload, or a wrong `--api-url`. The message gives the reason. |
| 7 | The server stayed busy (429 or 503) after retries, or has no room to stage the upload now (507). |
| 8 | The pinning cluster failed (502), could not pin the upload, did not pin it after about 30 minutes of polling, or answered unexpectedly. |
| 9 | The API could not be reached, or the tool could not tell whether the server sealed the upload. The message names the upload in that case. |

## Development

```sh
pip install pytest pytest-cov pytest-timeout
pytest
```

The tests fake `ipfs` and the HTTP server, so they need neither Kubo nor a network.
