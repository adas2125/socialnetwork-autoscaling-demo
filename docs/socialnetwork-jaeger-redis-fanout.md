# Does a fourth Redis master reduce compose-post p99?

We compare **three versus four active Redis masters** at 250, 300, 350 and 400 RPS. Standalone Redis provides a reference at 250 RPS. We report the median HTTP p99 across three trials per configuration and rate (**27 trials total**). We use Jaeger to see how much time each stage takes, especially the home-timeline Redis writes that could benefit from autoscaling.

| Order | Block | Home-timeline namespace | Active masters | Total Redis pods | RPS |
| --- | --- | --- | ---: | ---: | --- |
| 1 | `standalone` | `sn-knee` | 1 | 1 | 250 |
| 2 | `ram-3` | `sn-redis-ram-3` | 3 | 8 | 250, 300, 350, 400 |
| 3 | `ram-4` | `sn-redis-ram-4` | 4 | 10 | 250, 300, 350, 400 |

FoxTrot runs one replica per active master and a standby master with its own replica. The standby owns no slots.

## Overview

We have previously run this demo and have saved its results (12/17/26). These are described after we explain the steps to start a fresh deployment below.

### Start a fresh experiment

Run the following sections from the repo root for a **new** deployment. Use one application, graph, set of 16 authors, load pod and 10% Jaeger sampling. Only home-timeline Redis changes. Keep social-graph and user-timeline Redis standalone.

We use Redis without a server CPU limit. FoxTrot has autoscaling disabled. The [LimitRange](../manifests/foxtrot-ram-limits.yaml) keeps the original requests and memory limit.

We disable Redis persistence (AOF and scheduled RDB snapshots) while retaining replication.

#### More information about our sample graph

