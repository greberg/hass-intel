#!/usr/bin/env bash
# Publishes the Lovelace card to the public HACS repo (greberg/hass-intel-timeline-card).
# The card is edited here, in hass_intel/static/; this copies it over, commits and makes a
# GitHub release, which HACS offers as an update.
#   deploy/release-card.sh 0.4.1 "What changed"
set -euo pipefail
version=${1:?usage: release-card.sh <version> [notes]}
notes=${2:-"Version $version"}
root=$(cd "$(dirname "$0")/.." && pwd)
card_repo=${CARD_REPO:-$root/../hass-intel-timeline-card}
file=hass-intel-timeline-card.js

sed -i.bak "s/^const CARD_VERSION = \".*\";/const CARD_VERSION = \"$version\";/" "$root/hass_intel/static/$file"
rm -f "$root/hass_intel/static/$file.bak"
cp "$root/hass_intel/static/$file" "$card_repo/$file"
cd "$card_repo"
git add "$file"
git commit -m "Card $version"
git push
gh release create "v$version" "$file" --title "v$version" --notes "$notes"
