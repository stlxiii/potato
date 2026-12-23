#!/bin/sh
# Builds potato from this repo as potato:dev and (re)creates the potato-dev container: no password,
# a Dev badge, the test folder writable and any real media folders read-only. potato:dev also has
# pytest and Playwright (dev/Dockerfile), which the published image leaves out.
# Paths and port come from dev/dev.env (see dev/dev.env.example).
set -e
cd "$(dirname "$0")/.."
. ./dev/load-env.sh
set -- -v "$POTATO_DEV_MOCK:/data/$(basename "$POTATO_DEV_MOCK")" \
  -v "$POTATO_DEV_CONFIG:/config" -v "$POTATO_DEV_CONFIG/work:/work"
for d in $POTATO_DEV_READONLY; do set -- "$@" -v "$d:/data/$(basename "$d"):ro"; done
[ -n "$POTATO_DEV_DEVICE" ] && set -- "$@" --device "$POTATO_DEV_DEVICE"
docker build -q --label potato.dev=1 -t potato:dev-base .
docker build -q --label potato.dev=1 -f dev/Dockerfile -t potato:dev .
docker rm -f potato-dev >/dev/null 2>&1 || true
docker run -d --name potato-dev --restart unless-stopped \
  --label "net.unraid.docker.webui=http://[IP]:[PORT:5000]/" \
  -e POTATO_DEV=1 -e TZ="${POTATO_DEV_TZ:-UTC}" -p "${POTATO_DEV_PORT:-8384}:5000" \
  "$@" potato:dev
docker image prune -f --filter label=potato.dev=1 >/dev/null
