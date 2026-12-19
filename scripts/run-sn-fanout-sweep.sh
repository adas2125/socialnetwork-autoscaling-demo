#!/usr/bin/env bash
set -euo pipefail
source scripts/check-sn-fanout.sh

# resets generated posts and timelines before each trial
reset_generated() {
  local database deployment pod
  check_namespaces "${study_namespaces[@]}"
  for database in post user-timeline url-shorten; do
    deployment=$database-mongodb
    if [[ $database == post ]]; then deployment=post-storage-mongodb; fi
    sn_k -n sn-knee exec "deployment/$deployment" -- mongo --quiet "$database" --eval \
      "var c = db.getCollection('$database'); c.deleteMany({}); if (c.countDocuments({}) !== 0) quit(1);"
  done
  [[ $(sn_k -n sn-knee exec deployment/user-timeline-redis -- redis-cli --raw FLUSHDB SYNC) == OK ]]
  [[ $(sn_k -n sn-knee exec deployment/user-timeline-redis -- redis-cli --raw DBSIZE) == 0 ]]
  while read -r pod _; do
    # Recheck locally before flushing. Never flush a replica or follow redirects.
    [[ $(home_cli "$pod" ROLE | sed -n '1p') == master ]]
    [[ $(home_cli "$pod" FLUSHDB SYNC) == OK ]]
    [[ $(home_cli "$pod" DBSIZE) == 0 ]]
  done < "$scratch/masters.tsv"
}

# Sample every five seconds, allowing for time spent reading the metrics API.
sample_cpu() {
  local start=$1 i delay now
  for ((i=0; i<12; i++)); do
    delay=$((start + i*5000000 - $(date +%s%6N)))
    if (( delay > 0 )); then
      sleep "$(printf '%d.%06d' $((delay/1000000)) $((delay%1000000)))"
    fi
    now=$(date +%s%6N)
    # logs redis container CPU and node CPU every five seconds
    sn_k -n "$redis_ns" top pods --containers --no-headers |
      awk -v t="$now" -v c="$redis_container" '$2==c {print t,"pod",$1,$2,$3}'
    sn_k top nodes --no-headers | awk -v t="$now" '{print t,"node",$1,"-",$3}'
  done
}

run_trial() {
  # creates temporary directory
  local name=$1 rate=$2 start end proxy query
  local trial="$scratch/$name"
  mkdir "$trial"

  # sleeps 15 seconds, checks writes, then resets generated data
  sleep 15
  check_writes start
  reset_generated

  # Warm up, drain outstanding writes, then count posts for each author.
  run_load 30s 125 "$trial"
  sleep 15
  check_writes warmup > "$trial/warmup-writes.tsv"
  awk '{print "ZCARD " $1}' "$SN_RESULTS/authors.tsv" |
    sn_k -n sn-knee exec -i deployment/user-timeline-redis -- redis-cli --raw |
    paste "$SN_RESULTS/authors.tsv" - > "$trial/warmup-authors.tsv"
  
  # validates warmup fanout data
  /usr/bin/python3 -B scripts/fanout_data.py warmup "$trial"

  # starts CPU sampling and measured load run
  start=$(date +%s%6N)
  sample_cpu "$start" > "$trial/cpu.tsv" &
  sampler=$!
  run_load 60s "$rate" "$trial"
  end=$(date +%s%6N)
  cp "$trial/wrk.txt" "$SN_RESULTS/$name.wrk.txt"
  wait "$sampler"
  sampler=
  check_writes measured

  # allows spans to reach Jaeger, then queries only the measured interval
  sleep 15
  printf '%s %s\n' "$start" "$end" > "$trial/window-us.txt"
  proxy=/api/v1/namespaces/sn-knee/services/http:jaeger:16686/proxy/api
  query="service=nginx-web-server&operation=compose_post_client&start=$start&end=$end"
  # queries for up to 10000 traces
  sn_k get --raw "$proxy/traces?$query&limit=10000" > "$trial/traces.json"

  # to process measured fanout data and save the plot JSON
  /usr/bin/python3 -B scripts/fanout_data.py measure "$trial"
  mv "$trial/plot.json" "$SN_RESULTS/$name.json"
  rm -rf -- "$trial"
}

# main execution loop: selects backend, runs checks, then sweeps rates and trials
select_backend "$1"
start_checks
read -r -a rates < "$SN_RESULTS/rates.txt"
runs=$(<"$SN_RESULTS/trials-per-rate.txt")
check_setup
for ((run=1; run<=runs; run++)); do
  for rate in "${rates[@]}"; do
    [[ $backend == standalone && $rate != 250 ]] && continue
    name="$backend-run-$run-rate-$rate"
    [[ -f $SN_RESULTS/$name.json ]] && continue
    run_trial "$name" "$rate"
  done
done
