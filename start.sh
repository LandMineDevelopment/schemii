#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ORIGINAL_ARGUMENTS=("$@")
# Reserved canonical desktop route and its fixed tailnet proxy.
CANONICAL_PORT=8001
CANONICAL_PREVIEW_ORIGIN=https://omarchy.taile4f57f.ts.net

fail() {
  printf 'Schemii startup error: %s\n' "$1" >&2
  exit 1
}

acquire_launch_lock() {
  mkdir -p -m 700 -- "$(dirname -- "$SCHEMII_LAUNCH_LOCK_FILE")"
  [[ ! -L "$SCHEMII_LAUNCH_LOCK_FILE" ]] || fail "SCHEMII_LAUNCH_LOCK_FILE must not be a symbolic link"
  # A mistyped override must never truncate an existing database or backup.
  [[ ! -e "$SCHEMII_LAUNCH_LOCK_FILE" || ( -f "$SCHEMII_LAUNCH_LOCK_FILE" &&
     "$(stat -c '%s:%h' -- "$SCHEMII_LAUNCH_LOCK_FILE")" == 0:1 ) ]] ||
    fail "SCHEMII_LAUNCH_LOCK_FILE must select a dedicated empty file"
  exec {SCHEMII_LAUNCH_LOCK_FD}>>"$SCHEMII_LAUNCH_LOCK_FILE"
  chmod 600 "$SCHEMII_LAUNCH_LOCK_FILE"
  if ! flock --nonblock "$SCHEMII_LAUNCH_LOCK_FD"; then
    fail "another ./start.sh lifecycle operation is already running"
  fi
}

ensure_docker_access() {
  if ! docker info >/dev/null 2>&1; then
    current_groups=" $(id -nG) "
    account_name="$(id -un)"
    account_groups=" $(id -nG "$account_name") "
    if [[ "$current_groups" != *" docker "* && "$account_groups" == *" docker "* ]]; then
      command -v newgrp >/dev/null 2>&1 || fail "the account has Docker access, but this session is stale and newgrp is unavailable; start a new login session"
      printf "Refreshing this process with the account's Docker group membership...\n" >&2
      printf -v restart_command 'exec %q' "${ROOT_DIR}/start.sh"
      for restart_argument in "${ORIGINAL_ARGUMENTS[@]}"; do
        printf -v escaped_restart_argument ' %q' "$restart_argument"
        restart_command+="$escaped_restart_argument"
      done
      # The replacement launcher must acquire the registry lock itself.
      if [[ -n "${instance_registry_fd-}" ]]; then exec {instance_registry_fd}<&-; fi
      exec newgrp docker -c "$restart_command"
    fi
    fail "Docker is unavailable; confirm that the daemon is running and the current account belongs to the docker group"
  fi
}

normalize_port() {
  [[ "$1" =~ ^[0-9]+$ ]] || return 1
  local port="${1#"${1%%[!0]*}"}"
  [[ -n "$port" && "${#port}" -le 5 ]] || return 1
  (( port >= 1024 && port <= 65535 )) || return 1
  printf '%s\n' "$port"
}

source "$ROOT_DIR/dev/instances.sh"

