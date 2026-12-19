#!/usr/bin/env python3
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils_hotel.investigate_graphs import read_neighbors, select_authors, subgraph

GRAPH = "ego-twitter-fanout"


def prepare_graph(source, results, seed):
    """Keep the author IDs for wrk2 and write the remapped graph in the temporary seed directory."""
    # loads the original Twitter graph
    neighbors = read_neighbors(source / "datasets/social-graph/ego-twitter/ego-twitter.edges")
    
    # randomly selects 16 authors w/ 501-1K followers
    authors = select_authors(neighbors)

    # extracts the authors and their neighbors
    users, edges, ids = subgraph(neighbors, authors)

    # remapped author ID, second column is follower count
    (results / "authors.tsv").write_text(
        "".join(f"{ids[user]}\t{len(neighbors[user])}\n" for user in authors))
    
    # create temporary dataset
    dataset = seed / "datasets/social-graph" / GRAPH
    dataset.mkdir(parents=True)
    (dataset / f"{GRAPH}.nodes").write_text(f"{len(users)}\n")  # total number of users
    (dataset / f"{GRAPH}.edges").write_text(
        "".join(f"{ids[left]} {ids[right]}\n" for left, right in sorted(edges)))    # remapped edges


def main():
    source = Path(os.environ["SN_SOURCE_ROOT"]).resolve() / "socialNetwork"
    results = Path(os.environ["SN_RESULTS"])
    with TemporaryDirectory() as seed:
        prepare_graph(source, results, Path(seed))
        command = [sys.executable, source / "scripts/init_social_graph.py",
                   f"--graph={GRAPH}", "--ip=127.0.0.1", "--port=18082", "--limit=50"]
        result = subprocess.run(command, cwd=seed, check=True, stdout=subprocess.PIPE, text=True)
        for line in result.stdout.splitlines():
            if line.startswith("Failed:"):
                sys.exit(line)


if __name__ == "__main__":
    main()
