import random
from collections import defaultdict
from pathlib import Path

SOURCE = Path("~/DeathStar2Bench").expanduser() / 'socialNetwork'

def load_graph(graph_name, *, sample_authors=False):
    graph_dir = SOURCE / 'datasets/social-graph' / graph_name
    with (graph_dir / f'{graph_name}.nodes').open() as graph:
        num_users = int(graph.readline())

    neighbors = defaultdict(set)

    with (graph_dir / f'{graph_name}.edges').open() as graph:
        for line in graph:
            left, right = map(int, line.split())
            if left != right:
                neighbors[left].add(right)
                neighbors[right].add(left)

    print(f"Loaded {num_users} users")
    authors = range(num_users)
    if sample_authors:
        # filter users by follower count
        candidates = sorted(user for user, followers in neighbors.items()
                            if 501 <= len(followers) <= 1000)
        print(f"Found {len(candidates)} users with 501-1000 followers")

        # selecting 16 authors at random with a fixed seed for reproducibility
        authors = sorted(random.Random(1).sample(candidates, 16))
        average_author_degree = sum(len(neighbors[author]) for author in authors) / len(authors)
        print(f"Average degree of sampled authors: {average_author_degree}")

    # smaller id is put first
    edges = {(min(author, follower), max(author, follower))
             for author in authors for follower in neighbors.get(author, ())}

    # distinct authors and their neighbors
    users = sorted(set(authors) | {user for edge in edges for user in edge})

    # reunumbers the users
    ids = {user: index for index, user in enumerate(users)}

    return users, edges, ids


if __name__ == '__main__':
    print("ego-twitter graph:")
    users, edges, ids = load_graph('ego-twitter', sample_authors=True)
    print(f"Total users: {len(users)}")
    print(f"Total edges: {len(edges)}")
    print(f"Average degree of all returned users: {2 * len(edges) / len(users)}")

    print(f"Reed98 graph:")
    users, edges, ids = load_graph("socfb-Reed98")
    print(f"Total users: {len(users)}")
    print(f"Total edges: {len(edges)}")
    print(f"Average degree of all returned users: {2 * len(edges) / len(users)}")