# Sourced by start.sh only for isolated desktop instances.

instance_root() {
  local common primary
  common="$(git -C "$ROOT_DIR" rev-parse --path-format=absolute --git-common-dir)" ||
    fail "could not locate the isolated instance directory"
  primary="$(git --git-dir="$common" worktree list --porcelain | sed -n '1s/^worktree //p')" ||
    fail "could not locate the primary worktree"
  [[ "$primary" == /* && -d "$primary" ]] || fail "the primary Git worktree is unavailable for isolated stack state"
  instance_directory="$primary/.schemii/isolated"
  [[ ! -L "$instance_directory" ]] || fail "the isolated instance directory must not be symbolic"
}

instance_inventory() {
  local state project port record label
  instance_ports=()
  instance_names=()
  named_ports=()
  for state in "$instance_directory"/schemii-test-p*; do
    [[ -e "$state" || -L "$state" ]] || continue
    project="${state##*/}"
    port="${project#schemii-test-p}"
    [[ -n "$port" && "$(normalize_port "$port")" == "$port" && "$port" != 8001 && -d "$state" && ! -L "$state" ]] ||
      fail "invalid isolated instance directory: $state"
    record="$state/instance-name"
    label=-
    # Earlier port-only launches recorded their identity in the directory name.
    if [[ -e "$record" || -L "$record" ]]; then
      [[ -f "$record" && ! -L "$record" ]] || fail "invalid instance identity in $state"
      label="$(<"$record")"
      [[ "$label" == "-" || "$label" =~ ^[a-z][a-z0-9-]{0,20}$ ]] || fail "invalid instance identity in $state"
    fi
    if [[ "$label" != "-" ]]; then
      [[ -z "${named_ports[$label]-}" ]] || fail "ambiguous isolated instance name: $label"
      named_ports[$label]="$port"
    fi
    instance_names[$port]="$label"
    instance_ports+=("$port")
  done
}

instance_list() {
  local rows project service status port
  local -A ingress=() seen=()
  if command -v docker >/dev/null 2>&1 &&
     rows="$(docker ps --all --filter label=com.docker.compose.project \
       --format '{{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}} {{.State}}' 2>/dev/null)"; then
    while read -r project service status; do
      [[ "$project" =~ ^schemii-test-p([0-9]+)$ ]] || continue
      port="${BASH_REMATCH[1]}"
      [[ "$(normalize_port "$port")" == "$port" && "$port" != 8001 ]] || continue
      case "$status" in running|created|restarting|removing|paused|exited|dead) ;; *) status=unknown ;; esac
      if [[ -z "${instance_names[$port]-}" && -z "${seen[$port]-}" ]]; then
        instance_ports+=("$port")
      fi
      seen[$port]="no ingress"
      if [[ "$service" == ingress ]]; then ingress[$port]="$status"; fi
    done <<< "$rows"
    status=stopped
  else
    status='docker status unknown'
  fi
  printf 'canonical (8001), not managed here\n'
  printf 'NAME\tPORT\tPROJECT\tURL\tSTATE DIRECTORY\tSTATUS\n'
  for port in "${instance_ports[@]}"; do
    project="schemii-test-p$port"
    printf '%s\t%s\t%s\thttps://localhost:%s\t%s\t%s\n' \
      "${instance_names[$port]:--}" "$port" "$project" "$port" "$instance_directory/$project" \
      "${ingress[$port]:-${seen[$port]:-$status}}"
  done
}

instance_pick_port() {
  local port listeners
  command -v ss >/dev/null 2>&1 || fail "--port auto requires ss; specify a numeric port instead"
  for (( port=8100; port<=8999; port++ )); do
    [[ -z "${instance_names[$port]-}" ]] || continue
    listeners="$(ss -H -ltn "sport = :$port")" || fail "could not check listeners; specify a numeric port instead"
    if [[ -z "$listeners" ]]; then
      SCHEMII_TEST_APP_PORT="$port"
      return
    fi
  done
  fail "no unclaimed port is available in 8100–8999"
}

