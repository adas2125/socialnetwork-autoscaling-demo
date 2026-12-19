#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np

from fanout_data import OPERATIONS, STAGES

ROOT = Path(__file__).resolve().parents[1]
BLOCKS = {"standalone": "Standalone", "ram-3": "3 masters", "ram-4": "4 masters"}


def load_trials(root):
    """
    trials contains p50/p99 latency, spans, typical 
    (mean stage durations of middle 30th-60th percentiles of traces),
    slow, redis_ms (fan-out span durations), masters (avg cpu cores 
    consumed by each active master)
    """
    rates = [int(rate) for rate in (root / "rates.txt").read_text().split()]
    runs = int((root / "trials-per-rate.txt").read_text())
    cells = {}
    for rate in rates:
        for block in BLOCKS:
            if block == "standalone" and rate > 250:
                continue
            trials = []
            for run in range(1, runs + 1):
                path = root / f"{block}-run-{run}-rate-{rate}.json"
                trials.append(json.loads(path.read_text()))
            cells[block, rate] = trials
    return rates, cells

def print_summary(cells):
    # print("Medians across trials")
    print("RPS  Backend     HTTP p99 (ms)  Redis cores  Busiest worker")
    for (block, rate), trials in cells.items():
        samples = []
        for trial in trials:
            total = sum(m["mean_cores"] for m in trial["masters"])
            busiest = max(m["worker_pct"] for m in trial["masters"])
            samples.append((trial["http_p99_ms"], total, busiest))
        # print(f"samples: {samples}")
        p99, cores, worker = np.median(samples, axis=0)
        print(f"{rate:3}  {BLOCKS[block]:10}  {p99:13.2f}  {cores:11.3f}  {worker:13.1f}%")

def save(fig, path):
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)

def plot_http(rates, cells, out):
    fig, axes = plt.subplots(1, 2, figsize=(10, 4))
    for ax, percentile in zip(axes, (50, 99)):
        field = f"http_p{percentile}_ms"
        for i, (block, label) in enumerate(BLOCKS.items()):
            # skip if block is standalone and percentile is 99
            if block == "standalone" and percentile == 99:
                continue
            x = [rate for rate in rates if (block, rate) in cells]
            values = [[t[field] for t in cells[block, rate]] for rate in x]
            ax.plot(x, values, ".", color=f"C{i}")
            ax.vlines(x, np.min(values, axis=1), np.max(values, axis=1), color=f"C{i}")
            ax.plot(x, np.median(values, axis=1), "o-", color=f"C{i}", label=label)
        ax.set(title=f"HTTP p{percentile}", xlabel="RPS", xticks=rates, ylabel="ms")
    axes[0].legend()
    save(fig, out / "01-http-latency.png")

def plot_spans(labels, cells, out):
    # latency shape: (operations, configurations, percentiles)
    latency = np.full((len(OPERATIONS), len(cells), 2), np.nan)
    
    # Iterate through configurations
    for col, trials in enumerate(cells.values()):
        # Iterate through operations
        for row, op in enumerate(OPERATIONS):
            # check that the operation exists
            if all(op in t["spans"] for t in trials):
                # take the median latency percentiles (p50, p95) across trials for this operation. default num: 3
                # and store it in the array for this operation and configuration
                latency[row, col] = np.median([t["spans"][op] for t in trials], axis=0)

    fig, axes = plt.subplots(2, 1, figsize=(12, 9))

    # median and p95 latency heatmaps
    for i, percentile in enumerate((50, 95)):
        ax = axes[i]
        # obtain values associated with this percentile
        values = latency[:, :, i]
        ax.imshow(values, aspect="auto", cmap="Blues", norm="log", alpha=0.5)
        for (row, col), value in np.ndenumerate(values):
            if np.isfinite(value):
                ax.text(col, row, f"{value:.2f}", ha="center", va="center")
        ax.set_title(f"Span p{percentile} (ms)")
        ax.set_xticks(range(len(labels)), labels)
        ax.set_yticks(range(len(OPERATIONS)), list(OPERATIONS.values()))
    save(fig, out / "03-span-latency.png")

