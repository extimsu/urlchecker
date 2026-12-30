#!/bin/sh
# Installs the Blood toolchain this project is pinned to into DIR (default /opt/blood).
# To upgrade: change `toolchain` in package.blood and the checksums here, from the SHA256SUMS.txt
# of the release.
set -eu
dir=${1:-/opt/blood}
version=$(sed -n 's/^ *toolchain: "\(.*\)"$/\1/p' "$(dirname "$0")/../package.blood")
case "$version $(uname -sm)" in
    "0.0.28 Linux x86_64") platform=linux-x86_64 sha=6722f48ec0407017595c0539682077132385607710f1657e3766884a6483365b ;;
    "0.0.28 Linux aarch64") platform=linux-arm64 sha=657610f36a2c0b04148a651f2f1308f58ef304e11f2991a4b7e0ad2207db1bce ;;
    "0.0.28 Darwin arm64") platform=macos-arm64 sha=67037f4b13d6e8eacfd9f320dac2a02f9f6fe393263bed06d02ba281db2d9ee1 ;;
    *) echo "no pinned Blood $version for $(uname -sm)" >&2; exit 1 ;;
esac
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL --retry 3 -o "$tmp/blood.tgz" \
    "https://github.com/anomalyco/blood/releases/download/v$version/blood-$version-$platform.tar.gz"
if command -v sha256sum >/dev/null; then sum=$(sha256sum "$tmp/blood.tgz"); else sum=$(shasum -a 256 "$tmp/blood.tgz"); fi
[ "${sum%% *}" = "$sha" ] || { echo "checksum mismatch for Blood $version" >&2; exit 1; }
mkdir -p "$dir"
tar xzf "$tmp/blood.tgz" -C "$dir"
