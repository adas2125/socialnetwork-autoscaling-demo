#!/usr/bin/env bash

# Executes wrk2 inside the wrk2 container of the sn-wrk2
run_load() {
  local duration=$1 rate=$2 folder=$3
  sn_k -n sn-knee exec sn-wrk2 -c wrk2 -- \
    /work/DeathStarBench/wrk2/wrk -D exp -t 4 -c 40 -T 10s -d "$duration" -L \
    -s /work/compose-fanout.lua http://nginx-thrift:8080 -R "$rate" > "$folder/wrk.txt"
}

# Snapshotting Pod Ids
pod_ids() {
  local ns
  for ns in "${study_namespaces[@]}"; do
    sn_k -n "$ns" get pods --field-selector=status.phase=Running --no-headers \
      -o 'custom-columns=NAME:.metadata.name,NODE:.spec.nodeName,UID:.metadata.uid,RESTARTS:.status.containerStatuses[*].restartCount,READY:.status.containerStatuses[*].ready'
  done | sort
}

master_info() {
  local pod=$1 info key
  info=$(home_cli "$pod" INFO all | tr -d '\r')
  grep -qx 'role:master' <<< "$info" || stop_fanout "Role changed on $pod"
  grep -qx "cluster_enabled:$((masters > 1))" <<< "$info" || stop_fanout "Wrong Redis mode on $pod"
  if (( masters > 1 )); then
    grep -qx 'connected_slaves:1' <<< "$info" && grep -q '^slave0:.*state=online,' <<< "$info" ||
      stop_fanout "Expected one online replica for $pod"
  fi
  # verify that persistence is off
  for key in aof_enabled aof_rewrite_in_progress rdb_bgsave_in_progress; do
    grep -qx "$key:0" <<< "$info" || stop_fanout "Check $key on $pod"
  done
  grep -E '^(run_id|aof_rewrites|rdb_saves|cmdstat_zadd):' <<< "$info"
}

declare -A last_calls last_state

read_counters() {
  local phase=$1 pod info calls state
  while read -r pod; do
    sn_k -n "$redis_ns" exec "$pod" -c "$redis_container" -- redis-cli --json CONFIG GET appendonly save |
      jq -e '.appendonly=="no" and .save==""' >/dev/null || stop_fanout "Persistence enabled on $pod"
  done < "$scratch/servers.txt"

  while read -r pod _; do
    info=$(master_info "$pod")
    calls=$(awk -F '[=,]' '/^cmdstat_zadd:/ {n=$2} END {print n+0}' <<< "$info")
    state=$(grep -E '^(run_id|aof_rewrites|rdb_saves):' <<< "$info")
    if [[ -v "last_state[$pod]" && $state != "${last_state[$pod]}" ]]; then
      stop_fanout "$pod restarted or saved data."
    fi
    if [[ $phase != start ]]; then
      (( calls > last_calls[$pod] )) || stop_fanout "No ZADDs on $pod"
      if [[ $phase == warmup ]]; then
        printf '%s\t%d\n' "$pod" "$((calls - last_calls[$pod]))"
      fi
    fi
    last_calls[$pod]=$calls
    last_state[$pod]=$state
  done < "$scratch/masters.tsv"
}

check_writes() {
  local current_pods
  current_pods=$(pod_ids)
  [[ $current_pods == "$block_pods" ]] || stop_fanout "Pods restarted or placement changed."
  read_counters "$1"
}
