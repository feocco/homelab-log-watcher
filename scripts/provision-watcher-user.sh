#!/bin/sh
set -eu

: "${WATCHER_UID:?}"
: "${WATCHER_GID:?}"
: "${DOCKER_GID:?}"

group_name_for_gid() {
  awk -F: -v gid="$1" '$3 == gid { print $1; exit }' /etc/group
}

user_name_for_uid() {
  awk -F: -v uid="$1" '$3 == uid { print $1; exit }' /etc/passwd
}

in_group() {
  awk -F: -v name="$1" -v user="$2" '
    $1 == name {
      n = split($4, members, ",")
      for (i = 1; i <= n; i++) if (members[i] == user) found = 1
    }
    END { exit found ? 0 : 1 }
  ' /etc/group
}

watcher_group=$(group_name_for_gid "$WATCHER_GID")
if [ -z "$watcher_group" ]; then
  addgroup -g "$WATCHER_GID" -S watcher
  watcher_group=watcher
fi

watcher_user=$(user_name_for_uid "$WATCHER_UID")
if [ -z "$watcher_user" ]; then
  adduser -S -D -H -u "$WATCHER_UID" -G "$watcher_group" watcher
  watcher_user=watcher
fi

docker_group=$(group_name_for_gid "$DOCKER_GID")
if [ -z "$docker_group" ]; then
  addgroup -g "$DOCKER_GID" -S docker
  docker_group=docker
fi

primary_gid=$(awk -F: -v user="$watcher_user" '$1 == user { print $4; exit }' /etc/passwd)
if [ "$primary_gid" != "$DOCKER_GID" ] && ! in_group "$docker_group" "$watcher_user"; then
  addgroup "$watcher_user" "$docker_group"
fi
