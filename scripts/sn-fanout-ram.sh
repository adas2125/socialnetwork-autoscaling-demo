#!/usr/bin/env bash
set -euo pipefail
source scripts/check-sn-fanout.sh

# action=init creates parent directories
# and writes the default rates and trials-per-rate
action=$1
if [[ $action == init ]]; then
  mkdir -p "$(dirname "$SN_RESULTS")"
  mkdir -m 700 "$SN_RESULTS"
  echo '250 300 350 400' > "$SN_RESULTS/rates.txt"
  echo 3 > "$SN_RESULTS/trials-per-rate.txt"
  exit
fi

start_checks
# action=seed initializes the modified social network graph
if [[ $action == seed ]]; then
  check_namespaces sn-knee
  curl -fsSI http://127.0.0.1:18082/ > /dev/null
  /usr/bin/python3 -B scripts/init-sn-fanout-graph.py
  check_graph
  exit
fi

# smoke testing
if [[ $action == smoke && $2 == standalone ]]; then
  select_backend standalone
else
  select_backend "ram-$2"
fi

case "$action" in
  # action=create creates the Redis cluster and waits for initialization
  create)
    check_namespaces sn-knee
    id_file="$SN_RESULTS/$redis_ns.uid"
    [[ ! -e $id_file ]] || stop_fanout "Already created $redis_ns."
    MASTERS="$masters" envsubst '${MASTERS}' < manifests/redis-foxtrot-masters.yaml > "$scratch/cluster.yaml"
    uid=$(sn_k create namespace "$redis_ns" -o jsonpath='{.metadata.uid}')
    [[ -n $uid ]] || stop_fanout "Missing namespace UID for $redis_ns."
    printf '%s\n' "$uid" > "$id_file"
    sn_k -n "$redis_ns" create -f manifests/foxtrot-ram-limits.yaml > /dev/null
    sn_k -n "$redis_ns" create -f "$scratch/cluster.yaml" > /dev/null
    sn_k -n "$redis_ns" wait --for=jsonpath='{.status.initialized}'=true \
      rediscluster/redis-cluster --timeout=15m
    ;;
  configure|inspect)
    check_namespaces "${study_namespaces[@]}"

    # action=configure disables persistence on the Redis pods
    if [[ $action == configure ]]; then
      sn_k -n "$redis_ns" get rediscluster redis-cluster -o json |
        jq -e --argjson n "$masters" '.status.initialized and .spec.masters==$n and
          .spec.autoScaleEnabled==false and .spec.replicasPerMaster==1' >/dev/null
      # Each active master and the standby have one replica.
      for ((i=0; i<2*(masters+1); i++)); do
        [[ $(home_cli "redis-cluster-$i" CONFIG SET appendonly no save "") == OK ]] ||
          stop_fanout "Could not disable persistence on redis-cluster-$i"
      done
    fi
    check_redis
    show_placement
    ;;
  # action=switch routes home timeline traffic to the Redis cluster
  switch)
    check_namespaces "${study_namespaces[@]}"
    check_redis
    check_graph
    helm --kubeconfig "$KUBECONFIG" --kube-context "$KUBE_CONTEXT" upgrade sn-knee \
      "$SN_RESULTS/chart" -n sn-knee -f "$SN_RESULTS/values.yaml" \
      -f manifests/socialnetwork-jaeger-foxtrot-values.yaml \
      --set-string "global.redis.homeTimelineAddress=$address" --wait --timeout 15m > /dev/null
    # The old pods can still be terminating after the rollout completes.
    sn_k -n sn-knee rollout status deployment/home-timeline-service --timeout=5m > /dev/null
    for attempt in {1..60}; do
      if sn_k -n sn-knee get pods -l app=home-timeline-service -o json |
          jq -e '(.items|length)==2 and all(.items[]; .metadata.deletionTimestamp==null)' >/dev/null; then
        break
      fi
      sleep 2
    done
    check_app
    ;;
  # action=smoke runs a short load test and verifies that Redis writes occurred
  smoke)
    check_setup
    run_load 30s 25 "$scratch"
    check_writes smoke
    /usr/bin/python3 -B scripts/fanout_data.py smoke "$scratch"
    echo "Smoke test passed on $backend."
    ;;
  *) stop_fanout "Unknown action $action" ;;
esac
