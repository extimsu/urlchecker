#!/bin/sh
# Builds the release binary at OUT with the version stamped in. Reads VERSION, COMMIT and DATE.
set -eu
out=$1
root=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p "$(dirname "$out")"
out=$(cd "$(dirname "$out")" && pwd)/$(basename "$out")
# Stamp a copy, so that the working tree stays clean.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp -R "$root/src" "$root/native" "$root/package.blood" "$root/package.lock" "$tmp/"
stamp() {
    case "$2" in *[!A-Za-z0-9._:+-]*) echo "bad $1: $2" >&2; exit 1 ;; esac
    sed "s/^pub const $1: str = .*/pub const $1: str = \"$2\"/" "$tmp/src/version.blood" > "$tmp/v"
    mv "$tmp/v" "$tmp/src/version.blood"
}
stamp VERSION "${VERSION:-dev}"
stamp COMMIT "${COMMIT:-unknown}"
stamp BUILD_DATE "${DATE:-unknown}"
case "$(uname -m)" in x86_64) arch=amd64 ;; aarch64 | arm64) arch=arm64 ;; *) arch=$(uname -m) ;; esac
stamp ARCH "$arch"
stamp BLOOD "$(sed -n 's/^ *toolchain: "\(.*\)"$/\1/p' "$root/package.blood")"
cd "$tmp"
blood pkg fetch
# Without this the binary would need AVX2 on x86-64.
BLOOD_CPU=${BLOOD_CPU:-generic} blood build --frozen --release -o "$out"
