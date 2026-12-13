# Gateway overhead benchmark

The edge guard's objective is **p50 ≤ 5 ms and p99 ≤ 25 ms** of added latency. It
reports its own cost on every response in `X-Gateway-Overhead-Ms`.

| Date | Method | Machine | p50 | p95 | p99 |
|---|---|---|---|---|---|
| 2026-12-10 | In-process, 5,000 requests, counters read on every call | Windows 11 laptop, Python 3.12 | 0.78 ms | 1.51 ms | 2.53 ms |

The in-process figure excludes the network hop and a real Valkey round trip. The k6
end-to-end benchmark against the Compose stack measures those; it has not been run for
this release yet. How to run both: `bench/README.md`.
