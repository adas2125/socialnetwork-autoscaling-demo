#!/usr/bin/env python3
import json
import re
from datetime import datetime
from pathlib import Path
import matplotlib
import matplotlib.pyplot as plt
from matplotlib.colors import LogNorm
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results/sn-knee/jaeger-sweep"
OUTPUT = ROOT / "plots/sn-jaeger"
RUNS, RATES = (2, 3, 4, 5, 6), (150, 300, 600, 1200)
WORKER = "node-4"  # Application worker in the adjusted CPU logs.
REDIS = "write_home_timeline_redis_update_client"
COLORS = {2: "#1769aa", 3: "#c64e28", 4: "#188567", 5: "#9467bd", 6: "#8c6d31"}

# TODO: verify where these names come from
OPERATIONS = {
    "compose_outside_child_spans": "Compose: outside child RPC spans *",
    "compose_text_client": "Compose → text RPC",
    REDIS: "Home timeline → Redis",
    "social_graph_redis_get_client": "Social-graph → Redis",
    "write_user_timeline_redis_update_client": "User timeline → Redis",
    "post_storage_mongo_insert_client": "Post → MongoDB",
    "write_user_timeline_mongo_insert_client": "User timeline → MongoDB",
    "url_mongo_insert_client": "URL → MongoDB",
    "compose_user_mentions_memcached_get_client": "Mentions → Memcached",
}

def ms(val):
    num, unit = re.fullmatch(r"([\d.]+)(us|µs|ms|s)", val).groups()
    return float(num) * {"us": 1e-3, "µs": 1e-3, "ms": 1, "s": 1000}[unit]

def compose_outside_children(trace):
    parent = next(s for s in trace["spans"] if s["operationName"] == "compose_post_server")
    intervals = sorted(
        (max(parent["startTime"], s["startTime"]), min(parent["startTime"] + parent["duration"], s["startTime"] + s["duration"]))
        for s in trace["spans"] if any(r.get("refType") == "CHILD_OF" and r.get("spanID") == parent["spanID"] for r in s.get("references", []))
    )
    covered, cursor = 0, parent["startTime"]
    for left, right in intervals:
        covered += max(0, right - max(left, cursor))
        cursor = max(cursor, right)
    return (parent["duration"] - covered) / 1000

def read_cpu(path):
    samples = []
    for line in path.read_text().splitlines():
        f = line.split()
        if "Z" in line:
            samples.append({"time": datetime.fromisoformat(line.replace("Z", "+00:00")).timestamp()})
        elif f and f[0] == WORKER:
            samples[-1]["worker"] = float(f[2].strip("%"))
        elif f and f[0].startswith("home-timeline-redis-"):
            samples[-1]["redis"] = float(f[1][:-1]) / 1000 if f[1].endswith("m") else float(f[1])
    return samples

def read_data():
    latency, cpu, spans, redis = {}, {}, {}, {}
    for run in RUNS:
        samples = read_cpu(RESULTS / f"run-{run}/_adjusted_cpu.txt")  # cpu results
        for rate in RATES:
            key, trial = (run, rate), RESULTS / f"run-{run}/sweep/rate-{rate}" # e.g. key (run_id, rps) = (3, 300), trial = RESULTS / "run-3/sweep/rate-300"
            
            text = (trial / "wrk.txt").read_text()
            latency[key] = [ms(re.search(p, text, re.M).group(1)) for p in (r"Latency\s+(\S+)", r"99[.]000%\s+(\S+)")]  # obtaining the mean and p99 latency from the wrk output
            
            start, end = map(int, (trial / "window-us.txt").read_text().split())
            # obtaining samples within the time window specified by start and end
            during = [s for s in samples if start / 1e6 <= s["time"] <= end / 1e6]

            # separating by 'worker' and 'redis' CPU usage
            cpu[key] = [(np.mean([s[k] for s in during]), np.max([s[k] for s in during])) for k in ("worker", "redis")]
            
            if rate in (600, 1200):
                traces = json.loads((trial / "_adjusted_traces_v2.json").read_text())["data"]
                durations = {op: [] for op in OPERATIONS}
                for t in traces:
                    vals = {s["operationName"]: s["duration"] / 1000 for s in t["spans"]}

                    # how much time compose-post spent outside its traced child calls
                    vals["compose_outside_child_spans"] = compose_outside_children(t)
                    for op in OPERATIONS:
                        durations[op].append(vals[op])
                
                # getting the p99 span durations for each operation
                spans[key] = {op: np.percentile(v, 99) for op, v in durations.items()}

                # separating out the Redis durations for later analysis
                redis[key] = durations[REDIS]
                
    return latency, cpu, spans, redis

