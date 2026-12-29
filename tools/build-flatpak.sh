#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ID=io.github.kk_2227.Navskel
OUT="$ROOT/dist/flatpak"
VERSION="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$ROOT/pyproject.toml")"
export SOURCE_DATE_EPOCH="$(git -C "$ROOT" log -1 --format=%ct)"

rm -rf "$OUT/source" "$OUT/build" "$OUT/repo"
mkdir -p "$OUT/source"
git -C "$ROOT" archive HEAD src data locale packaging/flatpak LICENSE | tar -x -C "$OUT/source"

flatpak-builder --user --force-clean --disable-rofiles-fuse \
    --state-dir="$OUT/state" --repo="$OUT/repo" --default-branch=stable \
    "$OUT/build" "$ROOT/packaging/flatpak/$ID.yml"
flatpak build-bundle "$OUT/repo" "$OUT/navskel-$VERSION-x86_64.flatpak" "$ID" stable \
    --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo
sha256sum "$OUT/navskel-$VERSION-x86_64.flatpak"
