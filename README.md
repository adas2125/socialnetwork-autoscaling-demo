# SocialNetwork and HotelReservation experiments

- [Autoscaling demos](docs/autoscaling.md) — Scale MongoDB with Mambo in both applications and Redis with FoxTrot in SocialNetwork.
- [Original SocialNetwork deployment](docs/socialnetwork-autoscaling-original.md) — Review the original setup and autoscaling commands.
- [Standalone load test](docs/socialnetwork-knee-experiment.md) — Find where compose-post latency rises sharply with standalone Redis and MongoDB.
- [Jaeger tracing](docs/socialnetwork-jaeger-experiment.md) — Identify which service calls slow down as the request rate increases.
- [Redis fan-out](docs/socialnetwork-jaeger-redis-fanout.md) — Compare compose-post p99 latency and home-timeline writes with three versus four Redis masters.

## Prerequisites

Run `git submodule update --init --recursive` from the repository root. 

- **Autoscaling demos** use Prometheus, FoxTrot for Redis, Mambo for MongoDB, and an available StorageClass . Prometheus stack includes Node Exporter. Skip the separate Node Exporter install in the original guide.
- **Standalone load test and Jaeger tracing** read cluster and worker settings from `~/.config/socialnetwork-demo/hosts.env`. See the [environment variables](docs/socialnetwork-jaeger-redis-fanout.md#1-install-the-tools-and-set-up-the-terminals) for examples.
- **Both Jaeger guides** require access to `DeathStar2Bench` at commit `f74cba8a4105`. Check it out at `~/DeathStar2Bench` so the local source links work.
