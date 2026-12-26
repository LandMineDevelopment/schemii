fixture=(--rm --pull never --restart=no --read-only --init --log-driver none --tmpfs /tmp:size=16m,mode=1777
         --cap-drop ALL --security-opt no-new-privileges --no-healthcheck)

# A killed writable preflight can leave a private directory under the verified mount.
retire_probes() {
  local mount=$1 image=$2 label=$3 probe folder
  for probe in "$mount"/writable_*/tmp*; do
    [[ -d $probe ]] || continue
    folder=${probe%/*}
    [[ $image =~ ^sha256:[0-9a-f]{64}$ && $(realpath -e "$probe") == "$probe" &&
       ${folder##*/} =~ ^writable_[0-9a-f]{32}$ && ${probe##*/} =~ ^tmp[a-z0-9_]{8}$ &&
       $(stat -c %u:%a "$folder") == "$UID:3770" &&
       $(stat -c %u:%m "$probe") == "10001:$(stat -c %m "$mount/..")" ]] || fail "unknown writable probe"
    timeout -k 1 3 docker run "${fixture[@]}" --network none --user 10001:10001 --label "$label" \
      --mount "type=bind,src=$probe,dst=/probe" "$image" rm -f /probe/database.sqlite3{,-journal}
    rmdir -- "$probe"
  done
}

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
