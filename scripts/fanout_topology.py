import json
from pathlib import Path
import re
import sys


def active_master_ips(nodes):
    """Loops through redis-cli CLUSTER NODES output"""
    active = set()
    for line in nodes.strip().splitlines():
        _, address, flags, _, _, _, _, state, *slots = line.split()
        if state == "connected" and "master" in flags.split(",") and slots:
            # extract the IP address
            active.add(address.split("@")[0].rsplit(":", 1)[0])
    return active


def read_servers(pods, count):
    container = "home-timeline-redis" if count == 1 else "redis"
    servers = {}
    for pod in pods:
        name = pod["metadata"]["name"]
        if count > 1 and not re.fullmatch(r"redis-cluster-\d+", name):
            continue  # The bootstrap job shares the cluster label.
        spec = pod["spec"]
        redis = next(c for c in spec["containers"] if c["name"] == container)
        for resource in (spec, redis):
            if "cpu" in resource.get("resources", {}).get("limits", {}):
                # make sure no CPU limit is set
                sys.exit(f"CPU limit on {name}")
        servers[pod["status"]["podIP"]] = (name, spec["nodeName"])

    expected = 1 if count == 1 else 2 * (count + 1)
    if len(servers) != expected:
        sys.exit(f"Expected {expected} Redis servers")
    return servers


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    count = int(sys.argv[2])
    servers = read_servers(json.load(sys.stdin)["items"], count)
    active = set(servers) if count == 1 else active_master_ips(sys.argv[3])
    if len(active) != count or not active.issubset(servers):
        sys.exit(f"Expected {count} active Redis masters in the selected pods")

    with (folder / "servers.txt").open("w") as output:
        for name, _ in servers.values():
            print(name, file=output)
    with (folder / "masters.tsv").open("w") as output:
        for name, worker in sorted(servers[ip] for ip in active):
            print(name, worker, sep="\t", file=output)