def plot_latency(latency):
    fig, axes = plt.subplots(1, 2, figsize=(12, 5))
    for col, (ax, title) in enumerate(zip(axes, ("Mean latency", "p99 latency"))):
        for run in RUNS:
            vals = [latency[run, r][col] for r in RATES]
            ax.plot(RATES, vals, "o-", color=COLORS[run], label=f"Run {run}")
        ax.set(title=title, xlabel="RPS", ylabel="Latency (ms)", xticks=RATES, xlim=(100, 1280), yscale="log")
        ax.grid(alpha=0.2)
        ax.legend()
    axes[0].set_ylim(5, 600)
    axes[1].set_ylim(5, 5000)
    fig.tight_layout()
    fig.savefig(OUTPUT / "01-request-latency.png")
    plt.close(fig)

def plot_cpu(cpu):
    fig, axes = plt.subplots(1, 2, figsize=(12, 5))
    for col, ax in enumerate(axes):
        for run in RUNS:
            avgs = [cpu[run, r][col][0] for r in RATES]
            ax.plot(RATES, avgs, "o-", color=COLORS[run], label=f"Run {run}")
        ax.set(xlabel="RPS", xticks=RATES)
        ax.grid(alpha=0.2)
        ax.legend()
    axes[0].set(title="Worker CPU (%)", ylabel="CPU (%)", ylim=(0, 100))
    axes[1].set(title="Redis pod CPU (cores)", ylabel="Cores", ylim=(0, 1.6))
    fig.tight_layout()
    fig.savefig(OUTPUT / "02-cpu-pressure.png")
    plt.close(fig)

def plot_spans(spans):
    fig, ax = plt.subplots(figsize=(10, 6))
    matrix = np.array([[spans[run, 1200][op] for run in RUNS] for op in OPERATIONS])
    norm = LogNorm(vmin=.1, vmax=600)
    img = ax.imshow(matrix, cmap="YlOrRd", norm=norm, aspect="auto")
    ax.set(xticks=range(len(RUNS)), xticklabels=[f"Run {run}" for run in RUNS],
           yticks=range(len(OPERATIONS)), yticklabels=list(OPERATIONS.values()),
           title="p99 Span Durations at 1,200 RPS")
    for row in range(len(OPERATIONS)):
        for col in range(len(RUNS)):
            value = matrix[row, col]
            ax.text(col, row, f"{value:.2f}", ha="center", va="center",
                    color="white" if norm(value) > .75 else "black", fontsize=10)
    fig.colorbar(img, ax=ax, label="Duration (ms)")
    # fig.text(.02, .02, "* Compose time outside the union of child RPC spans; not CPU time.\n"
    #          "Rows overlap and must not be added. Colors use a logarithmic scale.", fontsize=8)
    fig.tight_layout(rect=[0, .08, 1, 1])
    fig.savefig(OUTPUT / "03-span-latency.png")
    plt.close(fig)

def plot_redis_tail(redis):
    fig, ax = plt.subplots(figsize=(10, 6))
    for run in RUNS:
        for rate in (600, 1200):
            vals = np.sort(redis[run, rate])
            xs, first = np.unique(vals, return_index=True)
            survival = (len(vals) - first) / len(vals)
            ax.step(xs, survival, where="post", color=COLORS[run],
                    ls="--" if rate == 600 else "-", label=f"Run {run}, {rate} RPS")
    ax.set(title="Home-timeline Redis Latency CDF", xlabel="Redis client-span duration x (ms)",
           ylabel="Sampled requests with duration ≥ x", xscale="log", yscale="log",
           xlim=(.1, 1000), ylim=(.0001, 1.1))
    ax.set_yticks([1, .1, .01, .001, .0001], ["100%", "10%", "1%", "0.1%", "0.01%"])
    ax.axhline(.01, color="gray", ls=":", linewidth=1)
    ax.grid(alpha=0.2)
    ax.legend(fontsize=9, loc="upper left", bbox_to_anchor=(1.02, 1))
    fig.tight_layout()
    fig.savefig(OUTPUT / "08-redis-latency-tail.png")
    plt.close(fig)

if __name__ == "__main__":
    latency, cpu, spans, redis = read_data()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    plot_latency(latency)
    plot_cpu(cpu)
    plot_spans(spans)
    plot_redis_tail(redis)
