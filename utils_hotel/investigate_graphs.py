"""Inspect the source graphs and share the demo's author selection with the initializer."""
import os
import random
from collections import defaultdict
from pathlib import Path

SOURCE = Path(os.environ.get("SN_SOURCE_ROOT", "~/DeathStar2Bench")).expanduser() / "socialNetwork"


def read_neighbors(path):
    neighbors = defaultdict(set)
    with path.open() as graph:
        for line in graph:
            left, right = map(int, line.split())
            if left != right:
                neighbors[left].add(right)
                neighbors[right].add(left)
    return neighbors


def select_authors(neighbors):
    """Use a stable ordering and fixed seed to reproduce the original 16 authors."""
    candidates = sorted(user for user, followers in neighbors.items()
                        if 501 <= len(followers) <= 1000)
    return sorted(random.Random(1).sample(candidates, 16))


def subgraph(neighbors, authors):
    # The initializer creates both directions, so include each pair only once.
    edges = {(min(author, follower), max(author, follower))
             for author in authors for follower in neighbors.get(author, ())}
    users = sorted(set(authors) | {user for edge in edges for user in edge})
    ids = {user: index for index, user in enumerate(users)}
    return users, edges, ids


def load_graph(graph_name, *, sample_authors=False):
    graph_dir = SOURCE / "datasets/social-graph" / graph_name
    with (graph_dir / f"{graph_name}.nodes").open() as nodes:
        num_users = int(nodes.readline())
    neighbors = read_neighbors(graph_dir / f"{graph_name}.edges")
    authors = select_authors(neighbors) if sample_authors else range(num_users)
    if sample_authors:
        average = sum(len(neighbors[user]) for user in authors) / len(authors)
        print(f"Mean followers per sampled author: {average}")
    return subgraph(neighbors, authors)


if __name__ == "__main__":
    for label, graph, sample in [("ego-twitter", "ego-twitter", True), ("Reed98", "socfb-Reed98", False), ("ego-twitter-full", "ego-twitter", False)]:
        print(f"{label} graph:")
        users, edges, ids = load_graph(graph, sample_authors=sample)
        print(f"Total users: {len(users)}")
        print(f"Total edges: {len(edges)}")
        print(f"Average degree of all returned users: {2 * len(edges) / len(users)}")
