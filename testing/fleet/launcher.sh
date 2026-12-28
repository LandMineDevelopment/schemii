# Internal launch path. No canonical registration, inherited mount, URL or DSN.
[[ ${BASH_SOURCE[1]-} -ef "$ROOT_DIR/start.sh" ]] || exit 2
set +x
umask 077
cd "$ROOT_DIR"
[[ $port_option == auto && -n $instance_name && ${#ORIGINAL_ARGUMENTS[@]} == $(($# + 4)) &&
   ( $# == 4 || ( $# == 5 && ( $5 == --resize || $5 == --operator ) ) ) &&
   $2 =~ ^[1-9][0-9]*$ && $3 =~ ^[1-9][0-9]*$ && $4 =~ ^[1-9][0-9]*$ ]] ||
  fail "use --name LABEL --port auto --rehearse APPS RUNTIMES INGRESS [--resize | --operator]"
mode=restart
role_setup=roles
bootstrap_args=()
watchdog_seconds=135
if [[ $# == 5 ]]; then
  source testing/fleet/resize.sh
  mode=${5#--}
  if [[ $mode == resize ]]; then
    (( $2 >= 3 )) || fail "the resize exercise needs three distinct fleet sizes"
  else
    (( $2 >= 2 )) || fail "the live operator join needs two distinct app identities"
    source testing/fleet/profile.sh
    role_setup=operator-roles
    bootstrap_args=(single)
    watchdog_seconds=108
  fi
fi
for variable in ${!SCHEMII_@} ${!COMPOSE_@} ${!DOCKER_@}; do
  [[ $variable == SCHEMII_CI_PYTHON || $variable == SCHEMII_STACK_PROJECT ]] || fail "unset rehearsal override $variable"
done
[[ $ROOT_DIR != *[,:$]* && $(realpath -e .) == "$ROOT_DIR" ]] || fail "unsupported bind path"
ensure_docker_access
source dev/sqlite-snapshots.sh
source dev/sqlite-writable.sh
source testing/supervise.sh

area=$ROOT_DIR/.schemii/rehearsal
[[ $(realpath -m "$area") == "$area" ]] || fail "unsafe rehearsal directory"
mkdir -p -m 700 -- "$area"
[[ -O $area && $(stat -c %a "$area") == 700 ]] || fail "unsafe rehearsal ownership"
exec 7<"$area"
flock -n 7 || fail "a rehearsal already owns this worktree"

# Never run a previous Compose file to recover a lost supervisor. Only the
# inode receipt and a matching unguessable launch label authorize retirement.
retire() {
  local receipt=$1 folder=${1%.owner} ids label project tag image mount left
  local id=${folder##*/}
  [[ $id =~ ^[a-f0-9]{32}$ && -O $receipt && -f $receipt && ! -L $receipt &&
     -O $folder && -d $folder && ! -L $folder && $(stat -c %d:%i:%W "$folder") == "$(<"$receipt")" ]] ||
    fail "rehearsal ownership changed, retained $receipt"
  label=org.schemii.rehearsal=$id
  project=schemii-rehearsal-$id
  ids=$(timeout 4 docker ps --no-trunc -aq --filter "label=$label")
  if [[ -n $ids ]]; then
    timeout -k 1 8 docker rm -fv $ids >/dev/null || {
      left=$(timeout 3 docker ps -aq --filter "label=$label")
      [[ -z $left ]] || fail "could not stop all rehearsal containers"
    }
  fi
  ids=$(timeout 4 docker network ls --no-trunc -q --filter "label=$label")
  if [[ -n $ids ]]; then timeout -k 1 6 docker network rm $ids >/dev/null; fi
  for tag in "$project-application" "$project-runtime" "$project-wave"; do
    image=$(timeout 3 docker image ls --no-trunc -q --filter "reference=$tag:latest")
    [[ -n $image ]] || continue
    [[ $image =~ ^sha256:[a-f0-9]{64}$ &&
       $(timeout 3 docker image inspect -f '{{index .Config.Labels "org.schemii.rehearsal"}}' "$image") == "$id" ]] ||
      fail "unexpected image owner"
    if [[ $tag == "$project-application" ]]; then
      for mount in "$folder"/.schemii/sqlite-writable/isolated/*/active; do
        retire_probes "$mount" "$image" "$label"
      done
    fi
    timeout 5 docker image rm "$tag" >/dev/null
  done
  left=$(set -e
    timeout 3 docker ps -aq --filter "label=$label"
    timeout 3 docker network ls -q --filter "label=$label"
    timeout 3 docker volume ls -q --filter "label=com.docker.compose.project=$project"
    timeout 3 docker image ls -q --filter "label=$label"
  )
  [[ -z $left ]] || fail "rehearsal cleanup uncertain, retained $receipt"
  find "$folder" -xdev -type d -uid "$UID" -exec chmod u+w '{}' +
  rm -rf --one-file-system -- "$folder"
  rm -- "$receipt"
}

finish() {
  if [[ -n $receipt ]]; then
    retire "$receipt"
    printf '{"rehearsal":"retired","cleanup":"passed","seconds":%d}\n' "$SECONDS"
  fi
}

mark() { printf '{"rehearsal":"%s","seconds":%d}\n' "$1" "$SECONDS"; }
plan() { python3 -IB testing/fleet/plan.py "$1" "$state" "${@:2}"; }
fleet() {
  docker compose --project-name "$project" --project-directory "$ROOT_DIR" \
    --env-file /dev/null --file "$state/compose.json" "$@"
}

prepare() {
  local seed gid binding kind
  gid=$(id -g "$UID")
  mark build
  docker build -q --label "$label" -t "$project-application" . >/dev/null
  docker build -q --label "$label" -t "$project-runtime" -f ai/prototype/Dockerfile . >/dev/null
  openssl req -x509 -newkey rsa:2048 -days 1 -nodes -subj '/CN=localhost' \
    -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' -addext 'basicConstraints=critical,CA:FALSE' \
    -addext 'extendedKeyUsage=serverAuth' -keyout "$state/localhost.key" -out "$state/localhost.crt" 2>/dev/null
  chgrp "$gid" "$state"/localhost.{key,crt}
  chmod 440 "$state"/localhost.{key,crt}
  mark files
  SCHEMII_PRIMARY_WORKTREE_ROOT=$state
  mkdir -p -m 700 "$state/.schemii/isolated/$instance_name"
  seed="CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT); INSERT INTO notes VALUES (1,'Welcome'),(2,'Café');"
  sqlite3 -batch -init /dev/null "$state/notes.sqlite" "$seed"
  snapshot_operator --snapshot-add "$state/notes.sqlite" Notes >/dev/null
  writable_operator --writable-add "$state/notes.sqlite" Notes >/dev/null
  snapshot_prepare
  writable_prepare
  duckdb_directory=$state/managed
  mkdir "$duckdb_directory"
  chgrp "$gid" "$duckdb_directory"
  docker run "${fixture[@]}" -i --label "$label" --network none --user "$UID:$gid" \
    --mount "type=bind,src=$duckdb_directory,dst=/run/schemii/managed" \
    "$project-application" python -m schemii.common.duckdb.operator <<<"$seed"
  chmod 550 "$duckdb_directory"
  chmod 440 "$duckdb_directory/duckdb"
  duckdb_stamp=$(instance_duckdb_identity)
  binding=$(docker run "${fixture[@]}" --label "$label" --network none --group-add "$gid" \
    --mount "type=bind,src=$duckdb_directory,dst=/run/schemii/managed,readonly" \
    "$project-application" python -m schemii.common.duckdb.preflight)
  [[ $binding =~ ^resource_[a-f0-9]{32}:[1-9][0-9]*$ ]] || fail "invalid managed publication"
  plan "${role_setup%roles}create" "$@" "$binding"
  case $mode in
    resize) resize_plan configure ;;
    operator) operator_plan configure ;;
  esac
  for kind in snapshots writable; do
    fleet run --rm --no-deps -T "app-$(($1-1))" python -m schemii.common.sqlite.preflight "$kind" >/dev/null
  done
  instance_duckdb_check
  writable_check_identity
  snapshot_check_identity
}

record() {
  local file=$evidence/$1.jsonl code=0
  shift
  "$@" >"$file" || code=$?
  cat "$file"
  return "$code"
}

verify() {
  local stage=$1 i value saturation result
  mark "$stage"
  for i in "${!runtimes[@]}"; do
    if [[ $stage == churn && $i == 0 && ${#runtimes[@]} -gt 1 ]]; then continue; fi
    value=$(fleet exec -T "pi-$i" node /fleet/runtime.mjs)
    if [[ $stage == ready ]]; then
      boot[$i]=$value
    elif [[ $stage == restored && $i == 0 && ${#runtimes[@]} -gt 1 ]]; then
      [[ $value != "${boot[$i]}" ]] || fail "Pi boot identity did not change"
    else
      [[ $value == "${boot[$i]}" ]] || fail "Pi peer restarted unexpectedly"
    fi
  done
  mark "pi-$stage"
  if [[ $stage == ready ]]; then
    saturation=$(fleet run --detach --no-deps -T proof sh -ec \
      'umask 007; exec python -B /fleet/observe.py saturate > /evidence/saturate.jsonl')
    [[ $saturation =~ ^[a-f0-9]{64}$ ]] || fail "missing proof observer"
  fi
  record "verify-$stage" python3 -B testing/fleet/verify.py "$stage" "$state"
  if [[ $stage == ready ]]; then
    result=$(timeout 8 docker wait "$saturation")
    cat "$evidence/saturate.jsonl"
    [[ $result == 0 ]] || fail "ordinary capacity observer failed"
  fi
  record "check-$stage" fleet run --rm --no-deps -T proof python -B /fleet/observe.py check "$stage"
}

shutdown_members() {
  local statuses id status
  fleet stop --timeout 15 "$@" >&2
  id=$(fleet ps --no-trunc --all -q "$@")
  local -a ids
  readarray -t ids <<<"$id"
  [[ ${#ids[@]} == $# && -n $id ]] || fail "lost member before retirement"
  statuses=$(docker inspect -f '{{.State.Status}}:{{.State.ExitCode}}' "${ids[@]}")
  while read -r status; do
    [[ $status == exited:0 || $status == exited:143 ]] || fail "unclean shutdown during drain"
  done <<<"$statuses"
}

exercise() {
  local old service i
  local -a apps=() listeners=() runtimes=() boot=()
  SECONDS=0
  for old in "$area"/*.owner; do [[ ! -e $old ]] || retire "$old"; done
  token=$(openssl rand -hex 16)
  state=$area/$token
  project=schemii-rehearsal-$token
  label=org.schemii.rehearsal=$token
  mkdir "$state"
  stat -c %d:%i:%W "$state" > "$state.owner"
  receipt=$state.owner
  evidence=$state/evidence
  prepare "$@"
  for ((i=0; i<$1; i++)); do apps+=("app-$i"); done
  for ((i=0; i<$2; i++)); do runtimes+=("pi-$i"); done
  for ((i=0; i<$3; i++)); do listeners+=("ingress-$i"); done

  mark databases
  fleet up --no-deps --wait --wait-timeout 25 metadata-postgres demo-postgres >&2
  for service in metadata-postgres demo-postgres; do
    plan "$role_setup" "$service" | fleet exec -T "$service" psql -qX -h /tmp -v ON_ERROR_STOP=1 >/dev/null 2>&1 ||
      fail "could not provision $service"
  done
  record bootstrap fleet run --rm --no-deps -T bootstrap python -B /fleet/bootstrap.py "${bootstrap_args[@]}"
  mark membership
  fleet up --no-deps --wait --wait-timeout 25 "${runtimes[@]}" "${listeners[@]}" >&2
  case $mode in
    resize) resize_rehearsal ;;
    operator) operator_rehearsal ;;
    restart) restart_rehearsal ;;
  esac
  mark shutdown
  shutdown_members "${apps[@]}"
  shutdown_members "${listeners[@]}" "${runtimes[@]}"
  mark verified
}

restart_rehearsal() {
  local pid
  local -a replace=()
  fleet up --no-deps --wait --wait-timeout 35 "${apps[@]}" >&2
  verify ready

  if (( ${#runtimes[@]} > 1 )); then
    pid=$(fleet ps --no-trunc -q pi-0)
    [[ $pid =~ ^[a-f0-9]{64}$ ]] || fail "missing Pi runtime"
    docker kill --signal=USR2 "$pid" >/dev/null
    fleet exec -T pi-0 node /fleet/runtime.mjs "${boot[0]}"
    plan churn
    replace+=(pi-0)
  fi
  if (( ${#apps[@]} > 1 )); then replace+=(app-0); fi
  if (( ${#listeners[@]} > 1 )); then replace+=(ingress-0); fi
  if (( ${#replace[@]} )); then
    mark drain
    shutdown_members "${replace[@]}"
    fleet rm -f "${replace[@]}" >&2
    sleep 3 # after removal, the listener and app DNS TTL is two seconds
  fi
  verify churn
  if (( ${#replace[@]} )); then
    fleet up --no-deps --wait --wait-timeout 35 "${replace[@]}" >&2
    if (( ${#runtimes[@]} > 1 )); then plan restored; fi
  fi
  verify restored
}

receipt=
supervise "$watchdog_seconds" "${@:2:3}"