The `ego-twitter` dataset contains 81,306 users ([`ego-twitter.nodes`, line 1](../../DeathStar2Bench/socialNetwork/datasets/social-graph/ego-twitter/ego-twitter.nodes#L1)). We count distinct neighbors in either direction and ignore self-links. Using a fixed random seed, we select 16 authors from users with 501–1,000 neighbors. We keep every edge that touches a selected author, including edges to users outside the group. The initializer creates a follow in both directions for each retained pair, so each author's neighbors become their followers.

| Population | Users | Mean neighbors per user |
| --- | ---: | ---: |
| Full graph | 81,306 | 33.02 |
| Sampled graph | 7,631 | 2.63 |
| Authors in the sample | 16 | 627.375 |

The sampling logic is in [`investigate_graphs.py`, lines 10–34](../utils_hotel/investigate_graphs.py#L10-L34). [`init-sn-fanout-graph.py`, lines 14–34](../scripts/init-sn-fanout-graph.py#L14-L34) remaps user IDs and saves the authors and follower counts in `authors.tsv`. [`init_social_graph.py`, lines 91–103](../../DeathStar2Bench/socialNetwork/scripts/init_social_graph.py#L91-L103) creates the reciprocal follows.

To inspect the sample locally, run the following command from the repository root.

```bash
python3 utils_hotel/investigate_graphs.py
```

##### From wrk2 to ComposePost

We adapted [`compose-post.lua`, lines 32–81](../../DeathStar2Bench/socialNetwork/wrk2/scripts/social-network/compose-post.lua#L32-L81) for this experiment. Our `compose-fanout.lua` script in [section 3](#3-initialize-the-workload) (lines 284–297) chooses one of the 16 authors uniformly at random for each request and uses the same text without mentions, URLs or media.

1. wrk2 sends `POST /wrk2-api/post/compose` to NGINX.
2. NGINX loads `wrk2-api/post/compose.lua` as `client` and calls `client.ComposePost()` ([`nginx.tpl`, lines 419–424](../DeathStarBench/socialNetwork/helm-chart/socialnetwork/templates/configs/nginx/nginx.tpl#L419-L424)). The module defines `_M.ComposePost()` ([`compose.lua`, line 11](../../DeathStar2Bench/socialNetwork/nginx-web-server/lua-scripts/wrk2-api/post/compose.lua#L11)) and returns `_M` ([`compose.lua`, line 78](../../DeathStar2Bench/socialNetwork/nginx-web-server/lua-scripts/wrk2-api/post/compose.lua#L78)).
3. For our text-only posts, the handler starts the `compose_post_client` span on line 43 and sends the `ComposePost` Thrift RPC to `compose-post-service:9090` on line 54 ([`compose.lua`, lines 40–57](../../DeathStar2Bench/socialNetwork/nginx-web-server/lua-scripts/wrk2-api/post/compose.lua#L40-L57)).

##### How ComposePost stores a post

`ComposePostHandler::ComposePost` starts four helpers in parallel and uses their results to assemble the `Post`. The helpers are `_ComposeTextHelper`, `_ComposeCreaterHelper`, `_ComposeMediaHelper` and `_ComposeUniqueIdHelper` ([`ComposePostHandler.h`, lines 361–403](../../DeathStar2Bench/socialNetwork/src/ComposePostService/ComposePostHandler.h#L361-L403)).

The handler then runs the three upload helpers in sequence ([`ComposePostHandler.h`, lines 419–434](../../DeathStar2Bench/socialNetwork/src/ComposePostService/ComposePostHandler.h#L419-L434)).

1. `_UploadPostHelper` stores the full post in MongoDB ([`PostStorageHandler.h`, lines 139–144](../../DeathStar2Bench/socialNetwork/src/PostStorageService/PostStorageHandler.h#L139-L144)).
2. `_UploadUserTimelineHelper` adds the post ID and timestamp to the author's own timeline in MongoDB and Redis ([`UserTimelineHandler.h`, lines 119–169](../../DeathStar2Bench/socialNetwork/src/UserTimelineService/UserTimelineHandler.h#L119-L169)).
3. `_UploadHomeTimelineHelper` calls `WriteHomeTimeline` to add the post ID to each follower's home timeline in Redis ([`ComposePostHandler.h`, lines 326–350](../../DeathStar2Bench/socialNetwork/src/ComposePostService/ComposePostHandler.h#L326-L350)).

```cpp
home_timeline_client->WriteHomeTimeline(req_id, post_id, user_id, timestamp,
                                        user_mentions_id, writer_text_map);
```

##### How WriteHomeTimeline fans out a post

`HomeTimelineHandler::WriteHomeTimeline` passes the author's ID (`user_id`) to `GetFollowers`, which fills the `followers_id` vector ([`HomeTimelineHandler.h`, lines 99–134](../../DeathStar2Bench/socialNetwork/src/HomeTimelineService/HomeTimelineHandler.h#L99-L134)).

```cpp
social_graph_client->GetFollowers(followers_id, req_id, user_id, writer_text_map);
```

For example, suppose author `17` publishes post `98765` and has two followers, `42` and `73`. `GetFollowers` runs `ZRANGE 17:followers 0 -1` on social-graph Redis. The range covers the first entry (`0`) through the last (`-1`). If Redis returns an empty list, the service queries MongoDB and repopulates Redis ([`SocialGraphHandler.h`, lines 485–605](../../DeathStar2Bench/socialNetwork/src/SocialGraphService/SocialGraphHandler.h#L485-L605)). In other words, Redis acts as a cache here.

The home-timeline service combines followers and mentioned users, removes duplicates and queues one `ZADD` per recipient. In this example, it adds `98765` to the sorted sets keyed by `42` and `73`, using the post timestamp as the score. Standalone Redis uses one pipeline ([`HomeTimelineHandler.h`, lines 136–154](../../DeathStar2Bench/socialNetwork/src/HomeTimelineService/HomeTimelineHandler.h#L136-L154)). With Redis Cluster, the client builds one pipeline per shard involved and waits for each `exec()` to finish before executing the next ([`HomeTimelineHandler.h`, lines 176–210](../../DeathStar2Bench/socialNetwork/src/HomeTimelineService/HomeTimelineHandler.h#L176-L210)).

At 250 successful posts per second, we expect **about 157,000 home-timeline `ZADD` commands per second** (250 × 627.375). We test whether adding a fourth master reduces the work per master enough to lower fan-out time and HTTP p99 latency. FoxTrot Redis servers have no CPU limit, but available CPU can still constrain performance ([`foxtrot-ram-limits.yaml`, lines 6–12](../manifests/foxtrot-ram-limits.yaml#L6-L12)).

##### What Jaeger measures

The `write_home_timeline_redis_update_client` span covers pipeline construction and execution, including the wait for Redis replies. Follower lookup finishes before this span starts ([`HomeTimelineHandler.h`, lines 134–143](../../DeathStar2Bench/socialNetwork/src/HomeTimelineService/HomeTimelineHandler.h#L134-L143)). The following trace shows the home-timeline branch when the follower list is cached.

```text
write_home_timeline_client
└── write_home_timeline_server
    ├── get_followers_client
    │   └── get_followers_server
    │       └── social_graph_redis_get_client
    └── write_home_timeline_redis_update_client
```

Below we provide instructions for recreating our experiment. Only one terminal is needed.

## 1. Install the tools and set up the terminals
```bash
sudo apt-get update &&
sudo apt-get install -y --no-install-recommends \
  ca-certificates curl gettext-base patch tar openssh-client python3 python3-aiohttp python3-numpy python3-matplotlib jq &&
/usr/bin/python3 -c 'import aiohttp, numpy, matplotlib'
```

```bash
(
  set -e
  tool_dir=$(mktemp -d)
  trap 'rm -rf -- "$tool_dir"' EXIT
  cd "$tool_dir"
  arch=$(dpkg --print-architecture)
  kubectl_version=$(curl -fsSL https://dl.k8s.io/release/stable-1.35.txt)
  kubectl_url="https://dl.k8s.io/release/$kubectl_version/bin/linux/$arch/kubectl"
  curl -fsSLO "$kubectl_url"
  curl -fsSLO "$kubectl_url.sha256"
  printf '%s  kubectl\n' "$(cat kubectl.sha256)" | sha256sum -c -

  helm_archive="helm-v4.3.1-linux-$arch.tar.gz"
  curl -fsSLO "https://get.helm.sh/$helm_archive"
  curl -fsSLo helm.sha256 "https://get.helm.sh/$helm_archive.sha256sum"
  sha256sum -c helm.sha256
  tar -xzf "$helm_archive" "linux-$arch/helm"

  install -d "$HOME/.local/bin"
  install -m 0755 kubectl "linux-$arch/helm" "$HOME/.local/bin/"
)
```

```bash
cd "$HOME/socialnetwork-autoscaling-demo"
export PATH="$HOME/.local/bin:$PATH"
export KUBECONFIG="$HOME/.kube/config"
export KUBE_CONTEXT="<your-kubernetes-context>"
export SN_SOURCE_ROOT="$HOME/DeathStar2Bench"
export SN_RESULTS="$PWD/results/sn-knee/jaeger-fanout-high-rps"

# Replace with your worker hostname labels
export SN_APP_WORKER="<application-worker>"
export SN_TEXT_WORKER="<text-worker>"
export SN_USER_TIMELINE_MONGO_WORKER="<mongodb-worker>"
export SN_LOAD_WORKER="<load-generator-worker>"

set -o pipefail
k() { kubectl --kubeconfig "$KUBECONFIG" --context "$KUBE_CONTEXT" "$@"; }
h() { helm --kubeconfig "$KUBECONFIG" --kube-context "$KUBE_CONTEXT" "$@"; }
```

Initialize the new directory once. This saves the four rates and three trials per rate. The standalone sweep uses only 250 RPS. Initialization stops if the directory already exists.

```bash
bash scripts/sn-fanout-ram.sh init
```

Check the worker labels, available namespaces and node utilization.

```bash
k get nodes "$SN_APP_WORKER" "$SN_TEXT_WORKER" "$SN_USER_TIMELINE_MONGO_WORKER" \
  "$SN_LOAD_WORKER" -L kubernetes.io/hostname,node.kubernetes.io/instance-type
k get namespaces
k top nodes
```

If `Metrics API not available`, run the following once.

```bash
k -n kube-system apply -f https://github.com/kubernetes-sigs/metrics-server/releases/download/v0.9.0/components.yaml &&
k -n kube-system rollout status deployment/metrics-server --timeout=3m &&
k wait --for=condition=Available apiservice/v1beta1.metrics.k8s.io --timeout=2m &&
k top nodes
```

### Prepare monitoring and FoxTrot once
Install the Prometheus stack if it is absent.

```bash
h install kps kube-prometheus-stack \
  --repo https://prometheus-community.github.io/helm-charts --version 88.2.0 \
  -n monitoring --create-namespace -f manifests/kps-values.yaml \
  --wait --timeout 20m
```

Install the [FoxTrot operator](../redis-foxtrot-autoscaler/operator.yaml) if absent.

```bash
k wait --for=condition=Established crd/servicemonitors.monitoring.coreos.com --timeout=2m &&
k apply -f redis-foxtrot-autoscaler/operator.yaml &&
k wait --for=condition=Established crd/redisclusters.cache.example.com --timeout=2m &&
k -n redis-operator-system rollout status deployment/redis-operator-controller-manager --timeout=5m
```

## 2. Copy the chart and deploy

We used DeathStar2Bench commit [`f74cba8a4105`](https://github.com/chiragcshetty/DeathStar2Bench/commit/f74cba8a4105187dd6b1cc6cffb0d444f5428ba2).
```bash
# Copy the instrumented chart from the DeathStar2Bench repo
mkdir "$SN_RESULTS/chart" &&
cp -a "$SN_SOURCE_ROOT/socialNetwork/helm-chart/dev_socialnetwork/." "$SN_RESULTS/chart/" &&

# Add nodeSelector support and a volume for local frontend files, also connect home-timeline Redis to FoxTrot cluster
patch --fuzz=0 --batch -d "$SN_RESULTS/chart" -p1 < patches/socialnetwork-jaeger-chart.patch &&

# Restore earlier nginx config
cp DeathStarBench/socialNetwork/helm-chart/socialnetwork/templates/configs/nginx/nginx.tpl \
  "$SN_RESULTS/chart/templates/configs/nginx/nginx.tpl"
```

Package the frontend Lua and render the [experiment values](../manifests/socialnetwork-jaeger-values.yaml) with the worker hostname labels from step 1.

```bash
# package the frontend Lua files
mkdir -p "$SN_RESULTS/chart/files" &&

tar -czf "$SN_RESULTS/chart/files/frontend-assets.tgz" -C "$SN_SOURCE_ROOT" \
  socialNetwork/gen-lua \
  socialNetwork/docker/openresty-thrift/lua-thrift \
  socialNetwork/nginx-web-server/lua-scripts \
  socialNetwork/nginx-web-server/pages \
  socialNetwork/keys \
  socialNetwork/media-frontend/lua-scripts &&

# Make these available to Kubernetes
cp manifests/socialnetwork-jaeger-assets.yaml "$SN_RESULTS/chart/templates/frontend-assets.yaml" &&

# Fill in the worker hostname labels, environment variable placeholders replaced with actual values
envsubst '${SN_APP_WORKER} ${SN_TEXT_WORKER} ${SN_USER_TIMELINE_MONGO_WORKER}' \
  < manifests/socialnetwork-jaeger-values.yaml > "$SN_RESULTS/values.yaml"
```

```bash
# render the chart
helm template sn-knee "$SN_RESULTS/chart" -n sn-knee --kube-version 1.35.10 \
  -f "$SN_RESULTS/values.yaml" > /dev/null
```

Make sure that `sn-knee`, `sn-redis-ram-3` and `sn-redis-ram-4` are unused.

```bash
k create namespace sn-knee &&
k get namespace sn-knee -o jsonpath='{.metadata.uid}' > "$SN_RESULTS/sn-knee.uid" &&
helm --kubeconfig "$KUBECONFIG" --kube-context "$KUBE_CONTEXT" install sn-knee \
  "$SN_RESULTS/chart" -n sn-knee -f "$SN_RESULTS/values.yaml" \
  --wait --timeout 15m &&
k -n sn-knee get deploy,pods,svc,hpa -o wide
```

## 3. Initialize the workload

Start the NGINX forward for graph initialization. The sweep retrieves traces through the Kubernetes API. Leave Jaeger running with 10% sampling.

```bash
kubectl --kubeconfig "$KUBECONFIG" --context "$KUBE_CONTEXT" -n sn-knee \
  port-forward service/nginx-thrift 18082:8080 > /dev/null &
SN_NGINX_PF=$!
```

Run this **once on the fresh deployment**. It creates users and follows through NGINX.

```bash
bash scripts/sn-fanout-ram.sh seed
```

The [initializer](../scripts/init-sn-fanout-graph.py) uses the same author selection as the graph analysis. It keeps `$SN_RESULTS/authors.tsv` and discards the temporary graph files. The command stops if any of the 16 follower counts differ. You can now stop the NGINX forward as shown in [section 9](#9-pause-recover-or-clean-up).

Create the wrk2 pod on the selected load worker.

```bash
k patch --local -f manifests/wrk2-pod.yaml --type=strategic -p "
metadata:
  namespace: sn-knee
spec:
  nodeSelector:
    kubernetes.io/hostname: '$SN_LOAD_WORKER'
  containers:
    - name: wrk2
      resources:
        requests:
          cpu: 500m
" -o yaml | k apply -f -
```

Wait for wrk2, then stream the Lua workload directly into its pod.

```bash
k -n sn-knee wait --for=condition=Ready pod/sn-wrk2 --timeout=15m &&
{
  printf 'local authors = {%s}\n' "$(cut -f1 "$SN_RESULTS/authors.tsv" | paste -sd, -)"
  cat <<'LUA'
local socket = require("socket")
math.randomseed(math.floor(socket.gettime() * 1000000))

request = function()
  local author = authors[math.random(#authors)]
  local body = "username=username_" .. author .. "&user_id=" .. author ..
               "&text=sample+timeline+post&post_type=0"
  return wrk.format("POST", "/wrk2-api/post/compose",
                    { ["Content-Type"] = "application/x-www-form-urlencoded" }, body)
end
LUA
} | k -n sn-knee exec -i sn-wrk2 -c wrk2 -- sh -c 'cat > /work/compose-fanout.lua'
```

## 4. Verify standalone and send a smoke test

Run the [read-only check](../scripts/check-sn-fanout.sh).

```bash
bash scripts/check-sn-fanout.sh standalone
```

**Review placement before each block.** Stop if an active master shares a worker with another active master or with `sn-wrk2`.

Once the check passes, send a 30-second smoke test at 25 RPS.

```bash
bash scripts/sn-fanout-ram.sh smoke standalone
```

## 5. Measure standalone

**Every sweep command below writes application data.** Before **each trial**, the [sweep](../scripts/run-sn-fanout-sweep.sh) clears generated posts, URLs and timelines while preserving users and the graph.

Each trial waits 15 s for drain, resets, warms up for 30 s at 125 RPS, waits 15 s and sends 60 s of measured traffic with four threads, 40 connections, exponential arrivals and a 10 s timeout.

After warm-up every author must have at least **160 posts**.

Run three standalone trials at 250 RPS. Each completed trial prints the achieved RPS, HTTP p99 and usable trace count. The sweep saves the measured wrk2 output for manual review.

```bash
bash scripts/run-sn-fanout-sweep.sh standalone
```

## 6. Switch to three active masters

Both FoxTrot blocks use the [same template](../manifests/redis-foxtrot-masters.yaml) and [manual helper](../scripts/sn-fanout-ram.sh).

```bash
bash scripts/sn-fanout-ram.sh create 3 &&
bash scripts/sn-fanout-ram.sh configure 3

k -n sn-redis-ram-3 get pods -o wide
k -n sn-redis-ram-3 exec redis-cluster-0 -c redis -- redis-cli CLUSTER INFO
k -n sn-redis-ram-3 exec redis-cluster-0 -c redis -- redis-cli CLUSTER NODES
```

```bash
bash scripts/sn-fanout-ram.sh switch 3 &&
bash scripts/sn-fanout-ram.sh smoke 3
```

Proceed only after a passing smoke test with new ZADDs on every active master. If it fails, rerun the `smoke` command on its own. 

```bash
bash scripts/run-sn-fanout-sweep.sh ram-3
```

## 7. Switch to four active masters

```bash
bash scripts/sn-fanout-ram.sh create 4 &&
bash scripts/sn-fanout-ram.sh configure 4

k -n sn-redis-ram-4 get pods -o wide
k -n sn-redis-ram-4 exec redis-cluster-0 -c redis -- redis-cli CLUSTER INFO
k -n sn-redis-ram-4 exec redis-cluster-0 -c redis -- redis-cli CLUSTER NODES
```

```bash
bash scripts/sn-fanout-ram.sh switch 4 &&
bash scripts/sn-fanout-ram.sh smoke 4
```

After a passing smoke test with writes on all four masters, run and review the final 12 measurements. Again, you may need to rerun the smoke test.

```bash
bash scripts/run-sn-fanout-sweep.sh ram-4
```

## 8. Extract home-timeline Redis CPU from Prometheus

Run this after [section 8](socialnetwork-jaeger-redis-fanout.md#8-plot-and-interpret-the-comparison) with `k` and `SN_RESULTS` from [section 1](socialnetwork-jaeger-redis-fanout.md#1-install-the-tools-and-set-up-the-terminals).

The query reads container CPU in cores. For FoxTrot it selects historical masters and excludes the [standby pair](../redis-foxtrot-autoscaler/internal/controller/rediscluster_controller.go#L552-L563). Each complete response goes in `$SN_RESULTS/prometheus/<trial>.json`.

```bash
(
  set -eu
  set -o noclobber

  # creating the output directory
  mkdir -p "$SN_RESULTS/prometheus"
  api=/api/v1/namespaces/monitoring/services/http:prometheus-operated:9090/proxy/api/v1/query

  # looping through every file in the results directory
  for log in "$SN_RESULTS"/*-run-*-rate-*.wrk.txt; do
    trial=$(basename "$log" .wrk.txt)
    out="$SN_RESULTS/prometheus/$trial.json"
    [[ -e "$out" ]] && continue

    # based on trial, finding how many Redis instances to expect
    case "$trial" in
      standalone-*) count=1; pods='namespace="sn-knee",container="home-timeline-redis"' ;;
      ram-3-*) count=3; pods='namespace="sn-redis-ram-3",container="redis",pod=~"redis-cluster-[0-5]"' ;;
      ram-4-*) count=4; pods='namespace="sn-redis-ram-4",container="redis",pod=~"redis-cluster-[0-7]"' ;;
    esac

    # building the query
    query="sum by (namespace,pod) (rate(container_cpu_usage_seconds_total{$pods}[60s]))"
    if (( count > 1 )); then
      # only the masters are queried
      query+=' and on (namespace,pod) redis_instance_info{role="master"}'
    fi

    # finding the last time the file was modified (60 s window)
    end=$(stat -c %Y "$log")
    encoded=$(jq -rn --arg q "$query" '$q | @uri')
    # evaluates the query at the timestamp
    response=$(k get --raw "$api?time=$end&query=$encoded")
    if [[ $(jq '.data.result | length' <<< "$response") == "$count" ]]; then
      printf '%s\n' "$response" > "$out"
    else
      echo "Incomplete CPU data for $trial" >&2
    fi
  done
)
```

A complete sweep yields 27 files. The [plotter](../scripts/plot-sn-fanout-cpu.py) shows total CPU and the busiest master's average CPU for each trial.

```bash
/usr/bin/python3 scripts/plot-sn-fanout-cpu.py --results "$SN_RESULTS"
```

The figure goes to `plots/sn-fanout/<results-directory-name>/06-redis-cpu.png`.

## 9. Saving other relevant information
To save placement across configurations

```sh
(
  set -euo pipefail
  set -o noclobber

  # Creating the placement output directory
  mkdir -p "$SN_RESULTS/placement"

  api=/api/v1/namespaces/monitoring/services/http:prometheus-operated:9090/proxy/api/v1/query

  # fetches pod metadata
  query='kube_pod_info{namespace=~"sn-knee|sn-redis-ram-[34]"} and on (namespace,pod,uid) (kube_pod_status_phase{phase="Running"} == 1)'

  encoded=$(jq -rn --arg q "$query" '$q | @uri')

  # looping over the 3 experiment configurations
  for block in standalone ram-3 ram-4; do
    cpu="$SN_RESULTS/prometheus/$block-run-1-rate-250.json"
    end=$(jq -r '.data.result[0].value[0]' "$cpu")

    # extracting namespace, pod, and node labels
    rows=$(k get --raw "$api?time=$end&query=$encoded" |
      jq -er '.data.result[].metric |
        [.namespace, .pod, .node] | @tsv' |
      sort)

    printf 'namespace\tpod\tnode\n%s\n' "$rows" \
      > "$SN_RESULTS/placement/$block.tsv"
  done
)
```

## 10. Plot and interpret the comparison
```bash
/usr/bin/python3 scripts/plot-sn-fanout.py --results "$SN_RESULTS"
```

For each rate and configuration, the table shows three-trial medians for HTTP p99, total CPU cores used by active Redis masters and CPU utilization on the busiest worker hosting a master.

The four PNGs go to `plots/sn-fanout/<results-directory-name>/`.

| Figure | What it shows |
| --- | --- |
| `01-http-latency.png` | wrk2 HTTP p50 and p99 for each trial, the median and range |
| `03-span-latency.png` | Median trial p50 and p95 for each Jaeger operation. Nested spans overlap. |
| `04-trace-breakdown.png` | Time spent in each stage for typical and slow compose RPCs |
| `05-redis-tail.png` | Fraction of sampled home Redis client spans at or above each duration |
| `06-redis-cpu.png` | Shows the busiest worker and average CPU across each run for configs tested |


## 11. Clean up

Once the graph is initialized, stop the NGINX forward in its original terminal if it is still running.

```bash
kill "$SN_NGINX_PF"
```

Delete the active namespaces
```bash
(
  set -eu
  for ns in sn-knee sn-redis-ram-3 sn-redis-ram-4; do
    saved=$(cat "$SN_RESULTS/$ns.uid")
    test -n "$saved" && test "$saved" = "$(k get namespace "$ns" -o jsonpath='{.metadata.uid}')" || exit 1
  done
  k delete namespace sn-knee
  k delete namespace sn-redis-ram-3 sn-redis-ram-4
  k get namespaces
)
```

## 12. Results

Below, we provide results from a representative run of this experiment.
**Four active Redis masters had lower HTTP p99 than three at every tested rate.**

### End-to-end HTTP latency

wrk2 measured end-to-end compose-post latency. The figure shows each trial’s p50 and p99 and the median and range across three trials.

| Target RPS | Median HTTP p99, 3 masters | Median HTTP p99, 4 masters | Reduction |
| ---: | ---: | ---: | ---: |
| 250 | 32.53 ms | 28.93 ms | 11.1% |
| 300 | 38.01 ms | 31.52 ms | 17.1% |
| 350 | 43.52 ms | 34.27 ms | 21.3% |
| 400 | 54.59 ms | 39.90 ms | 26.9% |

![wrk2 HTTP p50 and p99 by request rate and Redis configuration](../plots/sn-fanout/jaeger-fanout-high-rps/01-http-latency.png)

### Latency by Jaeger operation

For each Jaeger operation, we calculated p50 and p95 within each trial. The heatmaps show the median of each percentile across the three trials. Home-timeline Redis fan-out p95 latency was lower with four FoxTrot masters than with three.

![Jaeger span p50 and p95 in milliseconds for each operation and configuration](../plots/sn-fanout/jaeger-fanout-high-rps/03-span-latency.png)

### Where typical and slow requests spent time

We ranked sampled ComposePost RPCs by duration within each trial and averaged the time spent in each stage for typical requests (p40–p60) and the slowest 10%. Across all tested rates, the slowest group spent less time on Redis fan-out with four masters than with three.

![Mean time per stage for typical ComposePost traces and the slowest 10%](../plots/sn-fanout/jaeger-fanout-high-rps/04-trace-breakdown.png)

### How often Redis fan-out was slow

Each curve represents one trial. At any duration on the horizontal axis, the vertical axis shows the percentage of sampled fan-out spans that lasted at least that long. The three-master configuration generally had higher latencies for this span than the four-master configuration.

![Percentage of Redis fan-out spans at or above each duration, grouped by request rate](../plots/sn-fanout/jaeger-fanout-high-rps/05-redis-tail.png)

### Redis CPU usage

Each bar uses a 60-second CPU average from Prometheus. The top panel sums CPU across active masters. The bottom panel shows the busiest master. The Redis servers had no CPU limits. Their average CPU usage suggests that sustained CPU saturation was unlikely.

![Total CPU across active Redis masters and CPU on the busiest master in each trial](../plots/sn-fanout/jaeger-fanout-high-rps/06-redis-cpu.png)

**Placement limitation.** The load generator shared a worker with standalone Redis and, in the four-master configuration, with one active Redis master. Placement may have affected network latency and resource contention, but I do not think this overturns our results.

## Future Step

With autoscaling disabled, we observed lower HTTP p99 latency with four active Redis masters than with three at every tested rate. In a future experiment, one should enable FoxTrot autoscaling on the three-master setup and test whether automatically adding a fourth master under load produces a similar improvement in end-to-end latency.
