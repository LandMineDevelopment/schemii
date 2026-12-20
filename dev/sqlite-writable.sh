# Sourced only by start.sh under the selected instance's lifecycle locks.
writable_operator() {
  command -v python3 >/dev/null 2>&1 || fail "Python 3 with sqlite3 is required for writable SQLite storage"
  python3 -I "$ROOT_DIR/dev/sqlite-writable.py" "$SCHEMII_PRIMARY_WORKTREE_ROOT" "$instance_name" "$@"
}

writable_check_paths() {
  local storage="$SCHEMII_PRIMARY_WORKTREE_ROOT/.schemii/sqlite-writable" path resolved
  local -a paths=("$SCHEMII_LAUNCH_LOCK_FILE")
  if (( sqlite_writable )); then
    paths+=("$SCHEMII_SECRET_DIRECTORY" "$SCHEMII_TLS_DIRECTORY" "$SCHEMII_QA_STATE_DIRECTORY"
            "$SCHEMII_RUNTIME_RECEIPT" "${SCHEMII_START_TIMING_FILE-}")
  elif [[ "${1-}" == --writable-add ]]; then
    [[ "$2" == /* && -f "$2" && ! -L "$2" && ! "$2" -ef "$SCHEMII_LAUNCH_LOCK_FILE" ]] ||
      fail "use a separate existing absolute SQLite file for --writable-add"
  fi
  for path in "${paths[@]}"; do
    [[ -n "$path" ]] || continue
    resolved="$(realpath -m -- "$path")" || fail "could not identify writable SQLite state"
    [[ "$resolved/" != "$storage/"* ]] || fail "keep launcher state outside writable SQLite storage"
  done
}

writable_manage() {
  local mounted
  if [[ "$1" != --writable-list ]]; then
    # A stopped or restarting service still retains the bind.
    mounted="$(docker ps --all --quiet \
      --filter "label=com.docker.compose.project=$SCHEMII_STACK_PROJECT" \
      --filter label=com.docker.compose.service=schemii \
      --filter label=org.schemii.sqlite-writable=enabled)" ||
      fail "could not verify that writable SQLite storage is offline"
    [[ -z "$mounted" ]] || fail "start without --sqlite-writable before changing writable SQLite storage"
  fi
  writable_operator "$@"
}

writable_prepare() {
  writable_selection="$(writable_operator --mount)" || fail "could not verify writable SQLite storage"
  IFS=$'\t' read -r SCHEMII_WRITABLE_GID SCHEMII_SQLITE_WRITABLE_PIN SCHEMII_WRITABLE_DIRECTORY <<< "$writable_selection"
  [[ "$SCHEMII_WRITABLE_GID" =~ ^[0-9]+$ && "$SCHEMII_SQLITE_WRITABLE_PIN" =~ ^[0-9a-f]{64}$ &&
     "$SCHEMII_WRITABLE_DIRECTORY" == /* ]] || fail "invalid writable SQLite selection"
  export SCHEMII_WRITABLE_DIRECTORY SCHEMII_WRITABLE_GID SCHEMII_SQLITE_WRITABLE_PIN
}

writable_check_identity() {
  local current
  current="$(writable_operator --mount)" && [[ "$current" == "$writable_selection" ]] ||
    fail "writable SQLite storage changed during startup"
}

writable_probe_image() {
  writable_check_identity
  if ! docker "${compose_args[@]}" run --rm --no-deps -T schemii python - <<'PY'
import sys

try:
    from schemii.common.sqlite.writable import probe_image

    version = probe_image()
except Exception:
    sys.exit("SQLite writable feature, mount or storage validation failed")
print(f"SQLite {version} writable storage probe passed")
PY
  then
    fail "SQLite writable image preflight failed; the running deployment was left unchanged"
  fi
  writable_check_identity
}
