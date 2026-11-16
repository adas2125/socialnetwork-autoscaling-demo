# SocialNetwork: find bottlenecks with Jaeger

Run compose-post workload at **150, 300, 600, and 1.2K RPS**.
Use Jaeger to see which calls get slower, and record pod and worker CPU alongside
request latency. This follows the [standalone knee experiment](socialnetwork-knee-experiment.md). 
Redis and MongoDB stay standalone; application replicas stay fixed and autoscaling stays off.

Use three CloudLab terminals: **main**, **port-forwards**, and **CPU**.

## 1. Set up the terminals

In each CloudLab terminal, run this block.

```bash
cd ~/socialnetwork-autoscaling-demo
export PATH="$HOME/.local/bin:$PATH"

# this is a private copy specific to our cluster
source "$HOME/.config/socialnetwork-demo/hosts.env"

export SN_SOURCE_ROOT="$HOME/DeathStar2Bench"
export SN_RESULTS="$PWD/results/sn-knee/jaeger-sweep/run-2"
mkdir -p "$SN_RESULTS"
set +e +u
set -o pipefail
k() { kubectl --kubeconfig "$KUBECONFIG" --context "$KUBE_CONTEXT" "$@"; }
```

All output goes under `SN_RESULTS`. The private `hosts.env` file supplies the
connection settings and worker names; keep it outside the repository.

## 2. Copy the chart and deploy

In **main**, copy the instrumented chart. The small [chart patch](../patches/socialnetwork-jaeger-chart.patch)
adds worker selectors and a volume for local frontend files. 

```bash
# Copy the instrumented chart from the DeathStar2Bench repo
cp -r "$SN_SOURCE_ROOT/socialNetwork/helm-chart/dev_socialnetwork" "$SN_RESULTS/chart" &&

# Add nodeSelector support and a volume for local frontend files
patch -d "$SN_RESULTS/chart" -p1 < patches/socialnetwork-jaeger-chart.patch &&

# Restore earlier nginx config
cp DeathStarBench/socialNetwork/helm-chart/socialnetwork/templates/configs/nginx/nginx.tpl \
  "$SN_RESULTS/chart/templates/configs/nginx/nginx.tpl"
```

Package the frontend Lua and supporting files from the local checkout. Frontend
init containers will unpack these files.

```bash
mkdir -p "$SN_RESULTS/chart/files" &&
# generates a compressed archive of the below existing files
tar -czf "$SN_RESULTS/chart/files/frontend-assets.tgz" -C "$SN_SOURCE_ROOT" \
  socialNetwork/gen-lua \
  socialNetwork/docker/openresty-thrift/lua-thrift \
  socialNetwork/nginx-web-server/lua-scripts \
  socialNetwork/nginx-web-server/pages \
  socialNetwork/keys \
  socialNetwork/media-frontend/lua-scripts &&
# Add the Helm template that stores the frontend archive in a ConfigMap (holds frontend-assets.tgz)
cp manifests/socialnetwork-jaeger-assets.yaml "$SN_RESULTS/chart/templates/frontend-assets.yaml" &&
# Copy experiment settings, filling in worker names from the private environment
envsubst '${SN_APP_WORKER} ${SN_TEXT_WORKER} ${SN_USER_TIMELINE_MONGO_WORKER}' \
  < manifests/socialnetwork-jaeger-values.yaml > "$SN_RESULTS/values.yaml"
```

The [values file](../manifests/socialnetwork-jaeger-values.yaml) contains the experiment settings:

| Setting | Value |
| --- | --- |
| Replicas | nginx 12, compose-post 2, post-storage 5, home/user-timeline 2 each, others 1 |
| App and DB resources | 100m CPU / 128Mi memory requests, no limits |
| MongoDB / Memcached | 4.4.6 / 1.6.7 |
| Redis | 6.2.4, except home-timeline at 7.2; persistence off |
| Jaeger | 1.62.0, 10% sampling |
| Application images | Instrumented source chart defaults |

Worker selectors come from `hosts.env`. If using another cluster, update that
private mapping first. The substitution command uses `envsubst`.

Render the chart locally:
```bash
helm template sn-knee "$SN_RESULTS/chart" -n sn-knee \
  -f "$SN_RESULTS/values.yaml" > "$SN_RESULTS/rendered.yaml"
```

