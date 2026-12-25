# Run the launcher's exercise and EXIT cleanup in a group that outlives CI's killpg.
supervise() {
  local deadline=$1
  shift
  exec 3>&1
  set -m
  coproc {
    set +m
    supervisor=$BASHPID
    exec 4<&0
    (read -rt "$deadline" <&4 || kill -TERM -- "-$supervisor") &
    watchdog=$!
    trap 'exit 124' HUP INT TERM
    trap 'trap "" HUP INT TERM; kill "$watchdog" 2>/dev/null || true; finish >&3' EXIT
    exercise "$@" >&3
  }
  wait -f "$!"
}