def plot_breakdown(labels, cells, out):
    fig, axes = plt.subplots(2, 1, figsize=(13, 7))
    # these groups are already in our saved traces
    for ax, group, title in zip(axes, ("typical", "slow"), ("Typical (p40–p60)", "Slowest 10%")):
        group_labels = []
        means = []
        for label, (block, rate) in zip(labels, cells):
            if block == "standalone":
                continue
            group_labels.append(label)
            trials = cells[block, rate]
            means.append(np.mean([t[group] for t in trials], axis=0))
        bottom = np.zeros(len(group_labels))

        # Iterate through each stage and stack its mean time on top of the previous stages
        # trace operations were previously assigned to stages in fanout_data.py
        for stage, times in zip(STAGES, np.transpose(means)):
            ax.bar(group_labels, times, bottom=bottom, label=stage)
            bottom += times
        ax.set(title=title, ylabel="Mean time (ms)")
    axes[0].legend(loc="upper left", bbox_to_anchor=(1, 1))
    save(fig, out / "04-trace-breakdown.png")

def plot_redis_tail(rates, cells, out):
    fig, _ = plt.subplots(1, len(rates), figsize=(4 * len(rates), 4))
    for ax, rate in zip(fig.axes, rates):
        for i, (block, label) in enumerate(BLOCKS.items()):
            for run, trial in enumerate(cells.get((block, rate), [])):
                times = np.sort(trial["redis_ms"])
                x, first = np.unique(times, return_index=True)
                # calculate the percentage of requests with latency at or above each unique latency
                percent = 100 * (len(times) - first) / len(times)
                # draw the curve
                ax.step(x, percent, where="pre", color=f"C{i}", label=label if run == 0 else None)
        ax.set(title=f"{rate} RPS", xlabel="Redis fan-out (ms)", ylabel="At or above", yscale="log")
        ax.yaxis.set_major_formatter("{x:g}%")
    fig.axes[0].legend()
    save(fig, out / "05-redis-tail.png")

def plot_cpu(root, out):
    folder = root / "prometheus"
    rates = (root / "rates.txt").read_text().split()        # e.g. ['250', '300', '350', '400']
    runs = int((root / "trials-per-rate.txt").read_text())  # e.g. 3
    blocks = {"standalone": "Standalone", "ram-3": "3 masters", "ram-4": "4 masters"}

    # obtaining groups of configurations & RPS pairs excluding standalone except at 250 RPS
    groups = [(block, rate) for rate in rates for block in blocks
            if block != "standalone" or rate == "250"]

    fig, axes = plt.subplots(2, 1, figsize=(12, 6), sharex=True)
    x = np.arange(len(groups))
    width = 0.8 / runs
    for run in range(1, runs + 1):
        totals = np.full(len(groups), np.nan)
        busiest = np.full(len(groups), np.nan)
        for i, (block, rate) in enumerate(groups):
            path = folder / f"{block}-run-{run}-rate-{rate}.json"
            if not path.exists():
                continue
            pods = json.loads(path.read_text())["data"]["result"]
            cores = [float(pod["value"][1]) for pod in pods]    # obtaining the CPU usage in cores for each pod
            totals[i] = sum(cores)      # adding up the CPU usage across all pods
            busiest[i] = max(cores)     # recording the highest CPU usage among the pods

        # separate bar for each run
        positions = x + (run - (runs + 1) / 2) * width
        axes[0].bar(positions, totals, width, label=f"Run {run}")
        axes[1].bar(positions, busiest, width)

    axes[0].set(title="All active Redis masters combined", ylabel="Mean CPU (cores)")
    axes[0].legend(ncol=runs)
    axes[1].set(title="Busiest active Redis master", ylabel="Mean CPU (cores)")
    axes[1].set_xticks(x, [f"{blocks[block]}\n{rate} RPS" for block, rate in groups])
    save(fig, out / "06-cpu.png")

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path, default=ROOT / "results/sn-knee/jaeger-fanout-high-rps")
    root = parser.parse_args().results.resolve()
    rates, cells = load_trials(root)
    out = ROOT / "plots/sn-fanout" / root.name
    out.mkdir(parents=True, exist_ok=True)
    labels = [f"{rate} RPS\n{BLOCKS[block]}" for block, rate in cells]
    print_summary(cells)
    plot_http(rates, cells, out)
    plot_spans(labels, cells, out)
    plot_breakdown(labels, cells, out)
    plot_redis_tail(rates, cells, out)
    plot_cpu(root, out)

if __name__ == "__main__":
    main()