# Strip the launcher option before dispatching the remaining action and arguments.
port_option=
instance_name=
destroy_data=0
confirm_destroy=0
no_auto_admin=0
sqlite_snapshots=0
sqlite_writable=0
duckdb_directory=
action_arguments=()
while (( $# > 0 )); do
  case "$1" in
    --port)
      port="${2-}"
      if [[ "$port" != auto ]]; then
        port="$(normalize_port "$port")" || fail "--port requires auto or an integer from 1024 through 65535"
      fi
      [[ -z "$port_option" || "$port_option" == "$port" ]] || fail "conflicting --port options"
      port_option="$port"
      shift 2 ;;
    --name)
      [[ "${2-}" =~ ^[a-z][a-z0-9-]{0,20}$ ]] || fail "--name requires a lowercase label of 1–21 characters"
      [[ -z "$instance_name" || "$instance_name" == "$2" ]] || fail "conflicting --name options"
      instance_name="$2"
      shift 2 ;;
    --destroy-data) destroy_data=1; shift ;;
    --yes) confirm_destroy=1; shift ;;
    --no-auto-admin) no_auto_admin=1; shift ;;
    --sqlite-snapshots) sqlite_snapshots=1; shift ;;
    --sqlite-writable) sqlite_writable=1; shift ;;
    --duckdb-directory)
      [[ -z "$duckdb_directory" && "${2-}" == /* ]] || fail "provide one absolute --duckdb-directory"
      duckdb_directory="$2"; shift 2 ;;
    *) action_arguments+=("$1"); shift ;;
  esac
done
set -- "${action_arguments[@]}"
if [[ -n "$duckdb_directory" && ( -z "$instance_name" || $# != 0 ) ]]; then
  fail "--duckdb-directory requires an isolated --name and a normal start"
fi
if (( sqlite_snapshots && $# )); then fail "--sqlite-snapshots is only for normal starts"; fi
if (( sqlite_writable && $# )); then fail "--sqlite-writable is only for normal starts"; fi
if (( no_auto_admin )) && (( $# )); then fail "--no-auto-admin is only for isolated instance starts"; fi
if (( destroy_data || confirm_destroy )); then
  [[ "${1-}" == --stop && "$destroy_data" == 1 && "$confirm_destroy" == 1 ]] ||
    fail "--destroy-data and --yes must be used together with --stop"
fi
if [[ "${1-}" == --list ]]; then
  [[ $# == 1 && -z "$port_option$instance_name" ]] || fail "--list takes no instance selector"
  instance_resolve list; exit 0
fi

SCHEMII_STACK_PROJECT=schemii-test
case "${1-}" in
  --rehearse) source "$ROOT_DIR/testing/fleet/launcher.sh"; exit ;;
  --prepare-adapters|--check-adapters|--test-adapters|--prepare-artisan|--test-artisan)
    [[ $# == ${#ORIGINAL_ARGUMENTS[@]} ]] || fail "$1 takes no launch options"
    source "$ROOT_DIR/testing/${1##*-}.sh"
    exit ;;
  --snapshot-add|--snapshot-refresh|--snapshot-retire|--snapshot-list|--writable-add|--writable-retire|--writable-list)
    [[ -z "$port_option" ]] || fail "SQLite management takes no --port; select isolated instances by --name"
    case "$1:$#" in
      --snapshot-add:3|--snapshot-refresh:3|--snapshot-retire:2|--snapshot-list:1) ;;
      --writable-add:3|--writable-retire:2|--writable-list:1) ;;
      *) fail "invalid SQLite arguments; see ./start.sh --help" ;;
    esac
    if [[ -n "$instance_name" ]]; then
      instance_resolve sqlite
    else
      SCHEMII_TEST_APP_PORT="$(normalize_port "${SCHEMII_TEST_APP_PORT-$CANONICAL_PORT}")" ||
        fail "select an isolated SQLite store by --name"
      [[ "$SCHEMII_TEST_APP_PORT" == "$CANONICAL_PORT" ]] || fail "select an isolated SQLite store by --name"
    fi
    ;;
  --show-admin-credentials|--show-setup-token|--rotate-setup-token|--stop|--logs)
    if [[ "$1" == --logs && -z "$instance_name" ]]; then
      # The canonical launcher still supports its existing logs command.
      SCHEMII_TEST_APP_PORT="$(normalize_port "${port_option:-${SCHEMII_TEST_APP_PORT-$CANONICAL_PORT}}")" ||
        fail "--logs requires an explicit instance --name for isolated stacks"
      [[ "$SCHEMII_TEST_APP_PORT" == "$CANONICAL_PORT" ]] || fail "--logs requires an explicit instance --name for isolated stacks"
    else
      [[ -n "$instance_name" && -z "$port_option" &&
         ( "$1" == --logs && $# == 2 || "$1" != --logs && $# == 1 ) ]] ||
        fail "$1 requires an explicit instance --name and takes no --port"
      instance_resolve "${1#--}"
      if [[ "$1" == --show-admin-credentials ]]; then
        instance_show_admin_credentials
        exit 0
      fi
      if [[ "$1" == *-setup-token ]]; then
        instance_setup_token "${1#--}"
        exit 0
      fi
    fi
    ;;
  *)
    default_port="$CANONICAL_PORT"
    [[ -z "$instance_name" ]] || default_port=
    SCHEMII_TEST_APP_PORT="${port_option:-${SCHEMII_TEST_APP_PORT-$default_port}}"
    if [[ "$SCHEMII_TEST_APP_PORT" != auto && ( -n "$SCHEMII_TEST_APP_PORT" || -z "$instance_name" ) ]]; then
      SCHEMII_TEST_APP_PORT="$(normalize_port "$SCHEMII_TEST_APP_PORT")" ||
        fail "SCHEMII_TEST_APP_PORT must be an integer from 1024 through 65535"
    fi
    if [[ "$SCHEMII_TEST_APP_PORT" == "$CANONICAL_PORT" ]]; then
      (( ! no_auto_admin )) || fail "--no-auto-admin is only for isolated instance starts"
      [[ -z "$instance_name" ]] || fail "port $CANONICAL_PORT is reserved for the canonical stack"
    elif [[ "${1-}" != -h && "${1-}" != --help ]]; then
      if (( sqlite_snapshots || sqlite_writable )) && [[ -z "$instance_name" ]]; then
        fail "select an isolated SQLite store by --name"
      fi
      if (( $# )); then
        [[ $1 == --test-ai-prototype && $# == 1 && -n $instance_name ]] ||
          fail "use a normal start, a named management command or --name NAME --test-ai-prototype"
      fi
      instance_action=start
      [[ "${SCHEMII_RESET_MIGRATION_DEMO-0}" == 0 ]] || fail "SCHEMII_RESET_MIGRATION_DEMO requires the canonical port $CANONICAL_PORT"
      [[ -z "${SCHEMII_RUNTIME_RECEIPT-}${SCHEMII_START_TIMING_FILE-}" ]] ||
        fail "launcher timing and runtime receipts require the canonical port $CANONICAL_PORT"
      set +x
      command -v docker >/dev/null 2>&1 || fail "Docker is not installed or is not on PATH"
      ensure_docker_access
      instance_resolve "$instance_action" "${1-}"
    fi
    ;;
esac

SCHEMII_STACK_ORIGIN="https://localhost:${SCHEMII_TEST_APP_PORT}"
export SCHEMII_STACK_PROJECT
COMPOSE_FILE="${ROOT_DIR}/compose.test.yaml"

# Local Compose deployment configuration. Environment values may override these defaults.
SCHEMII_TEST_POSTGRES_PASSWORD_WAS_SET="${SCHEMII_TEST_POSTGRES_PASSWORD+x}"
SCHEMII_TEST_POSTGRES_DB="${SCHEMII_TEST_POSTGRES_DB-schemii_test}"
SCHEMII_TEST_POSTGRES_USER="${SCHEMII_TEST_POSTGRES_USER-schemii}"
SCHEMII_TEST_POSTGRES_PASSWORD="${SCHEMII_TEST_POSTGRES_PASSWORD-schemii-local-test}"
SCHEMII_METADATA_APP_USER="${SCHEMII_METADATA_APP_USER-schemii_metadata_app}"
SCHEMII_STARTUP_TIMEOUT="${SCHEMII_STARTUP_TIMEOUT-120}"
SCHEMII_TLS_DIRECTORY="${SCHEMII_TLS_DIRECTORY-${ROOT_DIR}/.schemii/tls}"
SCHEMII_TLS_CERTIFICATE_DAYS="${SCHEMII_TLS_CERTIFICATE_DAYS-365}"
SCHEMII_LAUNCH_LOCK_FILE="${SCHEMII_LAUNCH_LOCK_FILE-${ROOT_DIR}/.schemii/start.lock}"
SCHEMII_RESET_MIGRATION_DEMO="${SCHEMII_RESET_MIGRATION_DEMO-0}"
SCHEMII_DEMO_SCENARIO="${SCHEMII_DEMO_SCENARIO-baseline}"
SCHEMII_DEMO_SOURCE_REVISION="${SCHEMII_DEMO_SOURCE_REVISION-unknown+dirty}"
SCHEMII_DEMO_STATE_DIRECTORY="${SCHEMII_DEMO_STATE_DIRECTORY-}"
SCHEMII_LAUNCH_ACTION=start
SCHEMII_RECOVERY_DIRECTORY=
SCHEMII_TESTING_SPACE=all
SCHEMII_QA_STATE_DIRECTORY="${SCHEMII_QA_STATE_DIRECTORY-${ROOT_DIR}/.schemii/testing}"
SCHEMII_LOG_SERVICE=
SCHEMII_RUNTIME_RECEIPT="${SCHEMII_RUNTIME_RECEIPT-}"
SCHEMII_PI_PROTOTYPE_URL=http://ai-prototype-runtime:4097

usage() {
  printf 'Usage: %s [--port N] [--demo | --prepare-testing | --reset-testing SPACE | --check-testing-reset SPACE | --verify-testing [SPACE] | --prepare-testing-writable ACCOUNT | --reset-testing-writable ACCOUNT | --verify-testing-writable ACCOUNT | --backup [NEW_DIRECTORY] | --verify-backup DIRECTORY | --restore-backup-new DIRECTORY | --ai-prototype | --reset-demo [SCENARIO] | --reset-migration-demo | --list-demo-scenarios | --logs SERVICE | --test-ai-prototype | --test-ai-metadata | --remove-legacy-ai-data]\n' "$0"
  printf '  Isolated start: [--port N|auto] [--name NAME] [--no-auto-admin] [--duckdb-directory ABSOLUTE_DIR (requires --name)]\n'
  printf '  Private rehearsal: --name LABEL --port auto --rehearse APPS RUNTIMES INGRESS [--resize | --operator]\n  Verification: --prepare-adapters | --check-adapters | --test-adapters [--ddl | --metrics | --managed | --recovery [--claims | --upgrade] | --assistant | --owners N [--files | --bulk | --bulk-recovery | --controls | --turns | --credentials | --pi | --upgrades]] | --prepare-artisan [--base REF] | --test-artisan\n'
  printf '  Manage: --name NAME [--logs SERVICE | --stop [--destroy-data --yes]]\n'
  printf '  Token: --name NAME [--show-setup-token | --rotate-setup-token | --show-admin-credentials]\n'
  printf '  Inventory: --list. --port overrides SCHEMII_TEST_APP_PORT (default %s).\n' "$CANONICAL_PORT"
  printf '  SQLite: [--name NAME] [--sqlite-snapshots] [--sqlite-writable] (opt in for this start only)\n'
  printf '  Manage: [--name NAME] --snapshot-add ABSOLUTE_FILE LABEL | --snapshot-refresh ID ABSOLUTE_FILE | --snapshot-retire ID | --snapshot-list\n'
  printf '  Manage: [--name NAME] --writable-add ABSOLUTE_FILE LABEL | --writable-retire ID | --writable-list\n'
  printf '  Disable the relevant mount before changes. See docs/sqlite-snapshots.md and docs/sqlite-writable.md.\n'
}

list_demo_scenarios() {
  local manifest scenario title
  for manifest in "${ROOT_DIR}"/dev/postgres/demo-scenarios/*/manifest.json; do
    [[ -f "$manifest" ]] || continue
    scenario="$(basename -- "$(dirname -- "$manifest")")"
    title="$(sed -n 's/^[[:space:]]*"title":[[:space:]]*"\([^"]*\)".*/\1/p' "$manifest")"
    printf '%-24s %s\n' "$scenario" "$title"
  done
}

if (( $# > 0 )); then
  case "$1" in
    --snapshot-add|--snapshot-refresh|--snapshot-retire|--snapshot-list|--writable-add|--writable-retire|--writable-list)
      SCHEMII_LAUNCH_ACTION="${1#--}"
      ;;
    --demo)
      (( $# == 1 )) || { usage >&2; exit 2; }
      SCHEMII_LAUNCH_ACTION=demo
      # A demo launch always preserves existing source data and saved work.
      SCHEMII_RESET_MIGRATION_DEMO=0
      ;;
    --prepare-testing)
      (( $# == 1 )) || { usage >&2; exit 2; }
      SCHEMII_LAUNCH_ACTION=prepare-testing
      ;;
    --reset-testing|--verify-testing|--check-testing-reset)
      (( $# <= 2 )) || { usage >&2; exit 2; }
      [[ "$1" != "--reset-testing" || $# == 2 ]] || { usage >&2; exit 2; }
      SCHEMII_LAUNCH_ACTION="${1#--}"
      SCHEMII_TESTING_SPACE="${2-all}"
      [[ "$SCHEMII_TESTING_SPACE" == "all" || "$SCHEMII_TESTING_SPACE" =~ ^qa_[a-z_]+_[0-9]{3}$ ]] || { printf 'Invalid testing space\n' >&2; exit 2; }
      ;;
    --prepare-testing-writable|--reset-testing-writable|--verify-testing-writable)
      (( $# == 2 )) || { usage >&2; exit 2; }
      SCHEMII_LAUNCH_ACTION="${1#--}"
      SCHEMII_TESTING_SPACE="$2"
      [[ "$SCHEMII_TESTING_SPACE" == qa_designer_004 || "$SCHEMII_TESTING_SPACE" == qa_designer_010 || "$SCHEMII_TESTING_SPACE" == qa_designer_011 ]] || { printf 'Invalid writable testing account\n' >&2; exit 2; }
      ;;
    --backup)
      (( $# <= 2 )) || { usage >&2; exit 2; }
      SCHEMII_LAUNCH_ACTION=backup
      SCHEMII_RECOVERY_DIRECTORY="${2-}"
      ;;
    --verify-backup|--restore-backup-new)
      (( $# == 2 )) || { usage >&2; exit 2; }
      SCHEMII_LAUNCH_ACTION="${1#--}"
      SCHEMII_RECOVERY_DIRECTORY="$2"
      ;;
    --ai-prototype)
      (( $# == 1 )) || { usage >&2; exit 2; }
      SCHEMII_PI_PROTOTYPE_URL=http://ai-prototype-runtime:4097
      ;;
    --reset-demo)
      SCHEMII_RESET_MIGRATION_DEMO=1
      if (( $# == 2 )); then
        SCHEMII_DEMO_SCENARIO="$2"
      elif (( $# > 2 )); then
        usage >&2
        exit 2
      fi
      ;;
    --reset-migration-demo)
      (( $# == 1 )) || { usage >&2; exit 2; }
      SCHEMII_RESET_MIGRATION_DEMO=1
      SCHEMII_DEMO_SCENARIO=baseline
      ;;
    --list-demo-scenarios)
      (( $# == 1 )) || { usage >&2; exit 2; }
      list_demo_scenarios
      exit 0
      ;;
    --test-ai-metadata)
      (( $# == 1 )) || { usage >&2; exit 2; }
      SCHEMII_LAUNCH_ACTION=test-ai-metadata
      ;;
    --test-ai-prototype) (( $# == 1 )) || { usage >&2; exit 2; }; SCHEMII_LAUNCH_ACTION=test-ai-prototype ;;
    --remove-legacy-ai-data)
      (( $# == 1 )) || { usage >&2; exit 2; }
      SCHEMII_LAUNCH_ACTION=remove-legacy-ai-data
      ;;
    --stop)
      SCHEMII_LAUNCH_ACTION=stop
      ;;
    --logs)
      (( $# == 2 )) || { usage >&2; exit 2; }
      case "$2" in
        schemii|ai-prototype-runtime|ingress|metadata-bootstrap|demo-bootstrap|postgres-seed|qa-postgres)
          SCHEMII_LAUNCH_ACTION=logs
          SCHEMII_LOG_SERVICE="$2"
          ;;
        *) printf 'Unknown log service: %s\n' "$2" >&2; usage >&2; exit 2 ;;
      esac
      ;;
    -h|--help)
      (( $# == 1 )) || { usage >&2; exit 2; }
      usage
      exit 0
      ;;
    *) usage >&2; exit 2 ;;
  esac
fi

# Timing is opt-in for normal starts only. Disabled starts invoke no additional
# external programs. EXIT observes the original status; RETURN cleanup traps in
# certificate/secret helpers remain untouched. Only fixed phase names reach the
# writer, never command arguments, errors, service output or secret values.
SCHEMII_START_TIMING_ACTIVE=0
startup_timing_exit() {
  local launch_status="$?" outcome=failed
  trap - EXIT
  if (( SCHEMII_START_TIMING_ACTIVE )); then
    if (( launch_status == 0 )); then outcome=passed
    elif (( launch_status >= 128 )); then outcome=cancelled
    fi
    if ! python3 "$ROOT_DIR/scripts/ci/startup_timing.py" finish \
        "$SCHEMII_START_TIMING_FILE" "$SCHEMII_START_TIMING_TOKEN" \
        "$SCHEMII_START_TIMING_PHASE" "$outcome" "$SCHEMII_START_TIMING_PHASE_START" >/dev/null; then
      printf 'Schemii startup error: launcher timing receipt could not be completed\n' >&2
      # Keep a lifecycle failure's original status. A successful launch with
      # unusable requested evidence is explicitly unsuccessful to its caller.
      if (( launch_status == 0 )); then exit 1; fi
    fi
  fi
  # Returning from EXIT retains Bash's original exit/signal behavior.
  return 0
}

startup_timing_next() {
  if (( SCHEMII_START_TIMING_ACTIVE )); then
    local next_clock
    if ! next_clock="$(python3 "$ROOT_DIR/scripts/ci/startup_timing.py" phase \
        "$SCHEMII_START_TIMING_FILE" "$SCHEMII_START_TIMING_TOKEN" \
        "$SCHEMII_START_TIMING_PHASE" "$2" "$SCHEMII_START_TIMING_PHASE_START")"; then
      SCHEMII_START_TIMING_ACTIVE=0
      fail "launcher timing phase could not be recorded"
    fi
    SCHEMII_START_TIMING_PHASE_START="$next_clock"
    SCHEMII_START_TIMING_PHASE="$1"
  fi
}

# A QA coordinator holds this lease for its whole run, including manual testing.
# Resolve through Git so all linked worktrees protect the same deployment.
# FD 3 is deliberately inherited across the launcher's stale-group re-exec.
if [[ "$SCHEMII_TEST_APP_PORT" != "$CANONICAL_PORT" ]]; then
  instance_state_paths
elif [[ "$SCHEMII_LAUNCH_ACTION" != logs ]]; then
  command -v git >/dev/null 2>&1 || fail "Git is required to resolve the shared deployment lease"
  command -v flock >/dev/null 2>&1 || fail "flock is required to serialize local application lifecycle changes"
  SCHEMII_QA_LOCK_DIRECTORY="$(git -C "$ROOT_DIR" rev-parse --path-format=absolute --git-common-dir)" || fail "could not resolve the shared deployment lease directory"
  if [[ -z "${SCHEMII_SECRET_DIRECTORY+x}" || "$SCHEMII_LAUNCH_ACTION" == demo ||
        "$SCHEMII_LAUNCH_ACTION" == snapshot-* || "$sqlite_snapshots" == 1 ||
        "$SCHEMII_LAUNCH_ACTION" == writable-* || "$sqlite_writable" == 1 ]]; then
    # Linked worktrees share a stable state owner for the canonical Compose project.
    SCHEMII_PRIMARY_WORKTREE_ROOT="$(git --git-dir="$SCHEMII_QA_LOCK_DIRECTORY" worktree list --porcelain \
      | sed -n '1s/^worktree //p')" || fail "could not resolve the primary Git worktree for shared stack secrets"
    [[ -n "$SCHEMII_PRIMARY_WORKTREE_ROOT" && -d "$SCHEMII_PRIMARY_WORKTREE_ROOT" ]] ||
      fail "the primary Git worktree is unavailable; set SCHEMII_SECRET_DIRECTORY to the retained stack secrets"
    if [[ -z "${SCHEMII_SECRET_DIRECTORY+x}" ]]; then
      SCHEMII_SECRET_DIRECTORY="${SCHEMII_PRIMARY_WORKTREE_ROOT}/.schemii/secrets"
    fi
    if [[ "$SCHEMII_LAUNCH_ACTION" == demo ]]; then
      SCHEMII_DEMO_STATE_DIRECTORY="${SCHEMII_DEMO_STATE_DIRECTORY:-${SCHEMII_PRIMARY_WORKTREE_ROOT}/.schemii/demo}"
      [[ "$SCHEMII_DEMO_STATE_DIRECTORY" == /* ]] || fail "demo state directory must be an absolute path"
      [[ -f "$ROOT_DIR/dev/demo/prepare.py" ]] || fail "demo preparation helper is missing"
    fi
  fi
fi
if [[ "$SCHEMII_LAUNCH_ACTION" != logs ]]; then
  SCHEMII_QA_LOCK_FILE="${SCHEMII_QA_LOCK_DIRECTORY}/qa-deployment.lock"
  SCHEMII_QA_GATE_FILE="${SCHEMII_QA_LOCK_DIRECTORY}/qa-startup.lock"
  if [[ -n "${SCHEMII_QA_GATE_FD+x}" ]]; then
    [[ "$SCHEMII_QA_GATE_FD" == "4" && "$(readlink -- /proc/$$/fd/4 2>/dev/null || true)" == "$SCHEMII_QA_GATE_FILE" ]] || fail "inherited QA startup gate does not match this repository"
    flock --nonblock 4 || fail "QA startup gate is unavailable"
  else
    exec 4>"$SCHEMII_QA_GATE_FILE"
    flock --nonblock 4 || fail "another launch or QA preparation holds the startup gate"
    export SCHEMII_QA_GATE_FD=4
  fi
  if [[ -n "${SCHEMII_QA_LEASE_FD+x}" ]]; then
    [[ "${SCHEMII_QA_LEASE_MODE-exclusive}" == "exclusive" ]] || fail "a shared QA run cannot rebuild or reset the deployment"
    [[ "$SCHEMII_QA_LEASE_FD" == "3" ]] || fail "SCHEMII_QA_LEASE_FD must identify inherited descriptor 3"
    [[ "$(readlink -- "/proc/$$/fd/3" 2>/dev/null || true)" == "$SCHEMII_QA_LOCK_FILE" ]] || fail "inherited QA deployment lease does not match this repository"
    flock --nonblock 3 || fail "inherited QA deployment lease is not available"
  else
    exec 3>"$SCHEMII_QA_LOCK_FILE"
    flock --nonblock 3 || fail "the deployment is leased by another launch or QA run; finish that run before rebuilding or resetting"
    export SCHEMII_QA_LEASE_FD=3
    export SCHEMII_QA_LEASE_MODE=exclusive
  fi
fi

# Canonical logs need neither Git nor stack secrets.
if [[ -z "${SCHEMII_SECRET_DIRECTORY+x}" ]]; then
  SCHEMII_SECRET_DIRECTORY="${ROOT_DIR}/.schemii/secrets"
fi

if [[ ! "$SCHEMII_STARTUP_TIMEOUT" =~ ^[0-9]+$ ]] || (( 10#$SCHEMII_STARTUP_TIMEOUT < 1 || 10#$SCHEMII_STARTUP_TIMEOUT > 600 )); then
  fail "SCHEMII_STARTUP_TIMEOUT must be an integer from 1 through 600 seconds"
fi
if [[ ! "$SCHEMII_TLS_CERTIFICATE_DAYS" =~ ^[0-9]+$ ]] || (( 10#$SCHEMII_TLS_CERTIFICATE_DAYS < 1 || 10#$SCHEMII_TLS_CERTIFICATE_DAYS > 3650 )); then
  fail "SCHEMII_TLS_CERTIFICATE_DAYS must be an integer from 1 through 3650"
fi
[[ -n "$SCHEMII_TEST_POSTGRES_DB" ]] || fail "SCHEMII_TEST_POSTGRES_DB must not be empty"
[[ -n "$SCHEMII_TEST_POSTGRES_USER" ]] || fail "SCHEMII_TEST_POSTGRES_USER must not be empty"
[[ -n "$SCHEMII_TEST_POSTGRES_PASSWORD" ]] || fail "SCHEMII_TEST_POSTGRES_PASSWORD must not be empty"
[[ "$SCHEMII_TEST_POSTGRES_DB" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || fail "SCHEMII_TEST_POSTGRES_DB must be a lowercase PostgreSQL identifier"
[[ "$SCHEMII_TEST_POSTGRES_USER" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || fail "SCHEMII_TEST_POSTGRES_USER must be a lowercase PostgreSQL identifier"
[[ "$SCHEMII_METADATA_APP_USER" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || fail "SCHEMII_METADATA_APP_USER must be a lowercase PostgreSQL identifier"
[[ "$SCHEMII_METADATA_APP_USER" != "$SCHEMII_TEST_POSTGRES_USER" ]] || fail "SCHEMII_METADATA_APP_USER must differ from the metadata bootstrap user"
[[ "$SCHEMII_TEST_POSTGRES_USER" != "schemii_demo_admin" ]] || fail "SCHEMII_TEST_POSTGRES_USER must differ from the demo bootstrap user"
[[ "$SCHEMII_TEST_POSTGRES_PASSWORD" != *$'\n'* ]] || fail "SCHEMII_TEST_POSTGRES_PASSWORD must be a single line"
[[ -n "$SCHEMII_SECRET_DIRECTORY" ]] || fail "SCHEMII_SECRET_DIRECTORY must not be empty"
[[ "$SCHEMII_LAUNCH_LOCK_FILE" == /* ]] || fail "SCHEMII_LAUNCH_LOCK_FILE must be an absolute path"
[[ "$SCHEMII_RESET_MIGRATION_DEMO" == "0" || "$SCHEMII_RESET_MIGRATION_DEMO" == "1" ]] || fail "SCHEMII_RESET_MIGRATION_DEMO must be 0 or 1"
[[ "$SCHEMII_DEMO_SCENARIO" =~ ^[a-z0-9]+(-[a-z0-9]+)*$ ]] || fail "demo scenario must be a kebab-case identifier"
[[ -f "${ROOT_DIR}/dev/postgres/demo-scenarios/${SCHEMII_DEMO_SCENARIO}/manifest.json" ]] || fail "unknown demo scenario: ${SCHEMII_DEMO_SCENARIO}"
[[ -f "$COMPOSE_FILE" ]] || fail "Compose definition is missing at ${COMPOSE_FILE}"

if (( sqlite_writable )) || [[ "$SCHEMII_LAUNCH_ACTION" == writable-* ]]; then
  source "$ROOT_DIR/dev/sqlite-writable.sh"
  writable_check_paths "$@"
fi

if [[ "$SCHEMII_LAUNCH_ACTION" == snapshot-* || "$SCHEMII_LAUNCH_ACTION" == writable-* ]]; then
  # Listing and recovery inspection need only the local files. Mutations also
  # require proof that no container still owns the selected SQLite mount.
  if [[ "$SCHEMII_LAUNCH_ACTION" != *-list ]]; then
    command -v docker >/dev/null 2>&1 || fail "Docker is not installed or is not on PATH"
    ensure_docker_access
  fi
  acquire_launch_lock
  if [[ "$SCHEMII_LAUNCH_ACTION" == writable-* ]]; then
    writable_manage "$@"
  else
    source "$ROOT_DIR/dev/sqlite-snapshots.sh"
    snapshot_manage "$@"
  fi
  exit 0
fi

command -v docker >/dev/null 2>&1 || fail "Docker is not installed or is not on PATH"
docker compose version >/dev/null 2>&1 || fail "the Docker Compose plugin is unavailable"
command -v openssl >/dev/null 2>&1 || fail "OpenSSL is required to create the local HTTPS certificate"
command -v flock >/dev/null 2>&1 || fail "flock is required to serialize local application lifecycle changes"
if [[ -n "$SCHEMII_RUNTIME_RECEIPT" ]] &&
   [[ "$SCHEMII_LAUNCH_ACTION" == start || "$SCHEMII_LAUNCH_ACTION" == prepare-testing ]]; then
  [[ "$SCHEMII_RUNTIME_RECEIPT" == /* ]] || fail "SCHEMII_RUNTIME_RECEIPT must be an absolute private path"
  [[ ! -e "$SCHEMII_RUNTIME_RECEIPT" && ! -L "$SCHEMII_RUNTIME_RECEIPT" ]] || fail "the runtime receipt already exists; use a new task-owned path"
  command -v node >/dev/null 2>&1 || fail "Node is required for the optional runtime observation receipt"
fi

SCHEMII_TEST_TLS_CERTIFICATE="${SCHEMII_TLS_DIRECTORY}/localhost.crt"
SCHEMII_TEST_TLS_PRIVATE_KEY="${SCHEMII_TLS_DIRECTORY}/localhost.key"
SCHEMII_METADATA_BOOTSTRAP_PASSWORD_SECRET_FILE="${SCHEMII_SECRET_DIRECTORY}/metadata_password"
SCHEMII_METADATA_APP_PASSWORD_SECRET_FILE="${SCHEMII_SECRET_DIRECTORY}/metadata_app_password"
SCHEMII_DEMO_ADMIN_PASSWORD_SECRET_FILE="${SCHEMII_SECRET_DIRECTORY}/demo_admin_password"
SCHEMII_DEMO_TARGET_PASSWORD_SECRET_FILE="${SCHEMII_SECRET_DIRECTORY}/demo_target_password"
SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE="${SCHEMII_SECRET_DIRECTORY}/metadata_encryption_key"
SCHEMII_OPENCODE_PASSWORD_SECRET_FILE="${SCHEMII_SECRET_DIRECTORY}/opencode_password"
SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE="${SCHEMII_SECRET_DIRECTORY}/account_setup_token"

compose_args=(
  compose
  --project-name "$SCHEMII_STACK_PROJECT"
  --project-directory "$ROOT_DIR"
  --file "$COMPOSE_FILE"
)
if [[ "$SCHEMII_TEST_APP_PORT" != "$CANONICAL_PORT" ]]; then
  # The isolated stack uses only the portable base, with no canonical .env or overlays.
  compose_args+=(--env-file /dev/null)
  unset COMPOSE_PROFILES
  export SCHEMII_TEST_APP_PORT
  export SCHEMII_E2E_BASE_URL="$SCHEMII_STACK_ORIGIN"
  export SCHEMII_TARGET_EGRESS_MODE=internal-only
  export SCHEMII_ALLOWED_TARGET_HOSTS=demo-postgres,postgres
  if [[ "$SCHEMII_LAUNCH_ACTION" == start ]]; then
    printf 'Isolated Schemii stack %s on %s\n' "$SCHEMII_STACK_PROJECT" "$SCHEMII_STACK_ORIGIN"
    printf 'Instance name: %s — use --name %s to manage it\n' "$instance_name" "$instance_name"
    printf '  Secrets: %s\n  TLS: %s\n  QA state: %s\n  Launch lock: %s\n  QA locks: %s/{qa-deployment.lock,qa-startup.lock,qa-account-leases}\n' \
      "$SCHEMII_SECRET_DIRECTORY" "$SCHEMII_TLS_DIRECTORY" "$SCHEMII_QA_STATE_DIRECTORY" \
      "$SCHEMII_LAUNCH_LOCK_FILE" "$SCHEMII_QA_LOCK_DIRECTORY"
  fi
fi

certificate_is_current() {
  local certificate_text certificate_modulus key_modulus
  [[ -f "$SCHEMII_TEST_TLS_CERTIFICATE" && -f "$SCHEMII_TEST_TLS_PRIVATE_KEY" ]] || return 1
  openssl x509 -in "$SCHEMII_TEST_TLS_CERTIFICATE" -noout -checkend 604800 >/dev/null 2>&1 || return 1
  certificate_text="$(openssl x509 -in "$SCHEMII_TEST_TLS_CERTIFICATE" -noout -text 2>/dev/null)" || return 1
  [[ "$certificate_text" == *"DNS:localhost, IP Address:127.0.0.1"* ]] || return 1
  [[ "$certificate_text" == *"CA:FALSE"* ]] || return 1
  [[ "$certificate_text" == *"TLS Web Server Authentication"* ]] || return 1
  certificate_modulus="$(openssl x509 -in "$SCHEMII_TEST_TLS_CERTIFICATE" -noout -modulus 2>/dev/null)" || return 1
  key_modulus="$(openssl rsa -in "$SCHEMII_TEST_TLS_PRIVATE_KEY" -noout -modulus 2>/dev/null)" || return 1
  [[ "$certificate_modulus" == "$key_modulus" ]]
}

create_local_certificate() {
  mkdir -p -- "$SCHEMII_TLS_DIRECTORY"
  chmod 750 "$SCHEMII_TLS_DIRECTORY"
  local temporary_directory
  temporary_directory="$(mktemp -d "${SCHEMII_TLS_DIRECTORY}/.generate.XXXXXX")"
  trap 'rm -rf -- "$temporary_directory"' RETURN
  openssl req -x509 -newkey rsa:2048 -sha256 -nodes \
    -days "$SCHEMII_TLS_CERTIFICATE_DAYS" \
    -subj "/CN=localhost" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
    -addext "basicConstraints=critical,CA:FALSE" \
    -addext "keyUsage=critical,digitalSignature,keyEncipherment" \
    -addext "extendedKeyUsage=serverAuth" \
    -keyout "${temporary_directory}/localhost.key" \
    -out "${temporary_directory}/localhost.crt" >/dev/null 2>&1
  chmod 640 "${temporary_directory}/localhost.key"
  chmod 644 "${temporary_directory}/localhost.crt"
  mv -- "${temporary_directory}/localhost.key" "$SCHEMII_TEST_TLS_PRIVATE_KEY"
  mv -- "${temporary_directory}/localhost.crt" "$SCHEMII_TEST_TLS_CERTIFICATE"
  rmdir -- "$temporary_directory"
  trap - RETURN
}

if [[ "${instance_action-}" != start ]]; then
  ensure_docker_access
fi

if [[ "$SCHEMII_TEST_APP_PORT" != "$CANONICAL_PORT" ]]; then
  if [[ "$SCHEMII_LAUNCH_ACTION" == logs ]]; then
    exec docker "${compose_args[@]}" --profile ai-prototype-runtime logs --no-color --tail 200 "$SCHEMII_LOG_SERVICE"
  fi
  for state_file in "$SCHEMII_TEST_TLS_CERTIFICATE" "$SCHEMII_TEST_TLS_PRIVATE_KEY" \
      "$SCHEMII_METADATA_BOOTSTRAP_PASSWORD_SECRET_FILE" "$SCHEMII_METADATA_APP_PASSWORD_SECRET_FILE" \
      "$SCHEMII_DEMO_ADMIN_PASSWORD_SECRET_FILE" "$SCHEMII_DEMO_TARGET_PASSWORD_SECRET_FILE" \
      "$SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE" "$SCHEMII_OPENCODE_PASSWORD_SECRET_FILE" \
      "$SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE"; do
    [[ ! -L "$state_file" ]] || fail "isolated stack state must not be symbolic: ${state_file}"
  done
fi

# Preflight (arguments, deployment lease, configuration and runtime access) is
# deliberately outside the receipt. Start only after stale-group re-exec has
# resolved, so no timing state changes the supported exec or signal contract.
if [[ "$SCHEMII_LAUNCH_ACTION" == start && -n "${SCHEMII_START_TIMING_FILE-}" ]]; then
  command -v python3 >/dev/null 2>&1 || fail "Python 3 is required only when launcher timing is enabled"
  SCHEMII_START_TIMING_TOKEN="$(python3 "$ROOT_DIR/scripts/ci/startup_timing.py" begin \
    "$SCHEMII_START_TIMING_FILE" "$ROOT_DIR")" || fail "launcher timing receipt could not be created"
  SCHEMII_START_TIMING_PHASE_START="${SCHEMII_START_TIMING_TOKEN##*:}"
  SCHEMII_START_TIMING_PHASE=preparation
  SCHEMII_START_TIMING_ACTIVE=1
  trap startup_timing_exit EXIT
fi

acquire_launch_lock

instance_prepare_storage

if [[ "$SCHEMII_LAUNCH_ACTION" == stop ]]; then
  instance_stop
  exit 0
fi

# Include the QA service on every launch once initialized; normal --remove-orphans
# must not remove a portable testing database between runs.
if [[ "$SCHEMII_TEST_APP_PORT" == "$CANONICAL_PORT" && -f "${SCHEMII_QA_STATE_DIRECTORY}/registry.json" ]]; then
  source "$ROOT_DIR/testing/launcher.sh"
  testing_database_init_writable_registry
  compose_args+=(--file "${ROOT_DIR}/testing/compose.yaml")
fi
export SCHEMII_QA_STATE_DIRECTORY
# Optional machine-local target networks; never part of the portable base stack.
if [[ "$SCHEMII_TEST_APP_PORT" == "$CANONICAL_PORT" && -f "${ROOT_DIR}/.schemii/compose.local.yaml" ]]; then
  compose_args+=(--file "${ROOT_DIR}/.schemii/compose.local.yaml")
fi
instance_storage_overlays

if [[ "$SCHEMII_LAUNCH_ACTION" == "backup" || "$SCHEMII_LAUNCH_ACTION" == "verify-backup" || "$SCHEMII_LAUNCH_ACTION" == "restore-backup-new" ]]; then
  # Recovery deliberately runs before secret generation or normal stack mutation.
  source "$ROOT_DIR/dev/recovery/recovery.sh"
  recovery_main
  exit 0
fi

if [[ "$SCHEMII_LAUNCH_ACTION" == "remove-legacy-ai-data" ]]; then
  # Exact former Compose volume only; never prune or remove active mounted data.
  legacy_ai_volume="${SCHEMII_STACK_PROJECT}_schemii-test-opencode-data"
  legacy_ai_match="$(docker volume ls --filter "name=^${legacy_ai_volume}$" --format '{{.Name}}')"
  if [[ -z "$legacy_ai_match" ]]; then
    printf 'No unused OpenCode data volume remains.\n'
    exit 0
  fi
  [[ "$legacy_ai_match" == "$legacy_ai_volume" ]] || fail "ambiguous legacy AI volume identity"
  legacy_ai_labels="$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}/{{index .Labels "com.docker.compose.volume"}}' "$legacy_ai_volume")"
  [[ "$legacy_ai_labels" == "${SCHEMII_STACK_PROJECT}/schemii-test-opencode-data" ]] || fail "legacy AI volume ownership labels do not match"
  legacy_ai_users="$(docker ps --all --filter "volume=${legacy_ai_volume}" --format '{{.ID}}')"
  [[ -z "$legacy_ai_users" ]] || fail "legacy AI volume is still attached to a container; refusing removal"
  docker volume rm "$legacy_ai_volume"
  printf 'Removed unused OpenCode credentials/history. This cannot be undone without a separate backup. Current Pi and database data were not touched.\n'
  exit 0
fi

if [[ "$SCHEMII_LAUNCH_ACTION" == "test-ai-prototype" ]]; then
  if [[ -n $instance_name ]]; then
    trap 'project_images remove; project_images absent; destroy_data=1; instance_stop' EXIT
  fi
  printf 'Building the isolated AI prototype test image...\n'
  if ! docker "${compose_args[@]}" --profile ai-prototype build ai-prototype; then
    fail "the AI prototype test image could not be built"
  fi
  printf 'Running AI prototype tests without network access...\n'
  docker "${compose_args[@]}" --profile ai-prototype run --rm --no-deps -T ai-prototype
  exit
fi

if [[ -n "$SCHEMII_PI_PROTOTYPE_URL" ]]; then
  compose_args+=(--profile ai-prototype-runtime)
fi

if [[ "$SCHEMII_LAUNCH_ACTION" != logs ]]; then instance_public_origins; fi

if ! certificate_is_current; then
  printf 'Creating a persistent local HTTPS certificate for localhost and 127.0.0.1...\n'
  create_local_certificate
fi
SCHEMII_TLS_READER_GID="$(stat -c '%g' "$SCHEMII_TEST_TLS_PRIVATE_KEY")"

write_secret() {
  local destination="$1"
  local value="$2"
  local temporary_stem="$3"
  mkdir -p -- "$SCHEMII_SECRET_DIRECTORY"
  chmod 750 "$SCHEMII_SECRET_DIRECTORY"
  local temporary_file
  temporary_file="$(mktemp "${SCHEMII_SECRET_DIRECTORY}/.${temporary_stem}.XXXXXX")"
  trap 'rm -f -- "$temporary_file"' RETURN
  printf '%s\n' "$value" > "$temporary_file"
  chmod 640 "$temporary_file"
  mv -- "$temporary_file" "$destination"
  trap - RETURN
}

secret_is_valid() {
  local secret_file="$1"
  [[ -f "$secret_file" ]] || return 1
  [[ "$(wc -l < "$secret_file")" == "1" ]] || return 1
  [[ -n "$(sed -n '1p' "$secret_file")" ]]
}

ensure_configured_secret() {
  local secret_file="$1"
  local configured_value="$2"
  local explicitly_configured="$3"
  local label="$4"
  if [[ -e "$secret_file" ]]; then
    secret_is_valid "$secret_file" || fail "the existing ${label} secret is invalid"
    chmod 640 "$secret_file"
    if [[ "$explicitly_configured" == "x" ]] \
        && [[ "$(sed -n '1p' "$secret_file")" != "$configured_value" ]]; then
      fail "SCHEMII_TEST_POSTGRES_PASSWORD does not match the persisted ${label} secret; restore the prior value before starting"
    fi
    return
  fi
  write_secret "$secret_file" "$configured_value" "$label"
}

ensure_random_secret() {
  local secret_file="$1"
  local label="$2"
  if [[ -e "$secret_file" ]]; then
    secret_is_valid "$secret_file" || fail "the existing ${label} secret is invalid"
    chmod 640 "$secret_file"
    return
  fi
  write_secret "$secret_file" "$(openssl rand -hex 32)" "$label"
}

metadata_encryption_key_is_valid() {
  [[ -f "$SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE" ]] || return 1
  local decoded_file decoded_size
  decoded_file="$(mktemp "${SCHEMII_SECRET_DIRECTORY}/.decoded-key.XXXXXX")"
  if ! openssl base64 -d -A \
      -in "$SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE" \
      -out "$decoded_file" 2>/dev/null; then
    rm -f -- "$decoded_file"
    return 1
  fi
  decoded_size="$(stat -c '%s' "$decoded_file")"
  rm -f -- "$decoded_file"
  [[ "$decoded_size" == "32" ]]
}

create_metadata_encryption_key() {
  local temporary_file
  temporary_file="$(mktemp "${SCHEMII_SECRET_DIRECTORY}/.metadata-key.XXXXXX")"
  trap 'rm -f -- "$temporary_file"' RETURN
  openssl rand -base64 32 | tr -d '\n' > "$temporary_file"
  printf '\n' >> "$temporary_file"
  chmod 640 "$temporary_file"
  mv -- "$temporary_file" "$SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE"
  trap - RETURN
}

mkdir -p -- "$SCHEMII_SECRET_DIRECTORY"
chmod 750 "$SCHEMII_SECRET_DIRECTORY"
ensure_random_secret \
  "$SCHEMII_METADATA_BOOTSTRAP_PASSWORD_SECRET_FILE" \
  "metadata-bootstrap-password"
ensure_configured_secret \
  "$SCHEMII_DEMO_TARGET_PASSWORD_SECRET_FILE" \
  "$SCHEMII_TEST_POSTGRES_PASSWORD" \
  "$SCHEMII_TEST_POSTGRES_PASSWORD_WAS_SET" \
  "demo-target-password"
ensure_random_secret "$SCHEMII_METADATA_APP_PASSWORD_SECRET_FILE" "metadata-app-password"
ensure_random_secret "$SCHEMII_DEMO_ADMIN_PASSWORD_SECRET_FILE" "demo-admin-password"
ensure_random_secret "$SCHEMII_OPENCODE_PASSWORD_SECRET_FILE" "opencode-password"
ensure_random_secret "$SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE" "account-setup-token"
if ! metadata_encryption_key_is_valid; then
  if [[ -e "$SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE" ]]; then
    fail "the existing metadata encryption key is invalid; restore the original 256-bit base64 key"
  fi
  printf 'Creating a persistent metadata credential encryption key...\n'
  create_metadata_encryption_key
fi
SCHEMII_SECRET_READER_GID="$(stat -c '%g' "$SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE")"
# A stale-group recovery shell may create a new secret with another primary group.
chgrp --reference="$SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE" "$SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE"

export SCHEMII_TEST_APP_PORT
export SCHEMII_TEST_POSTGRES_DB
export SCHEMII_TEST_POSTGRES_USER
export SCHEMII_TEST_POSTGRES_PASSWORD
export SCHEMII_METADATA_APP_USER
export SCHEMII_TEST_TLS_CERTIFICATE
export SCHEMII_TEST_TLS_PRIVATE_KEY
export SCHEMII_TLS_READER_GID
export SCHEMII_METADATA_BOOTSTRAP_PASSWORD_SECRET_FILE
export SCHEMII_METADATA_APP_PASSWORD_SECRET_FILE
export SCHEMII_DEMO_ADMIN_PASSWORD_SECRET_FILE
export SCHEMII_DEMO_TARGET_PASSWORD_SECRET_FILE
export SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE
export SCHEMII_OPENCODE_PASSWORD_SECRET_FILE
export SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE
export SCHEMII_PI_PROTOTYPE_URL
export SCHEMII_SECRET_READER_GID
export SCHEMII_RESET_MIGRATION_DEMO
if [[ "$SCHEMII_RESET_MIGRATION_DEMO" == "1" ]]; then
  if command -v git >/dev/null 2>&1 \
      && SCHEMII_DEMO_SOURCE_REVISION="$(git -C "$ROOT_DIR" rev-parse HEAD 2>/dev/null)"; then
    if [[ -n "$(git -C "$ROOT_DIR" status --porcelain --untracked-files=normal)" ]]; then
      SCHEMII_DEMO_SOURCE_REVISION+="+dirty"
    fi
  else
    SCHEMII_DEMO_SOURCE_REVISION="unknown+dirty"
  fi
fi
export SCHEMII_DEMO_SCENARIO
export SCHEMII_DEMO_SOURCE_REVISION

if [[ "$SCHEMII_TEST_APP_PORT" == "$CANONICAL_PORT" && -f "${SCHEMII_QA_STATE_DIRECTORY}/registry.json" ]]; then
  # Resolve overlays first so adding the QA target never drops a machine's
  # existing allowed targets (for example organization-postgres).
  SCHEMII_QA_EFFECTIVE_ALLOWED_TARGET_HOSTS="$(docker "${compose_args[@]}" config --format json | python -c 'import json,sys; raw=json.load(sys.stdin)["services"]["schemii"]["environment"].get("SCHEMII_ALLOWED_TARGET_HOSTS", ""); hosts=[h.strip() for h in str(raw).split(",") if h.strip()]; print(",".join(dict.fromkeys([*hosts,"qa-postgres"])))')" || fail "could not resolve the testing target allowlist"
  export SCHEMII_QA_EFFECTIVE_ALLOWED_TARGET_HOSTS
  compose_args+=(--file "$ROOT_DIR/testing/egress.yaml")
fi

if [[ "$SCHEMII_LAUNCH_ACTION" == *-testing || "$SCHEMII_LAUNCH_ACTION" == *-testing-writable || "$SCHEMII_LAUNCH_ACTION" == "check-testing-reset" ]]; then
  source "$ROOT_DIR/testing/launcher.sh"
  # A crashed coordinator can leave account reservations even after its OS lock
  # closes. Do not reset data until its recorded browsers have been cleaned up.
  if [[ "$SCHEMII_LAUNCH_ACTION" == "reset-testing" || "$SCHEMII_LAUNCH_ACTION" == "reset-testing-writable" || "$SCHEMII_LAUNCH_ACTION" == "check-testing-reset" ]]; then
    shopt -s nullglob
    qa_reservations=("${SCHEMII_QA_LOCK_DIRECTORY}/qa-account-leases/"*.json)
    shopt -u nullglob
    (( ${#qa_reservations[@]} == 0 )) || fail "testing accounts remain reserved; clean up their owning runs before resetting data"
    if [[ "$SCHEMII_LAUNCH_ACTION" == "check-testing-reset" ]]; then
      [[ "$SCHEMII_TESTING_SPACE" != all ]] || fail "reset check needs a single testing space"
      testing_database_manage check-reset "$SCHEMII_TESTING_SPACE"
    elif [[ "$SCHEMII_LAUNCH_ACTION" == "reset-testing-writable" ]]; then
      testing_database_manage writer-reset "$SCHEMII_TESTING_SPACE"
    else
      testing_database_manage reset "$SCHEMII_TESTING_SPACE"
    fi
  elif [[ "$SCHEMII_LAUNCH_ACTION" == "verify-testing" ]]; then
    testing_database_manage verify "$SCHEMII_TESTING_SPACE"
  elif [[ "$SCHEMII_LAUNCH_ACTION" == "verify-testing-writable" ]]; then
    testing_database_manage writer-verify "$SCHEMII_TESTING_SPACE"
  elif [[ "$SCHEMII_LAUNCH_ACTION" == "prepare-testing-writable" ]]; then
    testing_database_prepare_writable_credential "$SCHEMII_TESTING_SPACE"
    testing_database_start
    testing_database_manage writer-prepare "$SCHEMII_TESTING_SPACE"
  else
    testing_database_start
    testing_database_manage prepare all
  fi
  if [[ "$SCHEMII_LAUNCH_ACTION" != "prepare-testing" ]]; then exit 0; fi
fi

if [[ "$SCHEMII_LAUNCH_ACTION" == "logs" ]]; then
  exec docker "${compose_args[@]}" logs --no-color --tail 200 "$SCHEMII_LOG_SERVICE"
fi

if [[ "$SCHEMII_LAUNCH_ACTION" == "test-ai-metadata" ]]; then
  printf 'Verifying AI authority records against local PostgreSQL with an isolated test owner...\n'
  exec docker "${compose_args[@]}" exec -T schemii python - < "$ROOT_DIR/dev/ai_operation_contract.py"
fi

# Bind each newly built image to its source; content hashes also cover dirty builds.
SCHEMII_SOURCE_COMMIT=unknown
if command -v git >/dev/null 2>&1 \
    && runtime_source_commit="$(git -C "$ROOT_DIR" rev-parse HEAD 2>/dev/null)" \
    && [[ "$runtime_source_commit" =~ ^[0-9a-f]{40}$ ]]; then
  SCHEMII_SOURCE_COMMIT="$runtime_source_commit"
  if runtime_source_status="$(git -C "$ROOT_DIR" status --porcelain --untracked-files=normal 2>/dev/null)"; then
    if [[ -n "$runtime_source_status" ]]; then SCHEMII_SOURCE_COMMIT+="+dirty"; fi
  else
    SCHEMII_SOURCE_COMMIT=unknown
  fi
fi
export SCHEMII_SOURCE_COMMIT
printf 'Building the current Schemii application image...\n'
startup_timing_next build passed
docker "${compose_args[@]}" build schemii ai-prototype-runtime ||
  fail "the application or AI prototype runtime image could not be built; the running deployment was left unchanged"

if (( sqlite_snapshots )); then snapshot_probe_image; fi
if [[ -n "$duckdb_directory" ]]; then instance_duckdb_probe; fi
startup_timing_next replacement passed
# The launcher is also the restart boundary. Build first so a compilation
# failure does not interrupt the last known-good HTTP processes.
docker "${compose_args[@]}" rm --stop --force \
  ingress schemii metadata-bootstrap demo-bootstrap
# Remove a previous optional runtime even when this launch disables it.
docker "${compose_args[@]}" --profile ai-prototype-runtime rm --stop --force ai-prototype-runtime

# The former single PostgreSQL service used the control-plane volume now owned
# by metadata-postgres. Remove only that exact legacy container before mounting
# its retained volume under the split topology.
if ! legacy_postgres_container="$(docker ps --all --quiet \
    --filter "label=com.docker.compose.project=${SCHEMII_STACK_PROJECT}" \
    --filter label=com.docker.compose.service=postgres)"; then
  fail "the legacy PostgreSQL container check failed"
fi
if [[ "$legacy_postgres_container" == *$'\n'* ]]; then
  fail "multiple legacy PostgreSQL containers matched the exact deployment labels"
fi
if [[ -n "$legacy_postgres_container" ]]; then
  [[ "$legacy_postgres_container" =~ ^[0-9a-f]+$ ]] || fail "the legacy PostgreSQL container ID was malformed"
  printf 'Stopping the legacy combined PostgreSQL container; its volume is retained...\n'
  docker rm --force "$legacy_postgres_container"
fi
if [[ "$SCHEMII_RESET_MIGRATION_DEMO" == "1" ]]; then
  docker "${compose_args[@]}" --profile demo-fixture rm --stop --force \
    postgres-seed demo-bootstrap demo-fixture
fi

printf 'Building and starting the Schemii HTTPS deployment on 127.0.0.1:%s...\n' "$SCHEMII_TEST_APP_PORT"
startup_timing_next readiness passed
if (( sqlite_writable )); then writable_check_identity; fi
if [[ -n "$duckdb_directory" ]]; then instance_duckdb_check; fi
if ! docker "${compose_args[@]}" up --detach --remove-orphans --wait --wait-timeout "$SCHEMII_STARTUP_TIMEOUT"; then
  startup_timing_next post-start failed
  printf 'Schemii did not become healthy. Current service state:\n' >&2
  docker "${compose_args[@]}" --profile demo-fixture ps --all >&2 || true
  printf 'Schemii service logs:\n' >&2
  docker "${compose_args[@]}" logs --no-color --tail 200 schemii >&2 || true
  if [[ -n "$SCHEMII_PI_PROTOTYPE_URL" ]]; then
    printf 'Pi prototype service logs:\n' >&2
    docker "${compose_args[@]}" logs --no-color --tail 200 ai-prototype-runtime >&2 || true
  fi
  printf 'Metadata bootstrap logs:\n' >&2
  docker "${compose_args[@]}" logs --no-color --tail 200 metadata-bootstrap >&2 || true
  printf 'Demo seed logs:\n' >&2
  docker "${compose_args[@]}" logs --no-color --tail 200 postgres-seed >&2 || true
  printf 'Demo role bootstrap logs:\n' >&2
  docker "${compose_args[@]}" logs --no-color --tail 200 demo-bootstrap >&2 || true
  if [[ "$SCHEMII_RESET_MIGRATION_DEMO" == "1" ]]; then
    printf 'Demo fixture logs:\n' >&2
    docker "${compose_args[@]}" --profile demo-fixture logs --no-color --tail 200 demo-fixture >&2 || true
  fi
  fail "the application service did not become healthy"
fi
if [[ "$SCHEMII_STACK_PROJECT" != schemii-test ]]; then instance_record_port; fi
startup_timing_next post-start passed
docker "${compose_args[@]}" ps
if [[ "$SCHEMII_RESET_MIGRATION_DEMO" == "1" ]]; then
  if ! fixture_output="$(docker "${compose_args[@]}" --profile demo-fixture run --rm --no-deps demo-fixture 2>&1)"; then
    printf '%s\n' "$fixture_output" >&2
    fail "demo metadata fixture failed"
  fi
  printf '%s\n' "$fixture_output"
  demo_workspace_id="$(printf '%s\n' "$fixture_output" | sed -n 's/^SCHEMII_DEMO_WORKSPACE_ID=//p' | tail -n 1)"
  [[ "$demo_workspace_id" =~ ^ws_[0-9a-f]{32}$ ]] || fail "demo metadata fixture did not report a workspace ID"
  printf 'Demo workspace: %s/?workspace=%s\n' "$SCHEMII_STACK_ORIGIN" "$demo_workspace_id"
  printf 'Remote demo workspace: %s/?workspace=%s\n' "$CANONICAL_PREVIEW_ORIGIN" "$demo_workspace_id"
fi
# This operator-only command prepares one account's demo resources after every
# service is healthy. Secret input travels over stdin, never command arguments.
if [[ "$SCHEMII_LAUNCH_ACTION" == demo ]]; then
  printf 'Preparing the demo administrator and connected bookstore workspace...\n'
  if ! demo_result="$(python3 "$ROOT_DIR/dev/demo/prepare.py" request \
      --state-directory "$SCHEMII_DEMO_STATE_DIRECTORY" \
      --target-database "$SCHEMII_TEST_POSTGRES_DB" \
      --target-username "$SCHEMII_TEST_POSTGRES_USER" \
      --target-password-file "$SCHEMII_DEMO_TARGET_PASSWORD_SECRET_FILE" \
    | docker "${compose_args[@]}" exec -T schemii python \
      -c "$(cat "$ROOT_DIR/dev/demo/prepare.py")" provision)"; then
    fail "demo account and database preparation failed"
  fi
  if ! printf '%s\n' "$demo_result" | python3 "$ROOT_DIR/dev/demo/prepare.py" verify \
      --state-directory "$SCHEMII_DEMO_STATE_DIRECTORY" \
      --origin "$SCHEMII_STACK_ORIGIN" \
      --preview-origin "$CANONICAL_PREVIEW_ORIGIN"; then
    fail "demo readiness verification failed"
  fi
fi
# Export only selected nonsecret ownership fields after successful health checks.
# This optional action stays inside the launcher's existing deployment lease.
if [[ -n "$SCHEMII_RUNTIME_RECEIPT" ]] &&
   [[ "$SCHEMII_LAUNCH_ACTION" == start || "$SCHEMII_LAUNCH_ACTION" == prepare-testing || "$SCHEMII_LAUNCH_ACTION" == demo ]]; then
  runtime_revision="$(git -C "$ROOT_DIR" rev-parse HEAD)" || fail "could not identify the observed source revision"
  if [[ -n "$(git -C "$ROOT_DIR" status --porcelain --untracked-files=normal)" ]]; then runtime_revision+="+dirty"; fi
  runtime_container_ids="$(docker ps --quiet --filter "label=com.docker.compose.project=${SCHEMII_STACK_PROJECT}" --filter status=running)" || fail "could not identify runtime containers"
  [[ -n "$runtime_container_ids" ]] || fail "runtime containers were not found"
  if ! {
    while IFS= read -r runtime_container_id; do
      [[ "$runtime_container_id" =~ ^[0-9a-f]+$ ]] || exit 1
      docker inspect --format '{"id":{{json .Id}},"image":{{json .Image}},"pid":{{.State.Pid}},"running":{{.State.Running}},"project":{{json (index .Config.Labels "com.docker.compose.project")}},"service":{{json (index .Config.Labels "com.docker.compose.service")}},"memoryBytes":{{.HostConfig.Memory}},"nanoCpus":{{.HostConfig.NanoCpus}}}' "$runtime_container_id" || exit 1
    done <<< "$runtime_container_ids"
  } | node "$ROOT_DIR/testing/load/runtime.mjs" export "$SCHEMII_RUNTIME_RECEIPT" "$runtime_revision"; then
    fail "the healthy deployment's runtime ownership receipt could not be exported"
  fi
fi
printf 'Schemii is ready at %s/\n' "$SCHEMII_STACK_ORIGIN"
printf 'API map: %s/api-map\n' "$SCHEMII_STACK_ORIGIN"
printf 'DB call map: %s/db-map\n' "$SCHEMII_STACK_ORIGIN"

printf 'Accounts: %s/login (first setup token is stored in %s)\n' "$SCHEMII_STACK_ORIGIN" "$SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE"
if [[ "$SCHEMII_TEST_APP_PORT" != "$CANONICAL_PORT" ]]; then
  if [[ -n "$duckdb_directory" ]]; then instance_duckdb_reference; fi
  if (( no_auto_admin )) || [[ "${SCHEMII_AUTO_ADMIN-}" == 0 ]]; then
    printf 'Automatic administrator setup is off for this start. Use the setup token for manual setup.\n'
  else
    instance_auto_admin
    instance_print_admin_credentials_hint
  fi
  printf 'Show the saved setup token with ./start.sh --name %s --show-setup-token\n' "$instance_name"
fi
