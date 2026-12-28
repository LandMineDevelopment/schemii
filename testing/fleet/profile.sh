# Disposable opt-in exercise. The serving apps never receive migration access.
[[ ${BASH_SOURCE[1]-} -ef "$ROOT_DIR/testing/fleet/launcher.sh" && \
   ${BASH_SOURCE[2]-} -ef "$ROOT_DIR/start.sh" ]] || exit 2

operator_plan() { python3 -IB testing/fleet/operator_plan.py "$1" "$state" "${@:2}"; }

transition_gate() {
  record "$1-$2" fleet run --no-deps --rm -T upgrade python -B /fleet/transition.py "$1" "$2"
}

operator_traffic() {
  mark "$1"
  record "$1" python3 -B testing/fleet/profile_proof.py "$1" "$state"
}

stop_profile() {
  local target=$1 ids expr
  local -a before members
  shift
  ids=$(fleet ps --no-trunc -q "$@")
  readarray -t before <<<"$ids"
  [[ ${#before[@]} == $# && -n $ids ]] || fail "missing active departure"
  shutdown_members "$@"
  if [[ $target == single ]]; then member_gate retired "$@"; fi
  # Check every same-launch service independently of the requested stop set.
  # No missing, unexpected, restarted, killed or replaced app can be attested.
  ids=$(docker ps --no-trunc -aq --filter "label=$label")
  [[ -n $ids ]] || fail "missing departure evidence"
  readarray -t members <<<"$ids"
  expr='{{index .Config.Labels "org.schemii.rehearsal"}} {{index .Config.Labels "com.docker.compose.service"}}'
  expr+=' {{.Id}} {{.Image}} {{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}'
  docker inspect --format "$expr" "${members[@]}" | operator_plan stopped "$target" "$baseline" "${before[@]}"
  fleet rm -f "$@" >&2
}

operator_rehearsal() {
  local baseline wave= generation_group=return
  local -a tls=("${runtimes[@]/#/tls-}")
  baseline=$(docker image inspect -f '{{.Id}}' "$project-application")
  fleet up --no-deps --wait --wait-timeout 20 pi-single >&2
  fleet up --no-deps --wait --wait-timeout 20 tls-pi-single "${tls[@]}" >&2
  fleet up --no-deps --wait --wait-timeout 25 app-single >&2
  resize_peers app-single
  select_members app-single
  operator_traffic single-in
  select_members --pause app-single
  stop_profile cluster app-single
  transition_gate begin cluster
  transition_gate apply cluster

  fleet up --no-deps --wait --wait-timeout 25 "${apps[@]:1}" >&2
  resize_peers "${apps[@]:1}"
  select_members "${apps[@]:1}"
  operator_traffic cluster-in
  fleet up --no-deps --wait --wait-timeout 25 app-0 >&2
  resize_peers "${apps[@]}"
  select_members "${apps[@]}"
  operator_traffic joined

  shutdown_members "${tls[@]}"
  operator_traffic degraded
  fleet up --no-deps --wait --wait-timeout 20 "${tls[@]}" >&2
  operator_traffic restored

  select_members --pause "${apps[@]}"
  transition_gate begin single
  member_gate withdraw "${apps[@]}"
  member_gate drained "${apps[@]}"
  stop_profile single "${apps[@]}"
  transition_gate apply single
  operator_plan return
  apps=(app-single)
  runtimes+=(pi-single tls-pi-single "${tls[@]}")
  fleet up --no-deps --wait --wait-timeout 25 app-single >&2
  resize_peers app-single
  select_members app-single
  operator_traffic single-out
}
