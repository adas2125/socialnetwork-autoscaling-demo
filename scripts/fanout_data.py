from collections import defaultdict
import json
import math
from pathlib import Path
import re
import sys

import numpy as np

REDIS = "write_home_timeline_redis_update_client"
CLIENT = "compose_post_client"

# mapping to human-readable names
OPERATIONS = {
    CLIENT: "Compose RPC",
    "compose_post_server": "Compose server",
    "compose_text_client": "Text RPC",
    "store_post_client": "Store post RPC",
    "post_storage_mongo_insert_client": "Post MongoDB",
    "write_user_timeline_client": "User timeline RPC",
    "write_user_timeline_mongo_insert_client": "User MongoDB",
    "write_user_timeline_redis_update_client": "User Redis",
    "write_home_timeline_client": "Home timeline RPC",
    "get_followers_client": "Followers RPC",
    "social_graph_redis_get_client": "Social graph Redis",
    REDIS: "Home Redis fan-out",
}

# where time is spent during a ComposePost request
STAGES = ("Parallel preparation", "Post storage", "User timeline",
          "Follower lookup", "Home Redis fan-out", "Other / ambiguous")

# preparation RPCs (started in parallel, see ComposePostHandler.h)
PREP = ("compose_text_client", "compose_media_client", "compose_creator_client",
        "compose_unique_id_client")


def read_wrk(path, *, measured=False):
    """Parse wrk2 output and return latency percentiles, request rate and timeouts."""
    text = path.read_text()

    def latency(percent):
        value, unit = re.search(rf"^\s*{percent}\.000%\s+([\d.]+)(us|ms|s)", text, re.M).groups()
        return float(value) * {"us": .001, "ms": 1, "s": 1000}[unit]

    if not re.search(r"^\s*[1-9]\d* requests in", text, re.M):
        raise ValueError("wrk2 completed no requests")
    http = re.search(r"Non-2xx or 3xx responses:\s*(\d+)", text)
    socket = re.search(r"Socket errors: connect (\d+), read (\d+), write (\d+), timeout (\d+)", text)
    connect, read, write, timeout = map(int, socket.groups()) if socket else (0, 0, 0, 0)
    errors = int(http[1]) if http else 0
    socket_errors = connect + read + write

    # errors were discovered in the wrk2 output
    if errors or socket_errors:
        message = f"wrk2 reported {errors} HTTP and {socket_errors} socket errors"
        if not measured:
            raise ValueError(message)
        print(message, file=sys.stderr)
    if not measured:
        return
    rate = float(re.search(r"Requests/sec:\s+([\d.]+)", text)[1])
    return latency(50), latency(99), rate, timeout

def check_warmup(folder):
    """Verification of warm-up author counts, posts per author and expected fan-out writes."""
    rows = (folder / "warmup-authors.tsv").read_text().splitlines()
    authors = [tuple(map(int, row.split())) for row in rows]
    # verify the warm-up author count and minimum posts per author
    if len(authors) != 16 or min(posts for _, _, posts in authors) < 160:
        raise ValueError("Warm-up requires 160 posts per author")
    # verify that warm-up writes match the expected follower fan-out
    expected = sum(followers * posts for _, followers, posts in authors)
    writes = (folder / "warmup-writes.tsv").read_text().splitlines()
    if sum(int(row.split()[1]) for row in writes) != expected:
        raise ValueError("Warm-up writes do not match the expected fan-out")


def breakdown(spans):
    """Partition compose_post_client by elapsed time. Never add nested percentages.
    TODO: needs to be verified in the codebase."""
    by_name = defaultdict(list)
    for s in spans:
        by_name[s["operationName"]].append(s)

    def one(name, parent=None):
        """Verifying a unique span and its parent relationship."""
        matches = by_name[name]
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous stage")
        span = matches[0]
        if parent and not any(r["refType"] == "CHILD_OF" and r["spanID"] == parent["spanID"]
                              for r in span.get("references", [])):
            raise ValueError("Incomplete parent chain")
        return span

    def bounds(span, parent):
        """Clamps a span's time bounds to its parent window."""
        start = span["startTime"]
        return max(start, parent[0]), min(start + span["duration"], parent[1])

    # the expected parent chain for all spans used in the breakdown
    client = one(CLIENT)
    server = one("compose_post_server", client)
    home = one("write_home_timeline_client", server)
    writer = one("write_home_timeline_server", home)
    first = client["startTime"]
    last = first + client["duration"]
    if last <= first:
        raise ValueError("Empty trace")

    # Clip each child to its parent. The four preparation RPCs share a stage.
    compose_window = bounds(server, (first, last))
    home_window = bounds(writer, bounds(home, compose_window))
    intervals = []

    def add(stage, span, window):
        """Adding a clipped span interval to the stage breakdown."""
        lo, hi = bounds(span, window)
        if hi > lo:
            intervals.append((lo, hi, stage))

    # preparation RPCs
    for op in PREP:
        add(0, one(op, server), compose_window)

    # store the post and write the user's home timeline\
    # this order is verified in HomeTimelineHandler.h lines 419-434
    add(1, one("store_post_client", server), compose_window)
    add(2, one("write_user_timeline_client", server), compose_window)
    add(3, one("get_followers_client", writer), home_window)
    add(4, one(REDIS, writer), home_window)

    # Count elapsed time once even when multiple spans cover the same interval.
    points = sorted({first, last} | {t for a, b, _ in intervals for t in (a, b)})
    totals = np.zeros(len(STAGES))
    for a, b in zip(points, points[1:]):
        active = {group for lo, hi, group in intervals if lo <= a and b <= hi}
        # Overlapping stages and gaps count once in the last bar segment.
        stage = active.pop() if len(active) == 1 else -1
        totals[stage] += (b - a) / 1000
    return totals


