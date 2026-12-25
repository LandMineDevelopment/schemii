# Sourced by start.sh and its isolated registry hooks.
[[ ${BASH_SOURCE[1]-} -ef "$ROOT_DIR/start.sh" || ${BASH_SOURCE[1]-} -ef "$ROOT_DIR/dev/instances.sh" ]] || exit 2
set +x
umask 077
cd "$ROOT_DIR"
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
  [[ ${1-} == --test-artisan ]] || return 0
  python3 -c 'import json,pathlib,sys
views = [p.stem for p in pathlib.Path(sys.argv[1]).glob("*.png")]
print(json.dumps(dict(suite="artisan",status=sys.argv[2],views=views,tests_run=len(views),cleanup="passed")))' "$lane/views" "$status" >&5
}
snapshot() {
  source_id | cmp -s - "$lane/source.json" || fail "Artisan source changed"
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
  source testing/supervise.sh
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
  for tag in "$SCHEMII_STACK_PROJECT-application" "$SCHEMII_STACK_PROJECT-ai-prototype"; do
    image=$(docker image ls -q --filter "reference=$tag:latest")
    [[ -n $image ]] || continue
    [[ $1 != absent && $(docker image inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$tag") == "$SCHEMII_STACK_PROJECT" ]] ||
      fail "unverified Artisan image $tag"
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
}
artisan_verify_cleanup() {
  project_images remove
  project_images absent
  instance_check_new_project
  registration "$isolated_state" | cmp -s - "$lane/registered"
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
  status=failed
  exec 5>&1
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
node -e 'const [origin,spki,credentials] = process.argv.slice(1)
  console.log(JSON.stringify({origin,spki,credentials}))' "https://localhost:$port" "$pin" \
  "$isolated_state/secrets/instance_admin_credentials" >"$lane/receipt.json"
timeout --foreground -k 1 26 node testing/artisan.mjs "$lane/receipt.json" "$lane/views" >"$lane/sweep.log" 2>&1
snapshot | cmp -s - "$lane/identity"
status=passed
