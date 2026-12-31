# Sourced only by start.sh. No application stack, inherited DSN or published port.
[[ ${BASH_SOURCE[1]-} -ef "$ROOT_DIR/start.sh" ]] || exit 2
adapter_seconds=27
extra_setup=
target_setup=
ddl_mount=()
metric_options=()
handoff_mount=()
seed_options=()
reader_tables='notes, pages, links'
if [[ $# != 1 ]]; then
  [[ $1 == --test-adapters ]] || fail "$1 takes no options"
  case "${2-}:$#" in
    --managed:2|--assistant:2) ;;
    --ddl:2)
      for module in ddl_roundtrip ddl_transfer; do
        ddl_mount+=(--mount "type=bind,src=$ROOT_DIR/testing/$module.py,dst=/testing/$module.py,readonly")
      done
      target_setup='CREATE SCHEMA ddl_source AUTHORIZATION writer;
CREATE SCHEMA "A1.New" AUTHORIZATION writer;
CREATE SCHEMA "A1.Live" AUTHORIZATION writer;
CREATE SCHEMA "Transfer.New" AUTHORIZATION writer;
CREATE SCHEMA ddl_refusal AUTHORIZATION writer;'
      ;;
    --recovery:2) ;;
    --recovery:3) [[ $3 == --claims || $3 == --upgrade ]] || fail "use --recovery [--claims | --upgrade]" ;;
    --metrics:2)
      metric_options=(--env SCHEMER_PREVIEW_ROWS=1
        --mount "type=bind,src=$ROOT_DIR/testing/metric_pivots.py,dst=/testing/metric_pivots.py,readonly"
        --mount "type=bind,src=$ROOT_DIR/testing/metric_roundtrip.py,dst=/testing/metric_roundtrip.py,readonly")
      seed_options=(--metrics)
      reader_tables+=', conversions'
      ;;
    --owners:3|--owners:4)
      [[ $3 =~ ^[1-9][0-9]*$ ]] || fail "--owners needs a positive process count"
      [[ $# == 3 || ${4-} =~ ^--(files|bulk|bulk-recovery|controls|turns|credentials|pi|upgrades)$ ]] || fail "unknown owner verification mode"
      ;;
    *) fail "use --test-adapters with --ddl, --metrics, --managed, --recovery, --assistant or --owners N [--files | --bulk | --bulk-recovery | --controls | --turns | --credentials | --pi | --upgrades]" ;;
  esac
fi
set +x
umask 077
cd "$ROOT_DIR"
ensure_docker_access
source dev/sqlite-snapshots.sh
source dev/sqlite-writable.sh
source testing/supervise.sh
pg_image=postgres:17-alpine@sha256:18cfe3ef5e6815560c98237d6216d1e5119702fb0f3894c8785dd58b8bbe5d73
tag=schemii-adapters:$(sha256sum Dockerfile pyproject.toml constraints.docker.txt testing/adapters.sh | sha256sum | cut -c1-64)
if [[ $1 == --prepare-adapters ]]; then
  docker pull "$pg_image"
  cat Dockerfile - <<'BUILD' | docker build --label "org.schemii.inputs=$tag" -t "$tag" -f - .
USER root
RUN --mount=type=bind,source=pyproject.toml,target=/pyproject.toml \
    --mount=type=bind,source=constraints.docker.txt,target=/constraints.docker.txt \
    python -c 'import tomllib; print(*tomllib.load(open("/pyproject.toml","rb"))["project"]["optional-dependencies"]["dev"], sep="\n")' > /tmp/dev.txt \
    && pip install --no-cache-dir -c /constraints.docker.txt -r /tmp/dev.txt && pip check
# Reuse compiled dependencies across probes and the suite. Neither /src nor
# /testing exists in the cache, so every mounted source is read from scratch.
RUN PYTHONPYCACHEPREFIX=/opt/fixture-cache python -m compileall -q -j 3 /opt/venv/lib /usr/local/lib/python3.12
USER 10001:10001
BUILD
  exit
fi
image=$(timeout 3 docker image inspect --format '{{index .Config.Labels "org.schemii.inputs"}} {{.Id}}' "$tag") &&
  [[ ${image% *} == "$tag" ]] && timeout 3 docker image inspect "$pg_image" >/dev/null ||
  fail "prepare the pinned fixture images with ./start.sh --prepare-adapters"
runner=${image##* }
if [[ $1 == --check-adapters ]]; then exit 0; fi

state=$ROOT_DIR/.schemii/adapter-fixtures
[[ $(realpath -m "$state") == "$state" ]] || fail "unexpected link in fixture state"
mkdir -pm 700 "$state"
[[ $(stat -c %u:%a "$state") == "$UID:700" ]] || fail "unsafe fixture state"
exec 7<"$state"
flock -n 7 || fail "adapter fixtures already in use"

# A stale receipt survives supervisor or host loss. Never retire by name alone.
retire() {
  local receipt=$1 root=${1%.owner} id role label
  local token=${root##*/}
  [[ $token =~ ^[a-f0-9]{32}$ && -f $receipt && ! -L $receipt && -O $receipt &&
     -d $root && ! -L $root && -O $root && $(stat -c %d:%i:%W "$root") == "$(<"$receipt")" ]] ||
    fail "fixture ownership changed, retained $receipt"
  label=org.schemii.fixture.$token
  for role in runner seed postgres; do
    id=$(timeout -k 1 2 docker ps -aq --no-trunc --filter "label=$label=$role")
    [[ -n $id ]] || continue
    [[ $id =~ ^[a-f0-9]{64}$ ]] || fail "ambiguous fixture ownership"
    if ! timeout -k 1 2 docker rm -fv "$id" >/dev/null; then
      id=$(timeout -k 1 2 docker ps -aq --filter "id=$id")
      [[ -z $id ]] || fail "cannot stop fixture $role, retained $receipt"
    fi
  done
  retire_probes "$root/.schemii/sqlite-writable/canonical/active" "$runner" "$label=runner"
  id=$(timeout -k 1 2 docker ps -aq --filter "label=$label")
  [[ -z $id ]] || fail "fixture still attached, retained $receipt"
  find "$root" -xdev -type d -uid "$UID" -exec chmod u+w '{}' +
  rm -rf --one-file-system -- "$root"
  rm -- "$receipt"
}

exercise() {
  local old token root db writer reader metadata seed suite identity
  for old in "$state"/*.owner; do [[ ! -e $old ]] || retire "$old"; done
  token=$(openssl rand -hex 16)
  root=$state/$token
  mkdir "$root"
  stat -c %d:%i:%W "$root" > "$root.owner"
  receipt=$root.owner
  local label=org.schemii.fixture.$token
  db=$(timeout -k 1 4 docker run -d "${fixture[@]}" --label "$label=postgres" --network none --user postgres \
    --tmpfs /var/lib/postgresql/data:size=256m,mode=1777 "$pg_image" timeout -s KILL "$((adapter_seconds + 8))" sh -ec '
      init_cluster() {
        initdb -D "$PGDATA/$1" --no-sync --auth-local=peer --auth-host=scram-sha-256 --encoding=UTF8
      }
      # Keep control-plane data off the target server, under the same teardown.
      init_cluster metadata &
      setup=$!
      init_cluster target
      wait "$setup"
      postgres -D "$PGDATA/metadata" -h 127.0.0.1 -p 55432 -k /tmp -c shared_buffers=16MB &
      exec postgres -D "$PGDATA/target" -h 127.0.0.1 -k /tmp')
  mkdir "$root/managed"
  seed=$(timeout -k 1 4 docker run "${fixture[@]}" --label "$label=seed" --network none \
    --user "$UID:$(id -g)" --env PYTHONPATH=/src \
    --mount "type=bind,src=$root/managed,dst=/run/schemii/managed" \
    --mount "type=bind,src=$ROOT_DIR/src,dst=/src,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/adapter_fixtures.py,dst=/testing/adapter_fixtures.py,readonly" \
    "$runner" python /testing/adapter_fixtures.py "${seed_options[@]}")
  SCHEMII_PRIMARY_WORKTREE_ROOT=$root
  snapshot_operator --snapshot-add "$root/managed/sqlite" Notes >&2
  writable_operator --writable-add "$root/managed/sqlite" Notes >&2
  # The reviewed rebuild needs an exact backup, independent of the paired Notes catalog.
  sqlite3 -batch -init /dev/null "$root/actions.sqlite" "
    CREATE TABLE parts(id INTEGER PRIMARY KEY, title TEXT);
    INSERT INTO parts VALUES (3,'élan'),(9,'old');
    CREATE TABLE parents(id INTEGER PRIMARY KEY, label TEXT);
    CREATE TABLE orders(id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE ON CONFLICT REPLACE);
    CREATE TABLE children(id INTEGER PRIMARY KEY,
      parent_id INTEGER REFERENCES parents(id) ON DELETE CASCADE,
      order_id INTEGER REFERENCES orders(id) ON DELETE CASCADE);
    INSERT INTO parents VALUES (1,'parent');
    INSERT INTO orders VALUES (1,'original');
    INSERT INTO children VALUES (7,1,1);"
  snapshot_operator --snapshot-add "$root/actions.sqlite" Actions >&2
  writable_operator --writable-add "$root/actions.sqlite" Actions >&2
  if [[ ${1-} == --claims ]]; then
    writable_operator --writable-add "$root/actions.sqlite" Interrupted >&2
    writable_operator --writable-add "$root/actions.sqlite" Recovery >&2
  fi
  snapshot_prepare
  writable_prepare
  writer=$(openssl rand -hex 24)
  reader=$(openssl rand -hex 24)
  metadata=$(openssl rand -hex 24)
  if [[ ${1-} == --upgrade ]]; then
    extra_setup='CREATE DATABASE legacy OWNER metadata_login;'
    local login secret
    handoff_mount+=(--mount "type=bind,src=$ROOT_DIR/testing/owner_handoff.py,dst=/testing/owner_handoff.py,readonly")
    for login in handoff_issuer handoff_executor handoff_other; do
      secret=$(openssl rand -hex 24)
      extra_setup+="
CREATE ROLE $login LOGIN NOINHERIT PASSWORD '$secret';"
      printf '%s\n' "$secret" > "$root/$login"
      chgrp "$SCHEMII_WRITABLE_GID" "$root/$login"
      chmod 440 "$root/$login"
      handoff_mount+=(--mount "type=bind,src=$root/$login,dst=/run/$login,readonly")
    done
  fi
  if [[ ${1-} == --owners ]]; then
    # Shared, unprivileged LOGIN roles. The credentials and server exist only in this fixture.
    extra_setup="CREATE ROLE schemii_metadata_ordinary LOGIN NOINHERIT CONNECTION LIMIT 3 PASSWORD '$metadata';
CREATE ROLE schemii_metadata_control LOGIN NOINHERIT CONNECTION LIMIT 2 PASSWORD '$metadata';
CREATE ROLE schemii_metadata_readiness LOGIN NOINHERIT CONNECTION LIMIT 1 PASSWORD '$metadata';
CREATE ROLE schemii_metadata_migration LOGIN NOINHERIT CONNECTION LIMIT 1 PASSWORD '$metadata';
CREATE ROLE schemii_metadata_recovery LOGIN NOINHERIT CONNECTION LIMIT 8 PASSWORD '$metadata';
GRANT metadata_login TO schemii_metadata_ordinary, schemii_metadata_control,
  schemii_metadata_migration, schemii_metadata_recovery WITH INHERIT TRUE, SET FALSE;"
    if [[ ${3-} == --upgrades ]]; then
      extra_setup+="
CREATE ROLE schemii_metadata_single LOGIN NOINHERIT CONNECTION LIMIT 1 PASSWORD '$metadata';"
    fi
  fi
  printf '%s\n' "$writer" "$reader" > "$root/logins"
  printf '%s\n' "$metadata" > "$root/metadata"
  chgrp "$SCHEMII_WRITABLE_GID" "$root/logins" "$root/metadata" "$root/managed" "$root/managed/"*
  chmod 440 "$root/logins" "$root/metadata" "$root/managed/"*
  chmod 550 "$root/managed"
  (cd "$root/managed" && sha256sum -- *) > "$root/inputs"
  chgrp "$SCHEMII_WRITABLE_GID" "$root/inputs"
  chmod 440 "$root/inputs"
  identity=$(stat -c '%d:%i:%z' "$root/managed" "$root/managed/"*)
  if ! timeout -k 1 4 docker exec -i "$db" sh -ec '
    read -r password
    until pg_isready -q -h /tmp && pg_isready -q -h /tmp -p 55432; do sleep .1; done
    psql -Xq -h /tmp -v ON_ERROR_STOP=1 >/dev/null 2>&1
    export PGHOST=127.0.0.1 PGDATABASE=conformance PGUSER=writer
    test "$(PGPASSWORD=$password psql -XAtc "SELECT count(*) FROM notes")" = 3
    PGPASSWORD=wrong psql -Xwc "SELECT 1" 2>&1 | grep -q "password authentication failed"
    export PGPORT=55432 PGDATABASE=claims PGUSER=metadata_login
    PGPASSWORD=wrong psql -Xwc "SELECT 1" 2>&1 | grep -q "password authentication failed"' <<SQL
$writer
CREATE DATABASE conformance;
\connect conformance
CREATE ROLE writer LOGIN PASSWORD '$writer';
CREATE ROLE reader LOGIN PASSWORD '$reader';
ALTER SCHEMA public OWNER TO writer;
CREATE TABLE secrets(id INTEGER);
CREATE SCHEMA bookstore AUTHORIZATION writer;
$target_setup
SET ROLE writer;
$seed
CREATE TABLE bookstore.orders(id INTEGER PRIMARY KEY);
CREATE TABLE bookstore.books(id INTEGER PRIMARY KEY);
CREATE TABLE bookstore.customers(id INTEGER PRIMARY KEY);
GRANT SELECT ON $reader_tables TO reader;
\connect postgres postgres /tmp 55432
CREATE ROLE metadata_login LOGIN PASSWORD '$metadata';
CREATE DATABASE claims OWNER metadata_login;
$extra_setup
SQL
  then fail "PostgreSQL fixture failed to initialize or authenticate"; fi
  snapshot_check_identity
  writable_check_identity
  suite=$(timeout -k 1 4 docker create "${fixture[@]}" --label "$label=runner" --network "container:$db" \
    --user 10001:10001 --group-add "$SCHEMII_WRITABLE_GID" \
    --env PYTHONPATH=/src --env PYTHONPYCACHEPREFIX=/opt/fixture-cache --env SQLITE_TMPDIR=/tmp \
    --env SCHEMII_SQLITE_SNAPSHOT_ROOT=/run/schemii/snapshots --env SCHEMII_SQLITE_WRITABLE_PIN \
    --env SCHEMII_SQLITE_WRITABLE_ROOT=/run/schemii/writable \
    --mount "type=bind,src=$root/managed,dst=/run/schemii/managed,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/adapter_fixtures.py,dst=/testing/adapter_fixtures.py,readonly" \
    --mount "type=bind,src=$SCHEMII_SNAPSHOT_DIRECTORY,dst=/run/schemii/snapshots,readonly" \
    --mount "type=bind,src=$SCHEMII_WRITABLE_DIRECTORY,dst=/run/schemii/writable" \
    --mount "type=bind,src=$root/inputs,dst=/run/inputs,readonly" \
    --mount "type=bind,src=$root/logins,dst=/run/logins,readonly" \
    --mount "type=bind,src=$root/metadata,dst=/run/metadata,readonly" \
    --mount "type=bind,src=$ROOT_DIR/src,dst=/src,readonly" \
    --mount "type=bind,src=$ROOT_DIR/dev/demo/prepare.py,dst=/prepare.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/dev/postgres/demo-fixture.py,dst=/demo-fixture.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/bulk_cancellation.py,dst=/testing/bulk_cancellation.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/test_bulk_admission.py,dst=/testing/test_bulk_admission.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/model_relationships.py,dst=/testing/model_relationships.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/working_claims.py,dst=/testing/working_claims.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/working_reviews.py,dst=/testing/working_reviews.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_grants.py,dst=/testing/owner_grants.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_capacity.py,dst=/testing/owner_capacity.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_permits.py,dst=/testing/owner_permits.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_routes.py,dst=/testing/owner_routes.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_ingress.py,dst=/testing/owner_ingress.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_files.py,dst=/testing/owner_files.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_custody.py,dst=/testing/owner_custody.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_bulk.py,dst=/testing/owner_bulk.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_bulk_recovery.py,dst=/testing/owner_bulk_recovery.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_controls.py,dst=/testing/owner_controls.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_profiles.py,dst=/testing/owner_profiles.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_turns.py,dst=/testing/owner_turns.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_credentials.py,dst=/testing/owner_credentials.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_pi.py,dst=/testing/owner_pi.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_maintenance.py,dst=/testing/owner_maintenance.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_upgrades.py,dst=/testing/owner_upgrades.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/owner_processes.py,dst=/testing/owner_processes.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/test_owners.py,dst=/testing/test_owners.py,readonly" \
    --mount "type=bind,src=$ROOT_DIR/testing/test_adapters.py,dst=/testing/test_adapters.py,readonly" \
    "${ddl_mount[@]}" "${metric_options[@]}" "${handoff_mount[@]}" \
    "$runner" timeout -k 1 "$adapter_seconds" sh -ec '
      python -c "import schemii,sys; sys.exit(not __debug__ or schemii.__file__ != \"/src/schemii/__init__.py\")"
      (cd /run/schemii/managed && sha256sum --strict --quiet -c /run/inputs)
      python -m schemii.common.sqlite.preflight snapshots >&2
      python -m schemii.common.sqlite.preflight writable >&2
      if [ "${1-}" = --owners ]; then shift; exec python /testing/test_owners.py "$@"; fi
      exec python /testing/test_adapters.py "$@"' adapters "$@")
  timeout --foreground -k 1 "$((adapter_seconds + 3))" docker start -a "$suite" &
  wait "$!"
  [[ $(stat -c '%d:%i:%z' "$root/managed" "$root/managed/"*) == "$identity" ]] ||
    fail "managed test input changed"
  snapshot_check_identity
  writable_check_identity
}

finish() {
  if [[ -n $receipt ]]; then
    retire "$receipt"
    echo '{"cleanup":"passed"}'
  fi
}

receipt=
# Leave the same margins for container startup, supervision and forced teardown.
if [[ ${2-} == --recovery ]]; then
  # Keep both mandatory proofs isolated. A failed part stops the whole run.
  if [[ $# == 2 || ${3-} == --upgrade ]]; then supervise "$((adapter_seconds + 6))" --upgrade; fi
  if [[ $# == 2 || ${3-} == --claims ]]; then supervise "$((adapter_seconds + 6))" --claims; fi
else
  supervise "$((adapter_seconds + 6))" "${@:2}"
fi
