#!/usr/bin/env bash
# Back up everything Squads needs to come back: the registry, the config and secrets, the files sent
# in squad rooms, the Matrix database and the Caddy CA. Tuwunel is stopped for a few seconds for a
# consistent copy of its database. Run by `squads backup` (nightly: squads-backup.timer), which
# passes in the environment:
#   SQUADS_STACK, SQUADS_STATE   the stack's shipped files and this machine's (secrets, registration)
#   SQUADS_CONFIG, SQUADS_ENV    Squads core's config, and this machine's settings file
#   SQUADS_DATA                  Squads core's data folder (registry.sqlite, matrix-state.json)
#   SQUADS_FILES                 the files folders, one per line (the primary's, and each rooted Tokenia's)
#   SQUADS_PYTHON                the Python Squads runs with
#   SQUADS_BACKUPS, SQUADS_BACKUPS_KEEP   where backups go, and how many to keep
set -euo pipefail
umask 077

STACK="${SQUADS_STACK:?run this with squads backup}"
STATE="${SQUADS_STATE:?run this with squads backup}"
DATA="${SQUADS_DATA:?}" CONFIG="${SQUADS_CONFIG:?}" PY="${SQUADS_PYTHON:-python3}"
DEST_ROOT="${SQUADS_BACKUPS:-$HOME/.local/share/squads-backups}"
KEEP="${SQUADS_BACKUPS_KEEP:-14}"
case "$KEEP" in ''|*[!0-9]*|0) echo "SQUADS_BACKUPS_KEEP must be 1 or more (it's '$KEEP')" >&2; exit 2;; esac
[ -f "$DATA/registry.sqlite" ] || { echo "No registry at $DATA/registry.sqlite: nothing to back up" >&2; exit 2; }
ALPINE=alpine:3.24  # the helper that reads and writes Docker volumes; pinned like the stack's images
dc() { docker compose -f "$STACK/docker-compose.yml" --project-directory "$STATE" "$@"; }
FINAL="$DEST_ROOT/$(date +%Y%m%d-%H%M%S)"
DEST="$FINAL.partial"  # renamed to $FINAL only once everything is in it
rm -rf "$DEST_ROOT"/*.partial  # what a failed run left
mkdir -p "$DEST"

# The registry, copied consistently while Squads core runs (SQLite's online backup).
"$PY" -I -c '
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()' "$DATA/registry.sqlite" "$DEST/registry.sqlite"
cp -p "$DATA/matrix-state.json" "$DEST/" 2>/dev/null || true
# Squads' own copies of shared documents (the ones it trusts, apart from the bots' working copies).
[ ! -d "$DATA/docs" ] || tar -czf "$DEST/docs.tgz" -C "$DATA" docs

# Config and secrets: tokens, the registration token, the appservice registration, the settings.
cp -p "$CONFIG" "$DEST/core.toml"
[ ! -f "${SQUADS_ENV:-}" ] || cp -p "$SQUADS_ENV" "$DEST/env"
tar -czf "$DEST/matrix-secrets.tgz" -C "$STATE" $(cd "$STATE" && ls -d secrets appservices 2>/dev/null)

# The files the user sent in squad rooms (each squad's folder), wherever they're kept.
n=0
while IFS= read -r folder; do
  [ -n "$folder" ] && [ -d "$folder" ] || continue
  n=$((n + 1)); tar -czf "$DEST/files-$n.tgz" -C "$(dirname "$folder")" "$(basename "$folder")"
  echo "$folder" >> "$DEST/files.txt"
done <<< "${SQUADS_FILES:-}"

# Docker volumes. Tuwunel stops for a few seconds so its database is copied in a consistent state.
volume() {  # volume <name> <file>
  docker run --rm -v "$1:/v:ro" -v "$DEST:/out" "$ALPINE" tar -czf "/out/$2" -C /v .
}
volume squads_caddy-data caddy-data.tgz           # the CA: losing it means re-trusting every device
dc stop tuwunel >/dev/null 2>&1
trap 'dc start tuwunel >/dev/null 2>&1' EXIT
volume squads_tuwunel-db tuwunel-db.tgz
dc start tuwunel >/dev/null 2>&1
trap - EXIT

# The copies are owned by root inside the container's output; make them ours and private.
docker run --rm -v "$DEST:/out" "$ALPINE" chown -R "$(id -u):$(id -g)" /out
chmod -R go-rwx "$DEST"

mv "$DEST" "$FINAL"

# Keep the newest $KEEP finished backups (a failed run's .partial folder never counts).
find "$DEST_ROOT" -mindepth 1 -maxdepth 1 -type d -name '2*[0-9]' -print0 | sort -z | head -z -n -"$KEEP" | xargs -0r rm -rf --

echo "Backed up to $FINAL ($(du -sh "$FINAL" | cut -f1))"
