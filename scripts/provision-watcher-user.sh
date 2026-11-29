#!/bin/sh
set -eu

: "${WATCHER_UID:?}"
: "${WATCHER_GID:?}"
: "${DOCKER_GID:?}"

addgroup -g "$WATCHER_GID" -S watcher
addgroup -g "$DOCKER_GID" -S docker
adduser -S -D -H -u "$WATCHER_UID" -G watcher watcher
addgroup watcher docker
