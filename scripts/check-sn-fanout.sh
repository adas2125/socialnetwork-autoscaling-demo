#!/usr/bin/env bash
set -euo pipefail
source scripts/sn-fanout-load.sh

# kubectl wrapper
sn_k() {
  kubectl --kubeconfig "$KUBECONFIG" --context "$KUBE_CONTEXT" "$@"
}

stop_fanout() { echo "$*" >&2; exit 1; }

# creates a scratch directory, initializes sampler PID, and registers cleanup on exit
start_checks() {
  : "${SN_RESULTS:?}" "${KUBECONFIG:?}" "${KUBE_CONTEXT:?}" "${SN_LOAD_WORKER:?}"
  scratch=$(mktemp -d "$SN_RESULTS/.work.XXXXXXXX")
  sampler=
  trap finish_checks EXIT
}

# kills background sampler and removes scratch directory
finish_checks() {
  if [[ -n $sampler ]]; then kill "$sampler" 2>/dev/null || true; fi
  rm -rf -- "${scratch:?}"
}

# standalone or ram-3/ram-4 Redis backend
select_backend() {
  backend=$1
  study_namespaces=(sn-knee)
  case "$backend" in
    standalone)
      masters=1
      redis_ns=sn-knee
      redis_container=home-timeline-redis
      redis_selector=app=home-timeline-redis
      address=home-timeline-redis ;;
    ram-[34])
      masters=${backend##*-}
      redis_ns=sn-redis-$backend
      study_namespaces+=("$redis_ns")
      redis_container=redis
      redis_selector=cluster=redis-cluster
      address=redis-cluster-headless.$redis_ns.svc.cluster.local ;;
    *) stop_fanout "Expected standalone, ram-3 or ram-4" ;;
  esac
}

# runs redis-cli in the selected backend container
home_cli() {
  local pod=$1
  shift
  sn_k -n "$redis_ns" exec "$pod" -c "$redis_container" -- redis-cli --raw "$@"
}

check_namespaces() {
  local ns uid
  for ns in "$@"; do
    uid=$(sn_k get namespace "$ns" -o jsonpath='{.metadata.uid}')
    [[ -n $uid && $uid == "$(<"$SN_RESULTS/$ns.uid")" ]] ||
      stop_fanout "Wrong cluster or namespace for $SN_RESULTS/$ns.uid"
  done
}

# checks follower counts against authors.tsv
check_graph() {
  local authors="$SN_RESULTS/authors.tsv" counts
  awk -F '\t' 'NF != 2 || $1 !~ /^[0-9]+$/ || $2 < 501 || $2 > 1000 || seen[$1]++ {bad=1}
    END {exit (bad || NR != 16)}' "$authors" || stop_fanout "Invalid authors.tsv"
  counts=$(awk '{print "ZCARD " $1 ":followers"}' "$authors" |
    sn_k -n sn-knee exec -i deployment/social-graph-redis -- redis-cli --raw)
  diff -u <(cut -f2 "$authors") <(printf '%s\n' "$counts") ||
    stop_fanout "Follower counts changed. Check graph initialization."
}

check_app() {
  local pod apps
  apps=$(sn_k -n sn-knee get pods -o json | jq -r '
    .items[] | [.metadata.name, .spec.nodeName, .metadata.labels.app] | @tsv')
  awk -F '\t' -v load_node="$SN_LOAD_WORKER" '
    $1=="sn-wrk2" && $2==load_node {load++}
    $3=="home-timeline-service" {home++}
    END {exit (home!=2 || load!=1)}' <<< "$apps" ||
    stop_fanout "Expected two home clients and sn-wrk2 on $SN_LOAD_WORKER"
  while read -r pod; do
    sn_k -n sn-knee exec "$pod" -- cat /social-network-microservices/config/service-config.json |
      jq -e --arg address "$address" --argjson mode "$((masters>1))" '
        ."home-timeline-redis".addr==$address and
        ."home-timeline-redis".use_cluster==$mode and
        ."home-timeline-redis".use_replica==0 and
        ."user-timeline-redis".addr=="user-timeline-redis" and
        ."social-graph-redis".addr=="social-graph-redis" and
        ."user-timeline-redis".use_cluster==0 and ."social-graph-redis".use_cluster==0' \
        > /dev/null || stop_fanout "Unexpected Redis routing in $pod"
  done < <(awk -F '\t' '$3=="home-timeline-service" {print $1}' <<< "$apps")
}

check_redis() {
  local nodes=""
  if (( masters > 1 )); then
    nodes=$(home_cli redis-cluster-0 CLUSTER NODES)
  fi
  sn_k -n "$redis_ns" get pods -l "$redis_selector" -o json |
    /usr/bin/python3 -B scripts/fanout_topology.py "$scratch" "$masters" "$nodes"
  read_counters start
}

show_placement() {
  awk '{print $1, "on", $2}' "$scratch/masters.tsv"
}

# verifies namespaces, graph, redis
check_setup() {
  check_namespaces "${study_namespaces[@]}"
  block_pods=$(pod_ids)
  check_graph
  check_redis
  sn_k -n sn-knee get hpa -o json | jq -e '.items | length==0' >/dev/null
  sn_k -n "$redis_ns" top pods --containers > /dev/null
  sn_k top nodes > /dev/null
  # verifies Jaeger service discovery returns an array
  sn_k get --raw /api/v1/namespaces/sn-knee/services/http:jaeger:16686/proxy/api/services |
    jq -e '.data | type=="array"' >/dev/null
  check_app
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  select_backend "$1"
  start_checks
  check_setup
  show_placement
fi
