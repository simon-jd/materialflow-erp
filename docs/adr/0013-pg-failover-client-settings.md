# ADR 0013: Client settings for managed PostgreSQL HA failover

Date: 2026-11-25. Status: accepted (lab-verified, small sample). Evidence:
[failover drill](../evidence/azure-pg-ha-20261125-drill/README.md).

## Context

ADR 0012 runs MaterialFlow against Azure Database for PostgreSQL Flexible Server. With zone-redundant
HA, a failover moves the primary to the standby zone and points the private DNS name at the new
primary. During the switch, the database could not be reached by a read probe (a fresh psql
connection every 2 s) for about 25–55 s. The repository's client defaults made this worse:
- pgJDBC has no `socketTimeout` and TCP keepalive is off, so a statement on the dead primary can hang.
- The JVM caches DNS answers for 30 s.
- Hikari only notices a broken connection when it is used.

A drill on 2026-11-25 measured 16 failovers (10 baseline, 6 tuned):
- Baseline: after the read probe could connect again, the application stayed unable to write for a median 8.9 s (−0.1 to 33.3 s).
- Tuned: the application wrote again a median 4.4 s before the probe saw the database (−5.7 to −0.2 s; the 2 s probe is only good to about ±2–4 s).
- Pool recovery after the probe's first success: median 18.0 s baseline, −0.5 s tuned.
- These end-aligned figures (review of 2026-11-26) replace the first write-up's "overhang" (15.7 s → −0.2 s) and "pool recovery overhang halved", which mixed different start points; see the evidence README, Known limitations. The direction is the same.
- No variant lost or duplicated an acknowledged order.

## Decision

Deployments against managed PostgreSQL with HA use these client settings (`tests/failure/azure-pg-ha/tuned.env`):

- **pgJDBC:** `connectTimeout=5&loginTimeout=10&socketTimeout=15&tcpKeepAlive=true`.
  - socketTimeout must stay above the longest legitimate statement. The drill's p99 was below 200 ms, but batch jobs were not measured.
- **JVM DNS cache:** `-Dsun.net.inetaddr.ttl=5 -Dsun.net.inetaddr.negative.ttl=1`.
- **Hikari:** `keepalive-time 30 s`, `max-lifetime 10 min`, `validation-timeout 2 s`. connection-timeout stays at 3 s.

The idempotency keys, outbox and inbox stay as they are: the drill confirmed they keep the data correct
through a failover. Callers must retry with the same key on 5xx or timeout. The 8 ambiguous baseline
requests (client failure, order committed) all returned the original order on retry.

## Consequences

- **What these settings cannot fix:** the database outage itself (25–55 s in which the read probe could not connect; the write gap was 31–72 s) remains, and so do the HTTP 500s during it. Shortening it would need a different topology, not client settings.
- **Fewer failures, not zero:** expect fewer failed requests after the primary is back, but still several hundred at 10 req/s per failover.
- **socketTimeout cancels long statements:** any long-running statement (reports, migrations) must use its own connection settings, or it will be cancelled at 15 s.
- **Outbox drain not compared:** the first write-up said the tuned settings did not shorten it (median 62 s vs 49 s). That comparison is superseded: in 7 of the 10 baseline failovers no backlog formed, and the recorded "drain" was the psql reconnect time. Where a backlog formed, it drained 5–24 s after psql came back in baseline (n = 3) and 6–9 s in tuned (n = 6).
- **Small evidence base:** 5 and 3 failovers per type, no significance test. Repeat the drill before using the numbers as a service-level target.
