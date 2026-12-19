# Redis handoff under gateway write traffic

19 December 2026 · 18 planned node drains · 6,750 authenticated requests

**During six paired drains, switching an explicitly rejected rate-limit operation to the other member reduced 503s from 200 to 36 (82%) compared with the strict single-endpoint control.** The original gateway had only 37 visible errors but forwarded another 170 POSTs without a confirmed limiter decision. The final gateway forwarded 2,214 requests with confirmed quota, rejected 36 and forwarded none without confirmation.

## Evidence and scope

Every trial issued 375 unique POSTs at 15/s over 25 seconds. One operator-controlled Redis FAILOVER preceded a Service switch and a Kubernetes node drain. Each row below pools six trials. The service validated a signed JWT and debited the shared Redis token bucket. A recording HTTP backend checked the exact multiset of successful request IDs, including duplicates. A confirmed request required a 201, a nonnegative remaining quota returned by the limiter and exactly one delivery. The test measures gateway behavior. It makes no claim about ERP database commits, unplanned loss of a primary or AKS availability.

| Per configuration | Original | Strict check | Strict check + peer |
| --- | ---: | ---: | ---: |
| Confirmed / 2,250 | 2,043 | 2,050 | 2,214 |
| Confirmed share | 90.80% | 91.11% | 98.40% |
| HTTP 201 with unconfirmed quota | 170 | 0 | 0 |
| HTTP 503 | 37 | 200 | 36 |
| Confirmed requests/s | 13.62 | 13.67 | 14.76 |
| P50 / P95, ms | 13.49 / 20.94 | 12.79 / 20.32 | 13.26 / 20.34 |
| P99 / P99.9, ms | 257.73 / 576.35 | 511.68 / 589.85 | 257.53 / 263.68 |
| Gateway CPU s per trial, median | 7.20 | 7.35 | 7.23 |
| Maximum end-of-window cgroup memory, MiB | 313.8 | 309.4 | 318.8 |
| Unconfirmed or rejected, per-trial SD | 5.47 | 5.85 | 4.47 |

The paired count of misses fell from 24/40/35/36/35/37 to 1/7/11/0/9/8, down 82.6% overall. The strict control rejected 24/37/28/36/38/37. The final version improved all six blocks against each control (unadjusted two-sided exact paired sign p = 0.03125). P99.9 is the third slowest request in each arm. The latency samples include failures and run from sending to reading a response. CPU and memory readings bracket the load and drain. Memory is sampled at the boundaries, not continuously.

## Why the first success count was misleading

In the original configuration the preflight GET could succeed against a newly demoted Redis member. The actual rate-limit script requires a writable primary. The gateway library reports remaining quota of −1 on its fallback. **170 of 207 misses (82.1%)** were such responses. An initial independent three-drain profile also found 79 unconfirmed deliveries in 1,125 attempts. Counting only HTTP errors hid this failure.

1. Require the internal limiter response before routing sensitive writes. An empty, ambiguous, malformed or negative decision fails closed. Zero is a valid last token. A real quota denial remains a 429. Removing the preliminary probe also eliminated one GET per request. Before promotion, Redis recorded 1,080 GETs for 360 EVALSHA calls in the original, 722 for 361 in the strict control and 720 for 360 in the final version. Two GETs are internal to the original token script.
2. During a planned promotion only, allow one attempt on the peer if Redis explicitly refuses the script as read-only. Keep the original script, key names, token costs and actor resolution. Remember the responding endpoint for later requests. Connections that fail with an ambiguous outcome never trigger an application retry. The gateway never replays a business POST.
3. The peer path imposes a 250 ms budget on the limiter operation. The original GET had a 250 ms limit followed by the separate limiter. The strict control uses the Redis client's 500 ms timeout. All 36 remaining rejections took 245–300 ms during promotion. Waiting longer could absorb more pauses at the cost of a worse tail. The extra Redis connection and a correctly provisioned replica are the other costs.

A separate 400-request burst returned 147 confirmed responses and 253 quota denials. With both members offline, all 30 writes returned 503 and the recorder saw none. The test also checks 401 responses, replicated marker continuity, promotion, complete request IDs, arrival drift under 200 ms, and healthy start/end windows. Unit tests cover lost connections, timeouts, two read-only members, role reversal and a caller-supplied quota header.

## Reproduce

| Arm | Git revision |
| --- | --- |
| Original | `3f2d90259d81d44f4dbade1ccfa8795e7e16ed01` |
| Strict check | `a1ffa5a97eaa96e0d76033abac961c8ab6c7ccda` |
| Strict check + peer | `fa77585d11c002c0d9ce327ddc2044a33067342c` |
| Three-arm harness | `ec197b1cced4a4f8cfaf390fe9126dc862e1ec96` |

[Raw observations](docs/evidence/redis-drain/results.json) · [Summary](docs/evidence/redis-drain/summary.json) · [Operational boundary](docs/adr/0004-redis-failure-boundary.md)

Use a full checkout, Docker, Linux, kind 0.33.0, kubectl 1.37.2, Maven 3.9.16, JDK 21 and Python with PyJWT 2.10.1 and cryptography 46.0.5. The run used an i9-13900K on Ubuntu 26.04.1, Linux 7.0.0-48-generic, Temurin 21.0.13 build JDK and Temurin 21.0.13.1 runtime with `-XX:ActiveProcessorCount=2 -Xmx512m`. Cache the four Docker images listed in the raw hardware record locally. Use a new output directory.

~~~bash
python3 tests/failure/redis_drain/drill.py --candidate fa77585d11c002c0d9ce327ddc2044a33067342c --out /tmp/mf-drains && python3 tests/failure/redis_drain/check.py /tmp/mf-drains/results.json
~~~

Each run creates its own kind cluster with one control plane and two workers, then removes it. All kubectl calls name that private context. The gateway, client and peer run on the surviving worker. The primary starts on the drain target. Both Redis members use AOF with synchronous fsync in temporary pods. The replicated marker is a handoff check, not a crash recovery proof. Control and candidate order reverse every block. A transport readiness probe precedes warmup. Twenty-five warmup and 25 cooldown requests stay outside the window. An early pilot stopped when the client Service was not ready and was excluded in full. No measured POST is retried. Test keys are generated in memory for each cluster.

The bundled observations can also be checked offline with `python3 tests/failure/redis_drain/check.py docs/evidence/redis-drain/results.json`.

The full Maven reactor passed 99 tests, Checkstyle and SpotBugs. The four performance tests, 36 existing fault tests and six drain-evidence tests also passed. Use `mvn -B -ntp verify`, `mvn -B -ntp -Pquality -DskipTests verify` and `python3 -m unittest discover -s tests/failure/redis_drain` for the corresponding build and evidence checks.
