# Desktop launch helpers. Only start.sh assigns the port and canonical preview.

# Generate both consumers from one set. Only DNS labels, dots and numeric ports
# can reach the nginx map, which is read as configuration, not request data.
instance_public_origins() {
  local LC_ALL=C origin host authority port
  local label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
  local -a origins=("$SCHEMII_STACK_ORIGIN" "https://127.0.0.1:$SCHEMII_TEST_APP_PORT") extra=()
  local -A seen=()
  if [[ "$SCHEMII_TEST_APP_PORT" == "$CANONICAL_PORT" ]]; then
    origins+=("$CANONICAL_PREVIEW_ORIGIN")
  fi
  if [[ -n ${SCHEMII_PUBLIC_ORIGINS-} ]]; then
    [[ "$SCHEMII_PUBLIC_ORIGINS" != *$'\n'* && "$SCHEMII_PUBLIC_ORIGINS" != *, ]] ||
      fail "SCHEMII_PUBLIC_ORIGINS requires exact comma-separated HTTPS origins"
    IFS=, read -r -a extra <<< "$SCHEMII_PUBLIC_ORIGINS"
    origins+=("${extra[@]}")
  fi
  SCHEMII_STACK_TRUSTED_ORIGINS=
  SCHEMII_STACK_AUTHORITY_MAP=
  for origin in "${origins[@]}"; do
    [[ "${origin,,}" =~ ^https://($label\.)*$label(:[1-9][0-9]{0,4})?$ ]] ||
      fail "expected an exact HTTPS origin without a path or credentials"
    authority="${origin,,}"
    authority="${authority#https://}"
    host="${authority%%:*}"
    port=443
    if [[ $authority == *:* ]]; then port="${authority##*:}"; fi
    (( port <= 65535 && ${#host} <= 253 )) || fail "invalid HTTPS host or port"
    if [[ "$host" == localhost || "$host" == 127.0.0.1 ]]; then
      [[ "$port" == "$SCHEMII_TEST_APP_PORT" ]] || fail "local HTTPS origins must use the selected port"
    elif [[ "https://$host" == "$CANONICAL_PREVIEW_ORIGIN" ]]; then
      [[ "$SCHEMII_TEST_APP_PORT" == "$CANONICAL_PORT" && "$port" == 443 ]] ||
        fail "the preview origin is reserved for the canonical stack"
    fi
    authority="${authority%:443}"
    [[ -z "${seen[$authority]-}" ]] || continue
    seen[$authority]=1
    SCHEMII_STACK_TRUSTED_ORIGINS+="${SCHEMII_STACK_TRUSTED_ORIGINS:+,}https://$authority"
    SCHEMII_STACK_AUTHORITY_MAP+="https://$authority $authority; "
    if [[ $port == 443 ]]; then SCHEMII_STACK_AUTHORITY_MAP+="https://$authority:443 $authority; "; fi
  done
  export SCHEMII_STACK_TRUSTED_ORIGINS SCHEMII_STACK_AUTHORITY_MAP
}

instance_root() {
  local common primary
  common="$(git -C "$ROOT_DIR" rev-parse --path-format=absolute --git-common-dir)" ||
    fail "could not locate the isolated instance directory"
  primary="$(git --git-dir="$common" worktree list --porcelain | sed -n '1s/^worktree //p')" ||
    fail "could not locate the primary worktree"
  [[ "$primary" == /* && -d "$primary" ]] || fail "the primary Git worktree is unavailable for isolated stack state"
  SCHEMII_PRIMARY_WORKTREE_ROOT="$primary"
  instance_directory="$primary/.schemii/isolated"
  [[ ! -L "$instance_directory" && ! -L "${instance_directory%/*}" ]] || fail "the isolated instance directory must not be symbolic"
}

instance_last_port() {
  local file="$1/last-port" port
  if [[ ! -e "$file" && ! -L "$file" ]]; then return 0; fi
  [[ -f "$file" && ! -L "$file" ]] || fail "invalid last-port record: $file"
  port="$(<"$file")"
  [[ -n "$port" && "$(normalize_port "$port")" == "$port" && "$port" != "$CANONICAL_PORT" ]] ||
    fail "invalid last-port record: $file"
  printf '%s\n' "$port"
}

instance_list() {
  local rows project name state port url status
  local -A running=()
  local default_status='docker status unknown'
  if command -v docker >/dev/null 2>&1 &&
     rows="$(docker ps --filter label=com.docker.compose.project \
       --format '{{.Label "com.docker.compose.project"}}' 2>/dev/null)"; then
    while read -r project; do
      [[ "$project" =~ ^schemii-test-([a-z][a-z0-9-]{0,20})$ ]] || continue
      running[${BASH_REMATCH[1]}]=running
    done <<< "$rows"
    default_status=stopped
  fi
  printf 'canonical (%s), not managed here\n' "$CANONICAL_PORT"
  printf 'NAME\tLAST PORT\tPROJECT\tURL\tSTATE DIRECTORY\tSTATUS\n'
  for state in "$instance_directory"/*; do
    name="${state##*/}"
    [[ "$name" =~ ^[a-z][a-z0-9-]{0,20}$ && -d "$state" && ! -L "$state" ]] || continue
    port="$(instance_last_port "$state")" || exit 1
    url=-
    if [[ -n "$port" ]]; then url="https://localhost:$port"; fi
    status="${running[$name]:-$default_status}"
    printf '%s\t%s\tschemii-test-%s\t%s\t%s\t%s\n' "$name" "${port:--}" "$name" "$url" "$state" "$status"
  done
}

instance_port_available() {
  local port="$1" listeners address
  [[ -z "${published_by[$port]-}" || "${published_by[$port]}" == "$SCHEMII_STACK_PROJECT" ]] || return 1
  if command -v ss >/dev/null 2>&1 &&
     listeners="$(ss -H -ltn "sport = :$port" 2>/dev/null)"; then
    [[ -z "$listeners" ]] && return 0
    read -r _ _ _ address _ <<< "$listeners"
    [[ "$listeners" != *$'\n'* && "$address" == "127.0.0.1:$port" &&
       "${published_by[$port]-}" == "$SCHEMII_STACK_PROJECT" ]]
  else
    [[ "$requested_port" != auto && -n "$requested_port" ]] ||
      fail "automatic port selection requires working ss; specify a numeric port instead"
  fi
}

instance_allocate() {
  local rows project service ports port previous own_port= own_running=0
  local ingress_pattern='127\.0\.0\.1:([0-9]+)->8443/tcp'
  local -A published_by=()
  local requested_port="$SCHEMII_TEST_APP_PORT"
  rows="$(docker ps --filter label=com.docker.compose.project \
    --format '{{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}} {{.Ports}}')" ||
    fail "could not determine which instance ports Docker is using"
  while read -r project service ports; do
    [[ -n "$project" ]] || continue
    if [[ "$project" == "$SCHEMII_STACK_PROJECT" ]]; then own_running=1; fi
    [[ "$service" == ingress && "$ports" =~ $ingress_pattern ]] || continue
    port="${BASH_REMATCH[1]}"
    published_by[$port]="$project"
    if [[ "$project" == "$SCHEMII_STACK_PROJECT" ]]; then own_port="$port"; fi
  done <<< "$rows"

  previous="$(instance_last_port "$isolated_state")" || exit 1
  port="$requested_port"
  if (( own_running )); then
    # Refresh only an ingress confirmed by Docker. A partial launch with no
    # ingress must be stopped before assigning a port.
    [[ -n "$port" ]] || port="$own_port"
    [[ -n "$own_port" && "$port" == "$own_port" ]] ||
      fail "instance $instance_name is running; stop it with --name $instance_name --stop before changing ports"
  elif [[ -z "$port" && -n "$previous" ]] && instance_port_available "$previous"; then
    port="$previous"
  fi
  if [[ -z "$port" || "$port" == auto ]]; then
    for (( port=8100; port<=8999; port++ )); do
      if instance_port_available "$port"; then break; fi
    done
    (( port <= 8999 )) || fail "no free port is available in 8100–8999"
  elif ! instance_port_available "$port"; then
    fail "port $port is already in use; choose another --port"
  fi
  SCHEMII_TEST_APP_PORT="$port"
}

instance_check_new_project() {
  local resource matches
  local -a flags=()
  # An independent checkout can share this Docker daemon without sharing
  # our registry. Never adopt a project that already owns engine resources.
  for resource in network volume container; do
    if [[ $resource == container ]]; then
      flags=(--all)
    else
      matches=$(docker "$resource" ls -q --filter "name=^${SCHEMII_STACK_PROJECT}_")
      [[ -z $matches ]] || fail "project $SCHEMII_STACK_PROJECT has conflicting $resource names"
    fi
    matches="$(docker "$resource" ls "${flags[@]}" -q --filter "label=com.docker.compose.project=$SCHEMII_STACK_PROJECT")" ||
      fail "could not verify ownership of $SCHEMII_STACK_PROJECT"
    [[ -z "$matches" ]] || fail "project $SCHEMII_STACK_PROJECT already has Docker resources; choose another --name"
  done
}

project_images() {
  local tag image
  probe_image=
  for tag in "$SCHEMII_STACK_PROJECT-application" "$SCHEMII_STACK_PROJECT-ai-prototype"; do
    image=$(docker image ls -q --no-trunc --filter "reference=$tag:latest")
    [[ -n $image ]] || continue
    [[ $1 != absent && $(docker image inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$image") == "$SCHEMII_STACK_PROJECT" ]] ||
      fail "unverified fixture image $tag"
    if [[ $1 == verify && $tag == "$SCHEMII_STACK_PROJECT-application" ]]; then probe_image=$image; fi
    if [[ $1 == remove ]]; then docker image rm "$tag"; fi
  done
}

instance_resolve() {
  local action="$1" state count=0 cap="${SCHEMII_MAX_INSTANCES-}" sequence=1
  instance_root
  instance_down_args=()
  if [[ "$action" == list ]]; then instance_list; return; fi
  if [[ "$action" == start ]]; then
    command -v flock >/dev/null 2>&1 || fail "flock is required to register isolated instances"
    [[ -z "$cap" || "$cap" =~ ^[1-9][0-9]{0,4}$ ]] ||
      fail "SCHEMII_MAX_INSTANCES must be a positive integer of at most five digits"
    (umask 077; mkdir -p -m 700 -- "$instance_directory")
  fi
  # Hold across readiness and removal. Other mutators must resolve state
  # under the same lock before opening any files in an instance directory.
  if [[ -d "$instance_directory" && ( "$action" == start || "$action" == stop || "$action" == rotate-setup-token || "$action" == sqlite ) ]]; then
    exec {instance_registry_fd}<"$instance_directory"
    flock --exclusive "$instance_registry_fd" || fail "could not lock the instance directory"
  fi
  if [[ "$action" == start && -z "$instance_name" ]]; then
    while [[ -e "$instance_directory/inst-$sequence" || -L "$instance_directory/inst-$sequence" ]]; do
      (( sequence += 1 ))
    done
    instance_name="inst-$sequence"
  fi
  [[ "$instance_name" =~ ^[a-z][a-z0-9-]{0,20}$ ]] || fail "select an instance by --name"
  SCHEMII_STACK_PROJECT="schemii-test-$instance_name"
  [[ "$SCHEMII_STACK_PROJECT" != schemii-test ]] || fail "refusing the canonical Compose project"
  isolated_state="$instance_directory/$instance_name"
  [[ ! -L "$isolated_state" ]] || fail "isolated instance directory must not be symbolic"
  if [[ ${2-} == --test-ai-prototype ]]; then
    [[ ! -e $isolated_state ]] || fail "Pi verification requires a fresh --name"
    project_images absent
  fi
  if [[ -n ${SCHEMII_ARTISAN_LANE-} || -e $isolated_state/.artisan || -L $isolated_state/.artisan ]]; then
    source "$ROOT_DIR/testing/artisan.sh" "$action"
  fi
  if [[ "$action" != start ]]; then
    [[ -d "$isolated_state" ]] || fail "no recorded instance matches this name; start the instance first"
    SCHEMII_TEST_APP_PORT=
    return
  fi

  for state in "$instance_directory"/*; do
    [[ -d "$state" && ! -L "$state" && "${state##*/}" =~ ^[a-z][a-z0-9-]{0,20}$ ]] || continue
    (( count += 1 ))
  done
  if [[ ! -d "$isolated_state" ]]; then
    [[ "${sqlite_snapshots-0}" == 0 ]] || fail "register this instance without --sqlite-snapshots and add a snapshot first"
    [[ "${sqlite_writable-0}" == 0 ]] || fail "register this instance without --sqlite-writable and add a working database first"
    (( count += 1 ))
    [[ -z "$cap" ]] || (( count <= cap )) || fail "registering $instance_name would exceed SCHEMII_MAX_INSTANCES=$cap"
    instance_check_new_project
  fi
  instance_allocate
  if [[ -n ${SCHEMII_ARTISAN_LANE-} ]]; then
    artisan_register
  elif [[ ! -d "$isolated_state" ]]; then
    mkdir -m 700 -- "$isolated_state"
    if [[ ${2-} == --test-ai-prototype ]]; then
      trap 'instance_verify_stop_target; rm -f -- "$isolated_state"/{start,qa-startup,qa-deployment}.lock; rmdir -- "$isolated_state"' EXIT
    fi
  fi
  if (( count >= 3 )); then
    printf 'Warning: %s isolated instances are recorded. Each runs a full stack. Default steady-service limits (CPU/RAM): app 2/2g, metadata PostgreSQL 1/1g, target PostgreSQL 2/2g, ingress 0.5/128m, Pi 1/512m.\n' "$count" >&2
  fi
}

instance_record_port() (
  local temporary_file
  temporary_file="$(mktemp "$isolated_state/.last-port.XXXXXX")"
  trap 'rm -f -- "$temporary_file"' EXIT
  printf '%s\n' "$SCHEMII_TEST_APP_PORT" > "$temporary_file"
  mv -T -- "$temporary_file" "$isolated_state/last-port"
)

instance_state_paths() {
  SCHEMII_SECRET_DIRECTORY="$isolated_state/secrets"
  SCHEMII_TLS_DIRECTORY="$isolated_state/tls"
  SCHEMII_LAUNCH_LOCK_FILE="$isolated_state/start.lock"
  SCHEMII_QA_STATE_DIRECTORY="$isolated_state/testing"
  SCHEMII_QA_LOCK_DIRECTORY="$isolated_state"
  local path
  for path in "$SCHEMII_SECRET_DIRECTORY" "$SCHEMII_TLS_DIRECTORY" \
      "$isolated_state/qa-deployment.lock" "$isolated_state/qa-startup.lock"; do
    [[ ! -L "$path" ]] || fail "isolated stack state must not be symbolic: $path"
  done
}

instance_verify_stop_target() {
  # The directory entry's basename is the recorded name in the registry.
  [[ "$instance_name" =~ ^[a-z][a-z0-9-]{0,20}$ &&
     "$SCHEMII_STACK_PROJECT" == "schemii-test-$instance_name" &&
     "$SCHEMII_STACK_PROJECT" != schemii-test &&
     "$instance_directory" == /*/.schemii/isolated &&
     ! -L "$instance_directory" && ! -L "${instance_directory%/*}" &&
     "$isolated_state" == "$instance_directory/$instance_name" &&
     "${isolated_state##*/}" == "$instance_name" &&
     -d "$isolated_state" && ! -L "$isolated_state" ]] ||
    fail "refusing to stop an unverified isolated project"
}

instance_stop() {
  local key volume labels
  local -a volumes=()
  instance_verify_stop_target
  if (( destroy_data )); then
    if [[ -n ${SCHEMII_ARTISAN_LANE-} ]]; then project_images verify; fi
    # Only the two declared volume names are eligible. Inspect their actual
    # labels before stopping services, and never ask Compose to remove volumes.
    for key in schemii-test-postgres schemii-test-demo-postgres; do
      volume="${SCHEMII_STACK_PROJECT}_$key"
      labels="$(docker volume ls --filter "name=^${volume}$" \
        --format '{{.Name}}')"
      [[ -n "$labels" ]] || continue
      [[ "$labels" == "$volume" ]] || fail "ambiguous isolated volume: $volume"
      labels="$(docker volume inspect --format \
        '{{index .Labels "com.docker.compose.project"}}/{{index .Labels "com.docker.compose.volume"}}' "$volume")"
      [[ "$labels" == "$SCHEMII_STACK_PROJECT/$key" ]] || fail "ownership labels do not match for $volume"
      volumes+=("$volume")
    done
    # Down releases project networks as well as containers so the name can
    # be registered again. Only the checked volumes below may be deleted.
    docker "${compose_args[@]}" --profile ai-prototype-runtime down "${instance_down_args[@]}"
    for volume in "${volumes[@]}"; do
      docker volume rm "$volume" || fail "could not remove volume $volume; instance state retained"
    done
    if [[ -n ${SCHEMII_ARTISAN_LANE-} ]]; then artisan_verify_cleanup; fi
    instance_verify_stop_target
    rm -rf -- "$isolated_state"
    [[ ! -e $isolated_state && ! -L $isolated_state ]] || fail "isolated state still present"
    printf 'Destroyed instance %s: containers, database volumes and local state removed\n' "$instance_name"
  else
    docker "${compose_args[@]}" --profile ai-prototype-runtime rm --stop --force
    printf 'Stopped isolated Schemii stack %s (state retained at %s)\n' "$SCHEMII_STACK_PROJECT" "$isolated_state"
  fi
}

instance_setup_token() {
  # Keep values out of shell traces as well as launcher output.
  set +x
  local action="$1" file="$isolated_state/secrets/account_setup_token" token
  [[ ! -L "$isolated_state/secrets" && -f "$file" && ! -L "$file" ]] ||
    fail "saved setup token is missing or invalid; start the instance first"
  if [[ "$action" == show-setup-token ]]; then
    [[ "$(stat -c '%s' -- "$file")" == 65 ]] &&
      token="$(LC_ALL=C grep -aEx '[0-9a-f]{64}' -- "$file")" ||
      fail "saved setup token is missing or invalid; start the instance first"
    printf 'Use this token on the first-admin setup screen for instance %s. Keep it private.\n' \
      "$instance_name" >&2
    printf '%s\n' "$token"
    return
  fi

  SCHEMII_LAUNCH_LOCK_FILE="$isolated_state/start.lock"
  acquire_launch_lock
  local group_reference="$isolated_state/secrets/metadata_encryption_key"
  [[ -f "$group_reference" && ! -L "$group_reference" ]] ||
    fail "instance secret permissions are not initialized; start the instance first"
  (
    local temporary_file
    temporary_file="$(mktemp "$isolated_state/secrets/.account-setup-token.XXXXXX")"
    trap 'rm -f -- "$temporary_file"' EXIT
    openssl rand -hex 32 > "$temporary_file"
    chgrp --reference="$group_reference" "$temporary_file"
    chmod 640 "$temporary_file"
    mv -T -- "$temporary_file" "$file"
  )
  printf 'Setup token rotated. The app reads it at startup. Refresh with ./start.sh --name %s.\n' "$instance_name"
  printf 'Existing accounts are unaffected. The setup token is inert once the first administrator exists.\n'
}

# This file is for the host operator; Compose never mounts it.
instance_read_admin_credentials() {
  [[ ! -L "$isolated_state/secrets" && -f "$1" && ! -L "$1" &&
     "$(stat -c '%a' -- "$1")" == 600 ]] || return 1
  admin_credentials="$(<"$1")"
  [[ "$admin_credentials" =~ ^username=admin$'\n'password=[0-9a-f]{64}$ ]]
}

instance_show_admin_credentials() (
  set +x
  local admin_credentials
  instance_read_admin_credentials "$isolated_state/secrets/instance_admin_credentials" ||
    fail "saved administrator credentials are missing or invalid"
  printf 'Keep these credentials private. They belong to instance %s.\n' "$instance_name" >&2
  printf '%s\n' "$admin_credentials"
)

instance_print_admin_credentials_hint() {
  local admin_credentials file="$isolated_state/secrets/instance_admin_credentials"
  if instance_read_admin_credentials "$file" 2>/dev/null; then
    printf 'Saved administrator credentials: %s\n' "$file"
    printf 'Use ./start.sh --name %s --show-admin-credentials to display them privately.\n' "$instance_name"
  fi
}

instance_admin_warning() {
  printf 'Warning: %s The instance is running. A later start can retry automatic setup.\n' "$1" >&2
}

instance_auto_admin() (
  set +x
  local state response file="$SCHEMII_SECRET_DIRECTORY/instance_admin_credentials"
  local admin_credentials token temporary_file
  # Use only this instance's trust file and directory, even if the host trusts
  # another localhost certificate. Disable curlrc, proxies and redirects.
  local -a request=(curl -q --noproxy '*' --resolve "localhost:$SCHEMII_TEST_APP_PORT:127.0.0.1"
    --proto '=https' --cacert "$SCHEMII_TEST_TLS_CERTIFICATE" --capath "$SCHEMII_TLS_DIRECTORY"
    --fail --silent --connect-timeout 2 --max-time 8)
  if ! state="$("${request[@]}" "$SCHEMII_STACK_ORIGIN/api/v1/auth/status" 2>/dev/null |
    python3 -c '
import json, sys
status = json.load(sys.stdin)
if type(status) is not dict or status.get("enabled") is not True or type(status.get("setup_required")) is not bool:
    sys.exit(1)
print("required" if status["setup_required"] else "complete")
' 2>/dev/null)"; then
    instance_admin_warning "Could not read first-admin setup status."
    return
  fi
  if [[ "$state" == complete ]]; then
    if [[ -f "$file" && ! -L "$file" ]]; then
      printf 'Administrator setup already completed.\n'
    else
      printf 'Accounts already exist. This launcher has no saved administrator credentials.\n'
    fi
    return
  fi

  if [[ ! -f "$SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE" || -L "$SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE" ]] ||
     ! token="$(LC_ALL=C grep -aEx '[0-9a-f]{64}' -- "$SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE" 2>/dev/null)" ||
     [[ ! "$token" =~ ^[0-9a-f]{64}$ ]]; then
    instance_admin_warning "The saved setup token is missing or invalid."
    return
  fi
  if [[ ! -e "$file" && ! -L "$file" ]]; then
    if ! admin_credentials="$(openssl rand -hex 32 2>/dev/null)" ||
       [[ ! "$admin_credentials" =~ ^[0-9a-f]{64}$ ]] ||
       ! temporary_file="$(mktemp "$SCHEMII_SECRET_DIRECTORY/.instance-admin.XXXXXX" 2>/dev/null)"; then
      instance_admin_warning "Could not generate or stage administrator credentials."
      return
    fi
    trap 'rm -f -- "$temporary_file"' EXIT
    trap 'exit 0' HUP INT TERM
    if ! { chmod 600 "$temporary_file" &&
           printf 'username=admin\npassword=%s\n' "$admin_credentials" > "$temporary_file" &&
           mv -T -- "$temporary_file" "$file"; } 2>/dev/null; then
      instance_admin_warning "Could not save administrator credentials."
      return
    fi
  fi
  if ! instance_read_admin_credentials "$file" 2>/dev/null; then
    instance_admin_warning "Saved administrator credentials are invalid."
    return
  fi

  # Values have been checked as hexadecimal. The shell builtin writes JSON to
  # stdin, keeping credentials out of curl argv and away from response logging.
  if ! response="$(printf '{"username":"admin","display_name":"Administrator","password":"%s","setup_token":"%s"}' \
      "${admin_credentials##*password=}" "$token" |
    "${request[@]}" --header "Origin: $SCHEMII_STACK_ORIGIN" --header 'Content-Type: application/json' \
      --data-binary @- --output /dev/null --write-out '%{http_code}' \
      "$SCHEMII_STACK_ORIGIN/api/v1/auth/setup" 2>/dev/null)" || [[ ! "$response" =~ ^2[0-9]{2}$ ]]; then
    instance_admin_warning "First-admin setup request failed. Saved credentials were retained."
    return
  fi
  printf 'First administrator created.\n'
)

# Validate the dedicated directory before binding it into the app or probe.
# The native provider then pins the physical publication and all its bytes.
instance_duckdb_identity() (
  local dir="$duckdb_directory" file="$duckdb_directory/duckdb" gid
  [[ -n "$instance_name" && "$dir" == /* && "$dir" != *[[:cntrl:]]* &&
     -d "$dir" && "$(realpath -e -- "$dir")" == "$dir" && -f "$file" && ! -L "$file" ]] || return 1
  unset GLOBIGNORE
  shopt -s dotglob nullglob
  local entries=("$dir"/*)
  (( ${#entries[@]} == 1 )) || return 1
  gid=$(id -g "$UID") || return 1
  [[ "$(stat -c '%u:%g:%a' -- "$dir")" == "$UID:$gid:550" &&
     "$(stat -c '%u:%g:%a:%h' -- "$file")" == "$UID:$gid:440:1" ]] || return 1
  [[ -s "$file" && $(stat -c %s -- "$file") -le 67108864 ]] || return 1
  printf '%s:' "$gid"
  stat -c '%d:%i:%z:%s' -- "$dir" "$file"
)

instance_prepare_storage() {
  if (( sqlite_snapshots )); then source "$ROOT_DIR/dev/sqlite-snapshots.sh"; snapshot_prepare; fi
  if (( sqlite_writable )); then writable_prepare; fi
  if [[ -n "$duckdb_directory" ]]; then
    duckdb_stamp=$(instance_duckdb_identity) || fail "use an offline DuckDB publication as described in docs/duckdb.md"
    export SCHEMII_DUCKDB_DIRECTORY="$duckdb_directory" SCHEMII_DUCKDB_GID="${duckdb_stamp%%:*}"
    export SCHEMII_DUCKDB_BINDING=preflight
  fi
}

instance_storage_overlays() {
  if (( sqlite_snapshots )); then compose_args+=(--file "$ROOT_DIR/dev/compose.snapshots.yaml"); fi
  if (( sqlite_writable )); then compose_args+=(--file "$ROOT_DIR/dev/compose.writable.yaml"); fi
  if [[ -n "$duckdb_directory" ]]; then compose_args+=(--file "$ROOT_DIR/dev/compose.duckdb.yaml"); fi
}

instance_duckdb_check() {
  local current
  current=$(instance_duckdb_identity) && [[ "$current" == "$duckdb_stamp" ]] ||
    fail "the DuckDB publication changed during startup"
}

instance_duckdb_probe() {
  local verified
  instance_duckdb_check
  verified=$(docker "${compose_args[@]}" run --rm --no-deps -T schemii python -m schemii.common.duckdb.preflight) &&
    [[ "$verified" =~ ^resource_[a-f0-9]{32}:[1-9][0-9]{0,15}$ ]] ||
    fail "DuckDB image preflight failed before application replacement"
  instance_duckdb_check
  export SCHEMII_DUCKDB_BINDING="$verified"
}

instance_duckdb_reference() {
  printf 'DuckDB reference for POST /api/v1/admin/schemii-snapshots: {"backend":"duckdb","profileVersion":1,"resourceId":"%s","generation":%s}\n' \
    "${SCHEMII_DUCKDB_BINDING%:*}" "${SCHEMII_DUCKDB_BINDING#*:}"
}