Create the fresh `sn-knee` namespace and deploy:

```bash
k create namespace sn-knee &&
helm --kubeconfig "$KUBECONFIG" --kube-context "$KUBE_CONTEXT" install sn-knee \
  "$SN_RESULTS/chart" -n sn-knee -f "$SN_RESULTS/values.yaml" \
  --wait --timeout 15m &&
k -n sn-knee get deploy,pods,hpa -o wide
```

## 3. Open Jaeger and initialize the workload

In **port-forwards**:

```bash
k -n sn-knee port-forward service/nginx-thrift 18082:8080 > /tmp/sn-nginx.log 2>&1 &
SN_NGINX_PF=$!
k -n sn-knee port-forward service/jaeger 16686:16686 > /tmp/sn-jaeger.log 2>&1 &
SN_JAEGER_PF=$!
```

On your **local terminal**, keep a private copy of `hosts.env` at the same path, then
open this SSH tunnel:

```bash
source "$HOME/.config/socialnetwork-demo/hosts.env"
ssh -N -L 16686:127.0.0.1:16686 "${SN_CLOUDLAB_USER}@${SN_CLOUDLAB_HOST}"
```

Open **http://127.0.0.1:16686**.

In **main**, install the graph initializer's Python dependency. First run `sudo apt-get install -y python3.12-venv`.

```bash
python3 -m venv .venv &&
.venv/bin/python -m pip install aiohttp
```

Initialize the Reed98 graph once per fresh deployment:

```bash
curl --fail -I http://127.0.0.1:18082/ &&
(cd DeathStarBench/socialNetwork && ../../.venv/bin/python scripts/init_social_graph.py \
  --graph=socfb-Reed98 --ip=127.0.0.1 --port=18082 --limit=50)
```

Create the wrk2 pod:

```bash
kubectl patch --local -f manifests/wrk2-pod.yaml --type=strategic -p "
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

```bash
# wait for the wrk2 pod and copy over the load test script for the compose-post workload
k -n sn-knee wait --for=condition=Ready pod/sn-wrk2 --timeout=15m &&
k -n sn-knee cp \
  DeathStarBench/socialNetwork/wrk2/scripts/social-network/compose-post.lua \
  sn-wrk2:/work/compose-post.lua -c wrk2
```

Check tracing with a short load:

```bash
k -n sn-knee exec sn-wrk2 -c wrk2 -- env max_user_index=962 \
  /work/DeathStarBench/wrk2/wrk -D exp -t 4 -c 40 -T 10s -d 10s -L \
  -s /work/compose-post.lua \
  http://nginx-thrift.sn-knee.svc.cluster.local:8080 -R 100
```

In Jaeger choose **nginx-web-server**, operation
**compose_post_client**, and **Find Traces**. Open a trace and check that it
connects compose-post to post-storage, user-timeline, home-timeline, and their
DB calls. Resolve missing traces before measuring; Jaeger logs are available
with `k -n sn-knee logs deployment/jaeger --tail=100`.

## 4. Record CPU and run the sweep

In **CPU**, use the same `SN_RESULTS` as main and start this loop:

```bash
while true; do
  date -u '+%FT%TZ'
  k -n sn-knee top pods --sort-by=cpu
  k top nodes
  sleep 5