def trace_data(document, start, end):
    traces = document["data"]
    if document.get("errors") or not traces or len(traces) >= 10000:
        raise ValueError("Empty, failed or truncated Jaeger query")

    durations = defaultdict(list)
    stages = []
    seen = set()
    for trace in traces:
        spans = trace["spans"]
        roots = [s for s in spans if s["operationName"] == CLIENT]

        # reject traces without exactly one root span or outside the time window
        if len(roots) != 1 or not start <= roots[0]["startTime"] <= end:
            continue
        if trace["traceID"] in seen or any(tag["key"] == "error" and str(tag["value"]).lower() == "true"
                                           for s in spans for tag in s.get("tags", [])):
            continue
        seen.add(trace["traceID"])

        try:
            # append the elapsed-time breakdown for this trace
            stages.append(breakdown(spans))
        except ValueError:
            continue  # Skip incomplete traces.
        for span in spans:
            op = span["operationName"]
            # add the span duration for each tracked operation
            if op in OPERATIONS:
                durations[op].append(span["duration"] / 1000)

    n = len(stages)
    if n < 10:
        raise ValueError(f"Only {n} usable traces")
    ranked = np.array(stages)[np.argsort(durations[CLIENT])]

    # "spans": per-operation p50 and p95 durations in milliseconds
    # "typical": mean stage breakdown for the middle 20% of traces by root duration
    # "slow": mean stage breakdown for the slowest 10% of traces
    # "redis_ms": raw Redis span durations in milliseconds
    return {
        "spans": {op: np.percentile(values, [50, 95]).tolist() for op, values in durations.items()},
        "typical": ranked[math.floor(.4*n):math.ceil(.6*n)].mean(axis=0).tolist(),
        "slow": ranked[-math.ceil(.1*n):].mean(axis=0).tolist(),
        "redis_ms": durations[REDIS],
    }, n


def cpu_data(folder, start, end):
    # Pair each active Redis container with its worker at the same sample time.
    masters = {}
    for row in (folder.parent / "masters.tsv").read_text().splitlines():
        pod, worker, *_ = row.split()
        masters[pod] = worker
    samples = defaultdict(dict)
    for row in (folder / "cpu.tsv").read_text().splitlines():
        timestamp, kind, name, container, value = row.split()
        if not start <= int(timestamp) <= end:
            continue
        if kind == "node" and value.endswith("%"):
            samples[timestamp][name] = float(value[:-1])
        elif name in masters and container in ("redis", "home-timeline-redis"):
            samples[timestamp][name] = float(value[:-1]) / 1000 if value.endswith("m") else float(value)
    needed = set(masters) | set(masters.values())
    valid = [s for s in samples.values() if needed <= s.keys()]
    if not masters or len(valid) < 2:
        raise ValueError("Missing paired Redis and worker CPU samples")

    # return mean Redis CPU cores and worker CPU percentage for each master-worker pair
    return [{"mean_cores": np.mean([s[pod] for s in valid]),
             "worker_pct": np.mean([s[worker] for s in valid])}
            for pod, worker in masters.items()]


def summarize(folder):
    start, end = map(int, (folder / "window-us.txt").read_text().split())
    p50, p99, rate, timeout = read_wrk(folder / "wrk.txt", measured=True)
    document = json.loads((folder / "traces.json").read_text())
    data, usable = trace_data(document, start, end)
    data["http_p50_ms"] = p50
    data["http_p99_ms"] = p99
    data["masters"] = cpu_data(folder, start, end)
    (folder / "plot.json").write_text(json.dumps(data, allow_nan=False) + "\n")
    print(f"{folder.name} | {rate:.2f} RPS | p99 {p99:.2f} ms | {usable} usable traces"
          + (f" | wrk2 timeout counter {timeout}" if timeout else ""))

if __name__ == "__main__":
    action, path = sys.argv[1:]
    folder = Path(path)
    try:
        if action == "measure":
            summarize(folder)
        else:
            read_wrk(folder / "wrk.txt")
            if action == "warmup":
                check_warmup(folder)
    except ValueError as exc:
        sys.exit(f"{action} failed. {exc}")
