# Sourced only by start.sh under the selected instance's lifecycle locks.
snapshot_operator() {
  command -v python3 >/dev/null 2>&1 || fail "Python 3 with sqlite3 is required to provision snapshots"
  python3 -I "$ROOT_DIR/dev/sqlite-snapshots.py" "$SCHEMII_PRIMARY_WORKTREE_ROOT" "$instance_name" "$@"
}

snapshot_manage() {
  local mounted
  # Include stopped/restarting containers. A normal launch without the
  # overlay (or isolated --stop) removes the old application and its handles.
  if [[ "$1" != --snapshot-list ]]; then
    mounted="$(docker ps --all --quiet \
      --filter "label=com.docker.compose.project=$SCHEMII_STACK_PROJECT" \
      --filter label=com.docker.compose.service=schemii \
      --filter label=org.schemii.sqlite-snapshots=enabled)" ||
      fail "could not verify that snapshots are offline"
    [[ -z "$mounted" ]] || fail "disable snapshots with a normal start without --sqlite-snapshots before changing this set"
  fi
  snapshot_operator "$@"
}

snapshot_prepare() {
  # Both values are computed from the selected registration. Never pass
  # through caller-supplied mount paths or supplementary groups.
  SCHEMII_SNAPSHOT_DIRECTORY="$(snapshot_operator --mount)" || fail "could not verify the SQLite snapshot set"
  snapshot_mount_identity="$(snapshot_identity)" || fail "could not identify the SQLite snapshot mount"
  SCHEMII_SNAPSHOT_READER_GID="${snapshot_mount_identity%%:*}"
  export SCHEMII_SNAPSHOT_DIRECTORY SCHEMII_SNAPSHOT_READER_GID
}

snapshot_identity() {
  local root="$SCHEMII_SNAPSHOT_DIRECTORY"
  [[ "$root" == /* && -d "$root" && "$(realpath -e -- "$root")" == "$root" ]] || return 1
  stat -c '%g:%d:%i:%z' -- "$root" "$root/manifest.json"
}

snapshot_check_identity() {
  local current
  current="$(snapshot_identity)" && [[ "$current" == "$snapshot_mount_identity" ]] ||
    fail "the SQLite snapshot mount changed during startup"
}

snapshot_probe_image() {
  # Test the new image with its actual bind, uid and tmpfs before replacing
  # the healthy application. This one-off must never bring up dependencies.
  snapshot_check_identity
  if ! docker "${compose_args[@]}" run --rm --no-deps -T schemii python -m schemii.common.sqlite.preflight snapshots
  then
    fail "SQLite image preflight failed; the running deployment was left unchanged"
  fi
  snapshot_check_identity
}