instance_resolve() {
  local action="$1" port label count cap="${SCHEMII_MAX_INSTANCES-}" registry_fd staging
  local -a instance_ports
  local -A instance_names named_ports
  instance_root
  if [[ "$action" == start ]]; then
    command -v flock >/dev/null 2>&1 || fail "flock is required to register isolated instances"
    [[ -z "$cap" || "$cap" =~ ^[1-9][0-9]{0,4}$ ]] ||
      fail "SCHEMII_MAX_INSTANCES must be a positive integer of at most five digits"
    mkdir -p -m 700 -- "$instance_directory"
  fi
  if [[ -d "$instance_directory" ]]; then
    exec {registry_fd}<"$instance_directory"
    if [[ "$action" == start ]]; then
      flock --exclusive "$registry_fd" || fail "could not lock the instance directory"
    else
      flock --shared "$registry_fd" || fail "could not read the instance directory"
    fi
  fi
  instance_inventory
  if [[ "$action" == list ]]; then
    if [[ -n "${registry_fd-}" ]]; then exec {registry_fd}<&-; fi
    instance_list
    return
  fi
  port="$SCHEMII_TEST_APP_PORT"
  if [[ -n "$instance_name" && -n "${named_ports[$instance_name]-}" ]]; then
    [[ "$port" == auto || "$port" == "${named_ports[$instance_name]}" ]] ||
      fail "instance $instance_name is already registered on port ${named_ports[$instance_name]}"
    port="${named_ports[$instance_name]}"
  elif [[ "$port" == auto ]]; then
    [[ "$action" == start ]] || fail "select a recorded instance by name or numeric port"
    instance_pick_port
    port="$SCHEMII_TEST_APP_PORT"
  fi
  [[ "$(normalize_port "$port")" == "$port" && "$port" != 8001 ]] ||
    fail "instance management requires a non-canonical port"
  label="${instance_names[$port]-}"
  [[ -z "$instance_name" || -z "$label" || "$label" == "$instance_name" ]] ||
    fail "port $port is already registered to ${label/#-/an unnamed instance}"
  [[ "$action" == start || -n "$label" || "$action" == logs && -z "$instance_name" ]] ||
    fail "no recorded instance matches this selector"

  SCHEMII_TEST_APP_PORT="$port"
  SCHEMII_STACK_PROJECT="schemii-test-p$port"
  [[ "$SCHEMII_STACK_PROJECT" != schemii-test ]] || fail "refusing the canonical Compose project"
  isolated_state="$instance_directory/$SCHEMII_STACK_PROJECT"
  instance_display_name="${label:-${instance_name:--}}"
  if [[ "$action" == start ]]; then
    count="${#instance_ports[@]}"
    if [[ -z "$label" ]]; then
      (( count += 1 ))
      [[ -z "$cap" ]] || (( count <= cap )) ||
        fail "registering port $port would exceed SCHEMII_MAX_INSTANCES=$cap"
      staging="$(mktemp -d "$instance_directory/.register.XXXXXX")"
      ( umask 077; printf '%s\n' "$instance_display_name" > "$staging/instance-name" )
      mv -T -- "$staging" "$isolated_state"
    fi
    if (( count >= 3 )); then
      printf 'Warning: %s isolated instances are recorded. Each runs a full stack. Default steady-service limits (CPU/RAM): app 2/2g, metadata PostgreSQL 1/1g, target PostgreSQL 2/2g, ingress 0.5/128m, Pi 1/512m.\n' "$count" >&2
    fi
  fi
  if [[ -n "${registry_fd-}" ]]; then
    exec {registry_fd}<&-
  fi
}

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

instance_stop() {
  local key volume labels
  local -a volumes=()
  [[ "$SCHEMII_STACK_PROJECT" == "schemii-test-p$SCHEMII_TEST_APP_PORT" &&
     "$SCHEMII_STACK_PROJECT" != schemii-test && "$SCHEMII_TEST_APP_PORT" != 8001 &&
     "$isolated_state" == "$instance_directory/$SCHEMII_STACK_PROJECT" && -d "$isolated_state" ]] ||
    fail "refusing to stop an unverified isolated project"
  if (( destroy_data )); then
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
  fi
  docker "${compose_args[@]}" --profile ai-prototype-runtime rm --stop --force
  for volume in "${volumes[@]}"; do
    docker volume rm "$volume"
  done
  printf 'Stopped isolated Schemii stack %s (state retained at %s)\n' "$SCHEMII_STACK_PROJECT" "$isolated_state"
}
