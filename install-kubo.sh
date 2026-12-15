#!/usr/bin/env bash
# Install a pinned Kubo release for the deploy action.
#
# The SHA-256 values below are pinned in this repository, so a download is
# trusted only if it matches a checksum that was reviewed here. No checksum is
# fetched at run time. The hash is the trust anchor, so the download source does
# not matter for security: GitHub releases are tried first, dist.ipfs.tech is
# the fallback, and the same check runs on whichever one answered. To support a
# new Kubo version, add its hashes below.
#
# Environment: KUBO_VERSION (for example 0.43.2). Appends the install
# directory to GITHUB_PATH when that is set.
set -euo pipefail

version="${KUBO_VERSION:?KUBO_VERSION is required}"
version="${version#v}"

case "$(uname -m)" in
  x86_64 | amd64) arch=amd64 ;;
  aarch64 | arm64) arch=arm64 ;;
  *)
    echo "Unsupported CPU architecture: $(uname -m)" >&2
    exit 1
    ;;
esac

case "${version}-${arch}" in
  0.43.2-amd64) sha256=94b3199660350530438be8bebf51e1e995d0bfae57184294c2f35b9a128378ca ;;
  0.43.2-arm64) sha256=5a9115f2d2ce64c60c3a9d0743c3e47d723bcd9b0fff76af730eab0b49c0be62 ;;
  *)
    echo "Kubo ${version} for ${arch} has no pinned checksum in this action." >&2
    echo "Use a kubo-version this action pins (0.43.2), or upgrade the action." >&2
    exit 1
    ;;
esac

if [ "$(uname -s)" != "Linux" ]; then
  echo "This action installs Kubo for Linux runners only." >&2
  exit 1
fi

work="$(mktemp -d)"
archive="${work}/kubo.tar.gz"
tarball="kubo_v${version}_linux-${arch}.tar.gz"
github_url="https://github.com/ipfs/kubo/releases/download/v${version}/${tarball}"
dist_url="https://dist.ipfs.tech/kubo/v${version}/${tarball}"
url="$github_url"

fetch() {
  curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
    --connect-timeout 20 --retry 3 --output "$archive" "$1"
}

fetch "$github_url" || {
  echo "GitHub releases did not answer; trying dist.ipfs.tech." >&2
  url="$dist_url"
  fetch "$dist_url"
}
echo "${sha256}  ${archive}" | sha256sum --check --status || {
  echo "Checksum mismatch for ${url}; refusing to use it." >&2
  exit 1
}

tar --extract --gzip --file "$archive" --directory "$work" kubo/ipfs
install_dir="${RUNNER_TEMP:-$work}/kubo-${version}"
mkdir -p "$install_dir"
mv "${work}/kubo/ipfs" "${install_dir}/ipfs"
if [ -n "${GITHUB_PATH:-}" ]; then
  echo "$install_dir" >> "$GITHUB_PATH"
fi
echo "Installed Kubo ${version} to ${install_dir}"
