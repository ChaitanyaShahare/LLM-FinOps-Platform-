# Gateway overhead benchmark

The edge guard's service objective is **p50 ≤ 5 ms and p99 ≤ 25 ms** of added latency.
The guard reports its own cost on every response in `X-Gateway-Overhead-Ms`: the time
from receiving the request to forwarding it upstream (key lookup, policy checks, the
budget check against Valkey, and preparing the usage event).

There are two measurements.

## 1. In-process (runs anywhere, no Docker)

```
python bench/overhead_inprocess.py 5000
```

Drives the guard through ASGI against a stub upstream, reading budget counters on
every call (no cache). It isolates the guard's code from the network.

| Date | Machine | Requests | Guard overhead p50 | p95 | p99 |
|---|---|---|---|---|---|
| 2026-12-10 | Windows 11, AMD64, Python 3.12.10 (developer laptop) | 5,000 | 0.78 ms | 1.51 ms | 2.53 ms |

Raw output: [`results/inprocess-2026-12-10-windows.json`](results/inprocess-2026-12-10-windows.json).
The Valkey stand-in is in memory, so a real Valkey round trip (typically 0.2–0.5 ms on a
local network, cached for `SPEND_CACHE_SECONDS`) comes on top.

## 2. End to end with k6 against the Compose stack

```
docker compose -f docker-compose.yml -f bench/docker-compose.bench.yml up -d --build
k6 run bench/k6-gateway-overhead.js
k6 run -e RATE=300 -e DURATION=5m bench/k6-gateway-overhead.js
```

The overlay replaces Bifrost with `bench/mock_upstream.py`, which answers at once, and
gives the guard a benchmark credential (`vk-bench-key`). The script calls the mock
directly and through the guard at the same rate; the difference is the latency the
guard adds including its network hop. Thresholds fail the run if the SLO is missed.
Results are written to `build/bench/k6-result.json`; add them to the table below
with the hardware used.

| Date | Hardware | Rate | Guard overhead p50 / p99 | Added latency p50 / p99 |
|---|---|---|---|---|
| _not yet run_ | | | | |

Not covered by either: Bifrost's own overhead (published by the Bifrost project) and
provider latency.
