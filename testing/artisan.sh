# Sourced by start.sh and its isolated registry hooks.
[[ ${BASH_SOURCE[1]-} -ef "$ROOT_DIR/start.sh" || ${BASH_SOURCE[1]-} -ef "$ROOT_DIR/dev/instances.sh" ]] || exit 2
set +x
umask 077
cd "$ROOT_DIR"
source testing/supervise.sh
source_id() {
  node --input-type=module -e 'import {sourceIdentity} from "./testing/harness/deployment.mjs"
    console.log(JSON.stringify(sourceIdentity(".")))'
}
finish() {
  [[ -f $lane/registered ]] || return 0
  exec 8<&- 9<&-
  [[ ! -e $lane/stop.log ]] || return 1
  timeout -k 2 "${2:-12}" ./start.sh --name "$SCHEMII_ARTISAN_LANE" --stop --destroy-data --yes >"$lane/stop.log" 2>&1 ||
    fail "Artisan cleanup uncertain, retained $lane"
  mv "$lane/registered" "$lane/removed"
  if [[ ${1-} == --test-artisan ]]; then echo '{"cleanup":"passed"}'; fi
}
fixture_identity() {
  local root=$isolated_state/.schemii
  local mounts=("$root/sqlite-writable/isolated/$SCHEMII_ARTISAN_LANE"-*/active)
  local active=${mounts[0]}
  local selector=$root/isolated/$SCHEMII_ARTISAN_LANE/writable-store
  [[ ${#mounts[@]} == 1 && -f $active/manifest.json && $(realpath -e "$active/manifest.json") == "$active/manifest.json" &&
     -f $selector && $(realpath -e "$selector") == "$selector" ]] || fail "unsafe working copy"
  sha256sum "$selector" "$active/manifest.json"
  stat -c '%n:%d:%i:%w:%u:%a' "$active" "$active"/writable_*/{.,database.sqlite3}
  local sets=("$root/sqlite-snapshots/isolated/$SCHEMII_ARTISAN_LANE"-*/*/manifest.json)
  local frozen=${sets[0]%/*}
  [[ ${#sets[@]} == 1 && $(realpath -e "$frozen") == "$frozen" ]] || fail "unsafe snapshot set"
  stat -c '%n:%d:%i:%z:%u:%g:%a' "${selector%/*}/snapshot-store" "${frozen%/*}/current" \
    "$frozen" "$frozen"/{manifest.json,snapshot_*.sqlite3}
}
snapshot() {
  source_id | cmp -s - "$lane/source.json" || fail "Artisan source changed"
  fixture_identity | cmp -s - "$lane/working" || fail "Artisan fixtures changed"
  stat -c '%d:%i:%z' "$isolated_state"/{.artisan,qa-*.lock,last-port,tls/localhost.crt,secrets/instance_admin_credentials}
  sha256sum "$isolated_state"/{last-port,tls/localhost.crt}
}
if [[ $1 == --prepare-artisan ]]; then
  shift
  [[ $# == 0 || $# == 2 && $1 == --base ]] || fail "expected --prepare-artisan [--base REF]"
  if compgen -e | grep -E '^(SCHEMII_|DOCKER_|COMPOSE_)' | grep -vx SCHEMII_CI_PYTHON >/dev/null; then
    fail "remove launcher overrides before preparing Artisan"
  fi
  selected=$(./ci.sh --plan "$@" | python3 -c 'import json,sys; print(*json.load(sys.stdin)["selection"])')
  [[ " $selected " == *" artisan "* ]] || fail "Artisan is not selected"
  if [[ " $selected " == *" adapters "* ]]; then ./start.sh --check-adapters; fi
  source dev/instances.sh
  instance_root
  SCHEMII_ARTISAN_LANE=a454-$(openssl rand -hex 8)
  export SCHEMII_ARTISAN_LANE
  lane=$ROOT_DIR/.schemii/$SCHEMII_ARTISAN_LANE
  isolated_state=$instance_directory/$SCHEMII_ARTISAN_LANE
  [[ ! -L .schemii ]] || fail 'unsafe local state'
  mkdir -p .schemii
  mkdir "$lane"
  exec 7<"$lane"
  flock -n 7
  trap 'if (( $? == 137 )) && mkdir "$lane/claimed" 2>/dev/null; then finish abandoned 107; fi' EXIT
  exercise() {
    export SCHEMII_ARTISAN_SUPERVISOR=$BASHPID
    echo "Private Artisan evidence: $lane" >&2
    source_id >"$lane/source.json"
    timeout -k 2 95 ./start.sh --name "$SCHEMII_ARTISAN_LANE" --port auto >"$lane/start.log" 2>&1
    grep -Fq 'First administrator created.' "$lane/start.log" || fail "fresh bootstrap failed"
    snapshot >"$lane/identity"
    ./ci.sh "$@"
  }
  supervise 165 "$@"
  exit
fi

lane=$ROOT_DIR/.schemii/${SCHEMII_ARTISAN_LANE-}
[[ ${SCHEMII_ARTISAN_LANE-} =~ ^a454-[a-f0-9]{16}$ && $(realpath -e "$lane") == "$lane" &&
   /proc/self/fd/7 -ef "$lane" ]] && grep -q 'FLOCK.*WRITE' /proc/self/fdinfo/7 ||
  fail "requires a live ./start.sh --prepare-artisan lease"
project_images() {
  local tag image
  probe_image=
  for tag in "$SCHEMII_STACK_PROJECT-application" "$SCHEMII_STACK_PROJECT-ai-prototype"; do
    image=$(docker image ls -q --no-trunc --filter "reference=$tag:latest")
    [[ -n $image ]] || continue
    [[ $1 != absent && $(docker image inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$image") == "$SCHEMII_STACK_PROJECT" ]] ||
      fail "unverified Artisan image $tag"
    if [[ $1 == verify && $tag == "$SCHEMII_STACK_PROJECT-application" ]]; then probe_image=$image; fi
    if [[ $1 == remove ]]; then docker image rm "$tag"; fi
  done
}
registration() {
  stat -c '%d:%i:%w:%u:%a' "$lane" "$1"
}
artisan_register() {
  mkdir -m 700 "$lane/state"
  registration "$lane/state" | tee "$lane/state/.artisan" >"$lane/registered"
  [[ /proc/$SCHEMII_ARTISAN_SUPERVISOR/fd/7 -ef "$lane" ]] || fail "Artisan preparation abandoned"
  mv -T --no-copy --update=none-fail "$lane/state" "$isolated_state"
  # Normal named stores outlive their registration. This one belongs entirely to the lease.
  SCHEMII_PRIMARY_WORKTREE_ROOT=$isolated_state
  mkdir -p "$isolated_state/.schemii/isolated/$instance_name"
  sqlite3 -batch -init /dev/null "$isolated_state/seed.sqlite" \
    "CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT NOT NULL); INSERT INTO notes VALUES (1,'Welcome');"
  source "$ROOT_DIR/dev/sqlite-writable.sh"
  writable_operator --writable-add "$isolated_state/seed.sqlite" Notes >&2
  source "$ROOT_DIR/dev/sqlite-snapshots.sh"
  snapshot_operator --snapshot-add "$isolated_state/seed.sqlite" Archive >&2
  fixture_identity >"$lane/pending"
  mv "$lane/pending" "$lane/working"
  sqlite_writable=1
  sqlite_snapshots=1
}
artisan_verify_cleanup() {
  if [[ -e $lane/working || -n $probe_image ]]; then
    [[ ! -L $lane/working ]] && fixture_identity | cmp -s - "$lane/working" || fail "unverified Artisan fixtures"
    local SCHEMII_PRIMARY_WORKTREE_ROOT=$isolated_state
    source "$ROOT_DIR/dev/sqlite-snapshots.sh"
    snapshot_operator --mount >/dev/null || fail "unverified Artisan snapshot set"
    retire_probes "$isolated_state/.schemii/sqlite-writable/isolated/$SCHEMII_ARTISAN_LANE"-*/active \
      "$probe_image" "com.docker.compose.project=$SCHEMII_STACK_PROJECT"
  fi
  project_images remove
  project_images absent
  instance_check_new_project
  registration "$isolated_state" | cmp -s - "$lane/registered"
  # The operator seals a generation before publishing its selector. Cover interruption in between.
  (cd "$isolated_state" && find . -xdev -regextype posix-extended -type d -uid "$UID" -perm 0550 \
    -regex "./\.schemii/sqlite-snapshots/isolated/$instance_name-[a-f0-9]{32}/[a-f0-9]{32}" -exec chmod u+w -- '{}' +)
}
if [[ $1 != --test-artisan ]]; then
  [[ $instance_name == "$SCHEMII_ARTISAN_LANE" ]] || fail "wrong Artisan project"
  if [[ $1 == start ]]; then
    [[ ! -e $isolated_state ]] || fail "refusing to reuse a registration"
    project_images absent
    return
  fi
  [[ $1 == stop && $destroy_data == 1 ]] || fail "Artisan owns this instance"
  instance_down_args=(--timeout 1)
else
  [[ $# == 1 ]] || fail "--test-artisan takes no arguments"
  mkdir "$lane/claimed"
  trap 'finish --test-artisan' EXIT
  source dev/instances.sh
  instance_root
  isolated_state=$instance_directory/$SCHEMII_ARTISAN_LANE
  exec 8<"$isolated_state/qa-startup.lock" 9<"$isolated_state/qa-deployment.lock"
  flock -n 8
  flock -ns 9
fi
[[ ! -L $isolated_state/.artisan && ! -L $lane/registered ]] &&
  registration "$isolated_state" | cmp -s - "$lane/registered" && cmp -s "$lane/registered" "$isolated_state/.artisan" ||
  fail "Artisan registration changed"
[[ $1 == --test-artisan ]] || return 0

snapshot | cmp -s - "$lane/identity" || fail "Artisan identity changed"
port=$(instance_last_port "$isolated_state")
[[ $port =~ ^8[1-9][0-9]{2}$ ]] || fail "invalid Artisan port"
pin=$(openssl x509 -in "$isolated_state/tls/localhost.crt" -pubkey -noout |
      openssl pkey -pubin -outform DER | openssl dgst -sha256 -binary | openssl base64)
timeout --foreground -k 1 26 node testing/artisan.mjs "$lane" "https://localhost:$port" "$pin" \
  "$isolated_state/secrets/instance_admin_credentials" 2>"$lane/sweep.log"
snapshot | cmp -s - "$lane/identity"
echo '{"suite":"artisan","status":"passed"}'