done 2>&1 | tee "$SN_RESULTS/cpu.txt"
```

This records pod and whole-worker CPU/memory from the existing metrics server.

In **main**, run the sweep below. The [reset helper](../scripts/reset-sn-knee-generated.sh)
clears generated posts, URLs, and timelines while retaining users and the graph.
Only reset after the previous load has finished and its work has drained.
Each rate gets a 30-second warmup at 100 RPS, then a 60-second measurement.

```bash
mkdir -p "$SN_RESULTS/sweep"
for rate in 150 300 600 1200; do
  trial="$SN_RESULTS/sweep/rate-${rate}"
  mkdir "$trial" || break
  sleep 15

  # run the reset script
  bash scripts/reset-sn-knee-generated.sh || break

  # the 30-second warmup
  k -n sn-knee exec sn-wrk2 -c wrk2 -- env max_user_index=962 \
    /work/DeathStarBench/wrk2/wrk -D exp -t 4 -c 40 -T 10s -d 30s -L \
    -s /work/compose-post.lua \
    http://nginx-thrift.sn-knee.svc.cluster.local:8080 -R 100 \
    2>&1 | tee "$trial/warmup.txt" || break
  sleep 15

  # record placement before for the pods
  k get pods -A -o wide > "$trial/placement-before.txt" || break
  start=$(date +%s%6N)

  # do the main run
  k -n sn-knee exec sn-wrk2 -c wrk2 -- env max_user_index=962 \
    /work/DeathStarBench/wrk2/wrk -D exp -t 4 -c 400 -T 10s -d 60s -L \
    -s /work/compose-post.lua \
    http://nginx-thrift.sn-knee.svc.cluster.local:8080 -R "$rate" \
    2>&1 | tee "$trial/wrk.txt" || break
  end=$(date +%s%6N)

  # record the start and end times to query from Jaeger
  printf '%s %s\n' "$start" "$end" > "$trial/window-us.txt"

  # record placement after for the pods
  k get pods -A -o wide > "$trial/placement-after.txt" || break
  sleep 15

  # collect traces for compose_post_client operation (10K traces)
  curl --fail --silent --show-error --get http://127.0.0.1:16686/api/traces \
    --data-urlencode service=nginx-web-server \
    --data-urlencode operation=compose_post_client \
    --data-urlencode "start=$start" --data-urlencode "end=$end" \
    --data-urlencode limit=10000 -o "$trial/traces.json" || break
  printf 'http://127.0.0.1:16686/search?service=nginx-web-server&operation=compose_post_client&lookback=custom&start=%s&end=%s&limit=300\n' \
    "$start" "$end" > "$trial/jaeger-url.txt"
done
```

Each trial saves wrk2 results, pod placement, the time window in **Unix
microseconds**, raw Jaeger traces, and a URL for inspecting that window.
Jaeger samples requests, and the query saves at most 10,000 traces; a full
result may be truncated. Stop CPU collection with Ctrl+C.

For the next sweep, run this in both **main** and **CPU** terminals:

```bash
export SN_RESULTS="$PWD/results/sn-knee/jaeger-sweep/run-3"
mkdir -p "$SN_RESULTS"
```

Restart CPU collection and repeat **section 4 only**, keeping the deployment
and initialized graph. For a third sweep, use `run-4` in both terminals.

## 5. Find where latency grows

Start with the workload results:

```bash
grep -EH 'Latency |50[.]000%|99[.]000%|Requests/sec:|Socket errors:|Non-2xx' \
  "$SN_RESULTS"/sweep/rate-*/wrk.txt
```

Open a trial's `jaeger-url.txt` URL on your laptop. Keep interactive results around **300**
to avoid browser crashes. **Longest First** sorts the returned sample.

Compare several typical and slow traces at 150, 600, and 1,200 RPS. In each
waterfall, follow the branch that delays completion and expand its child spans:

| Look at | Question |
| --- | --- |
| `post_storage_mongo_insert_client` | Does the MongoDB insert get slower? |
| `write_user_timeline_mongo_insert_client` | Does the timeline MongoDB update get slower? |
| `write_user_timeline_redis_update_client` | Does the user-timeline Redis update get slower? |
| `write_home_timeline_redis_update_client` | Does the home-timeline Redis fanout get slower? |
| `get_followers_client` and its Redis child | Is time in the social-graph RPC or its Redis call? |
| Long client span, short server child | Is delay outside the server's traced work? |

Check `cpu.txt`. Several services slowing on a busy worker suggests contention.
A long database client span can include network, driver/pool, and scheduling
waits. I will record a few trace IDs/screenshots and write down **which branch grew, whether
its DB child grew, and whether its worker was busy**. This is enough to identify
where to investigate next. To regenerate the four PNG figures from saved runs 2–6, keep `hosts.env` loaded
so the plotting script can select `SN_APP_WORKER` in the CPU logs:

```bash
.venv/bin/python scripts/plot-sn-jaeger.py
```

## 6. Pause or clean up

In the **port-forwards** terminal:

```bash
kill "$SN_NGINX_PF" "$SN_JAEGER_PF"
```

When finished with this deployment, remove its namespace:

```bash
k delete namespace sn-knee
```
