# Only the named launcher's private resize mode can enter this scenario.
[[ ${BASH_SOURCE[1]-} -ef "$ROOT_DIR/testing/fleet/launcher.sh" && \
   ${BASH_SOURCE[2]-} -ef "$ROOT_DIR/start.sh" ]] || exit 2

resize_plan() { python3 -IB testing/fleet/resize.py "$1" "$state" "${@:2}"; }

resize_peers() {
  local ids expr
  local -a members
  ids=$(fleet ps --no-trunc -q "$@")
  readarray -t members <<<"$ids"
  [[ ${#members[@]} == $# && -n $ids ]] || fail "missing active process"
  expr='{{index .Config.Labels "org.schemii.rehearsal"}} {{index .Config.Labels "com.docker.compose.service"}}'
  expr+=' {{.Image}} {{(index .NetworkSettings.Networks "'$project'_app-ingress").IPAddress}}'
  docker inspect --format "$expr" "${members[@]}" | resize_plan peers "$baseline" "$wave" "$@"
}

# Precheck every listener before signaling any. No withdraw command may run
# until each listener has actually answered on the revised public roster.
select_members() {
  local generation ingress publish=publish confirm=confirm
  if [[ $1 == --pause ]]; then publish=pause; confirm=closed; shift; fi
  generation=$(openssl rand -hex 16)
  resize_plan "$publish" "$generation" "$@"
  for ingress in "${listeners[@]}"; do
    fleet exec -T "$ingress" nginx -t >&2
  done
  for ingress in "${listeners[@]}"; do
    fleet exec -T "$ingress" nginx -s reload >&2
  done
  resize_plan "$confirm" "$generation" "$@"
}

resize_proof() {
  mark "resize-$1"
  record "resize-$1" python3 -B testing/fleet/resize_proof.py "$1" "$state"
}

member_gate() {
  local phase=$1 service
  shift
  for service in "$@"; do
    record "$phase-$service-$generation_group" fleet run --no-deps --rm -T upgrade \
      python -B /fleet/upgrade.py "$phase" "${service#app-}"
  done
}

retire_members() {
  member_gate drained "$@"
  shutdown_members "$@"
  member_gate retired "$@"
  fleet rm -f "$@" >&2
}

resize_rehearsal() {
  local baseline wave generation_group=replace
  local last=${apps[-1]} join=${apps[-2]}
  local -a first=("${apps[@]:0:${#apps[@]}-2}") removable=("${apps[@]:0:${#apps[@]}-1}")
  # Keep the artifacts compatible. A second isolated build has a distinct
  # release label and image ID, using the same source and schema contract.
  mark build-wave
  docker build -q --label "$label" --label org.schemii.rehearsal.revision=next \
    -t "$project-wave" . >/dev/null
  baseline=$(docker image inspect -f '{{.Id}}' "$project-application")
  wave=$(docker image inspect -f '{{.Id}}' "$project-wave")
  [[ $baseline != "$wave" ]] || fail "expected distinct revisions"

  fleet up --no-deps --wait --wait-timeout 35 "$last" >&2
  resize_peers "$last"
  select_members "$last"
  resize_proof initial
  fleet up --no-deps --wait --wait-timeout 35 "${first[@]}" >&2
  resize_peers "${first[@]}" "$last"
  select_members "${first[@]}" "$last"
  resize_proof grown
  fleet up --no-deps --wait --wait-timeout 35 "$join" >&2
  resize_peers "${apps[@]}"
  select_members "${apps[@]}"
  resize_proof hold

  select_members "${apps[@]:1}"
  member_gate withdraw app-0
  resize_proof draining
  retire_members app-0
  resize_peers "${apps[@]:1}"
  resize_proof removed

  resize_plan swap
  fleet up --no-deps --wait --wait-timeout 35 app-0 >&2
  member_gate replaced app-0
  resize_peers "${apps[@]}"
  select_members "${apps[@]}"
  resize_proof replaced

  generation_group=shrink
  select_members "$last"
  member_gate withdraw "${removable[@]}"
  retire_members "${removable[@]}"
  apps=("$last")
  resize_peers "$last"
  resize_proof final
}
