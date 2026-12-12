# Azure PostgreSQL Flexible Server zone-redundant HA: failover drill, 2026-11-25

**Lab drill, small sample:** 10 failovers with the baseline client settings (5 forced, 5 planned) and
6 with the tuned settings (3 forced, 3 planned). The tables give medians with min–max. No significance
test was run, and the differences below are directional, not proven.

**Review corrections (2026-11-26):** a review of the harness against the raw data found that some
derived figures below compare quantities with different start points, or are not what their names
say. The recorded numbers are left as they were and are marked **superseded** where they are wrong;
the corrected figures are in [Known limitations and superseded results](#known-limitations-and-superseded-results).

## Setup

| item | value |
|---|---|
| database | Azure Database for PostgreSQL Flexible Server, `GP_Standard_D2ds_v4`, PostgreSQL 17.11, HA mode ZoneRedundant (zones 1 ⇄ 2), private access (VNet-injected, private DNS zone), region `centralus` |
| app host | one VM `Standard_D2as_v7` (Ubuntu 24.04, kernel 7.0.0-1020-azure) in the same VNet, Docker 29.1.3, Compose 2.40.3 |
| app stack | compose project `mf-pgha`: erp-core and event-relay (images built from this repository's working tree, OpenJDK 21.0.13.1; image IDs `89b879c57227` and `fe756e02392e`, the same in both runs), Apache Kafka 4.1.2 (single broker, no volume), Redis 8.2.1 |
| app VM install | Docker, Compose and the client tools were meant to come from cloud-init's `packages` module; at first boot that install failed and was redone by hand over ssh before any run (see Deviations) |
| operator | Azure CLI 2.93.0; psql client on the VM 16.15 |
| harness | `tests/failure/azure-pg-ha/` (drill.sh, vm.sh, loadgen.py, sampler.py, analyze.py, evidence.py, compare.py) |
| parameters | load 10 req/s (POST sales orders with idempotency keys), settle 120 s before each failover, recover 240 s after the az command returns, then wait until HA reports Healthy again; the series alternates Forced/Planned so each failover moves the primary back |

Exact versions are in each run's `versions.txt`, and the drill command line is in `drill-params.txt`.

**Code versions:**
- Both runs were driven by the harness at commit `ee30f39`.
- The tuned run's `finish` step used `vm.sh` from `99d6878`. That version was pushed mid-run and adds the Kafka-window bracket (see Deviations).
- Analysis, comparison and scrubbing ran at `fda2166`, where analyze.py is unchanged since `dd546fe`.
- The source commit of the two app images was not recorded: they were built from the working tree
  without a revision label, and `versions.txt` only lists the image IDs above. Later builds carry the
  `org.opencontainers.image.revision` label, and `vm.sh` prints it into `versions.txt`.
- The review recompute in `recompute-20261126/` ran analyze.py and compare.py at `1e6ad7d` on the
  unscrubbed run directories (`analyze.py RUN --out ...`); nothing in the run directories was rewritten.

**Client variants** (`baseline.env` and `tuned.env`; see ADR 0013):
- **baseline:**
  - repository defaults: Hikari connection-timeout 3 s, pool 20
  - pgJDBC connectTimeout 10 s, no socketTimeout, keepalive off
  - JVM DNS cache 30 s
- **tuned:**
  - pgJDBC `connectTimeout=5&loginTimeout=10&socketTimeout=15&tcpKeepAlive=true`
  - JVM DNS cache `sun.net.inetaddr.ttl=5` (negative TTL 1 s)
  - Hikari keepalive 30 s, max-lifetime 10 min, validation-timeout 2 s

## Metrics

| column | meaning |
|---|---|
| az cmd | wall time of `az postgres flexible-server restart --failover Forced\|Planned` |
| write gap | last successful write before the failover → first successful write after it (from the load generator, 10 req/s) |
| failed | requests with a non-2xx response or a client timeout (10 s) in that window |
| psql down | how long the sampler's psql read probe could not connect: a fresh connection running one `SELECT` every 2 s, 2 s connect timeout, 4 s cap. Its edges are only good to about ±2–4 s, and it does not test writes |
| DNS moved | time until the sampler's DNS lookup *on the VM* returned the new primary's address. This is the VM resolver's view, not the time Azure wrote the record; the record write is in the activity log (see Known limitations) |
| pool recovery | time from the az command start until the application's pool served again without Hikari timeouts |
| client overhang | write gap − psql down, as recorded. **Superseded:** the two intervals start at different points, so this mixes the start offset into the result; the end-aligned "app after psql ok" replaces it (see Known limitations) |
| HA healthy | time until Azure reported Ready/Healthy *after* the standby rebuild. Azure briefly reports Healthy right after the switch, before the standby is rebuilt; that first Healthy is ignored |

## Results per failover

Baseline (`base1125b/failovers.md`):

| # | type | write gap s | psql down s | overhang s | failed | pool recovery s | outbox drain s | HA healthy s |
|---|---|---|---|---|---|---|---|---|
| 1 | Forced | 71.6 | 43.6 | 28.0 | 676 | 79.8 | 50.8 | 382 |
| 2 | Planned | 34.4 | 24.4 | 10.0 | 306 | 48.8 | 70.8 | 382 |
| 3 | Forced | 36.2 | 33.4 | 2.8 | 328 | 46.8 | 47.8 | 401 |
| 4 | Planned | 72.4 | 45.8 | 26.6 | 690 | 88.5 | 67.8 | 428 |
| 5 | Forced | 40.7 | 36.2 | 4.5 | 428 | 68.5 | 47.8 | 394 |
| 6 | Planned | 70.7 | 32.0 | 38.7 | 671 | 80.6 | 45.0 | 373 |
| 7 | Forced | 41.0 | 35.6 | 5.4 | 376 | 53.8 | 47.6 | 368 |
| 8 | Planned | 62.7 | 41.2 | 21.5 | 593 | 71.7 | 56.4 | 380 |
| 9 | Forced | 31.1 | 27.1 | 4.0 | 274 | 44.1 | 49.1 | 370 |
| 10 | Planned | 62.9 | 35.5 | 27.4 | 592 | 70.5 | 49.5 | 388 |

Baseline outbox drain for #1, 4, 5, 6, 7, 8 and 10 is not a drain: no outbox backlog formed above the
pre-failover level in those failovers, and the value equals the first successful psql probe after the
outage, to the millisecond. See Known limitations.

Tuned (`tuned1125/failovers.md`):

| # | type | write gap s | psql down s | overhang s | failed | pool recovery s | outbox drain s | HA healthy s |
|---|---|---|---|---|---|---|---|---|
| 1 | Forced | 46.8 | 51.6 | −4.8 | 425 | 60.4 | 67.4 | 363 |
| 2 | Planned | 35.8 | 26.1 | 9.7 | 319 | 43.1 | 51.8 | 381 |
| 3 | Forced | 32.9 | 34.4 | −1.5 | 279 | 50.2 | 56.1 | 365 |
| 4 | Planned | 51.8 | 50.7 | 1.1 | 474 | 65.2 | 74.2 | 377 |
| 5 | Forced | 51.7 | 55.4 | −3.7 | 474 | 67.7 | 77.8 | 364 |
| 6 | Planned | 40.0 | 33.3 | 6.7 | 350 | 72.8 | 49.8 | 359 |

The full comparison (all metrics, overall and per type) is in `compare.md` and `compare.json`.

## Findings

1. **Most of the gap is the database being unreachable.**
   - The write gap ran 31–72 s in baseline and 33–52 s tuned.
   - The sampler's psql read probe could not connect for 24–55 s in both variants.
   - The tuned settings cannot remove that part. At this sample size the total write gap shows no clear difference: median 51.9 s baseline vs 43.4 s tuned.
2. **The tuned client removes most of the overhang the application adds.**
   - Client overhang, median (range): baseline 15.7 s (2.8–38.7), tuned −0.2 s (−4.8 to 9.7). **Superseded.**
   - Planned failovers: 26.6 s → 6.7 s. Forced: 4.5 s → −3.7 s. **Superseded.**
   - Pool overhang (pool recovery − psql down): 31.4 s → 15.2 s. **Superseded.**
   - End-aligned (how long the application stayed unable to write after psql could connect again), median (range): baseline 8.9 s (−0.1 to 33.3), tuned −4.4 s (−5.7 to −0.2); Planned 19.2 s → −3.7 s, Forced 3.9 s → −5.0 s. Pool recovery after psql ok: baseline 18.0 s (2.0–35.6), tuned −0.5 s (−1.0 to 28.8). The direction of the finding holds; the size differs from the superseded figures.
   - The likely mechanism is that, without socketTimeout and with a 30 s DNS cache, baseline connections stay stuck on the old primary.
3. **Neither variant lost or duplicated data.**
   - Every acknowledged order exists exactly once.
   - Order count = completed idempotency keys, and there are no duplicate order numbers.
   - Baseline had 8 ambiguous requests: the client saw a failure but the order had committed. All 8 were 10 s client timeouts (`TimeoutError`, 10005–10010 ms) in failover 5 (Forced), sent 52.7–55.9 s after the az command started: the client gave up, but the order was committed. Replaying them with the same key returned the same order in all 8 cases. Tuned had 0.
   - Outbox fully published, with 0 duplicate inbox rows. That count is 0 by construction: `consumer_inbox` has the primary key `(event_id, consumer_name)`.
   - The tuned run had one relay re-publish (Kafka end offset − published count = 1). It matches `outbox_events_with_retries = 1`. The inbox's primary key would reject a second row for that event; the run did not record whether the consumer actually received the duplicate. Later runs record the consumer group's committed offsets (`kafka-consumer-groups.txt`).
   - The baseline run had `outbox_events_with_retries = 2`, and its Kafka check is inconclusive (see Deviations), so a baseline re-publish is neither shown nor ruled out.
4. **Unchanged:**
   - Latency after recovery: p99 51–198 ms in baseline and 61–111 ms tuned (medians 74 and 80 ms).
   - HA standby rebuild: about 6–7 min.
   - The outbox drain was not faster with the tuned settings: median 61.8 s vs 49.3 s. **Superseded:** the baseline median is mostly psql reconnect time, not a drain (see Known limitations).
   - Failures are mostly HTTP 500, plus 23 (baseline) and 20 (tuned) client `TimeoutError`s at the 10 s client timeout. The load generator kept no error bodies (every 500 has an empty error class), so the cause is attributed from the sampler's Hikari counter: in each failover the connection-timeout count grew by about as many as there were 500s (baseline 274–676 timeouts for 274–690 500s, at most 18 apart; tuned at most 19 apart). Later runs keep the Content-Type and the first 200 bytes of every non-2xx body.

## Deviations and caveats

- **First baseline run aborted.** The first baseline run (`base1125`) is not included: its seed reused the customer codes of an earlier smoke test under `ON CONFLICT DO NOTHING`, so every order failed with 404. It was stopped; the seed and a steady-state guard were fixed in `ee30f39` and the baseline was rerun as `base1125b`. Its raw files are kept, unpublished, in `build/pgha/base1125-invalid-seed`.
- **Relay-duplicate artefact in the first analysis of `base1125b`.** That analysis reported 4321 relay duplicate publishes. The published count was taken from the final snapshot before the replay, and Kafka (no volume) loses its topic each time the stack restarts. `vm.sh finish` now brackets the Kafka end offset with the published count since the broker started, once the relay is idle (`kafka-window.env`, `99d6878`).
- **Baseline Kafka check done after the run, inconclusive.** `base1125b` ran before that fix, so its `kafka-window.env` was measured afterwards: 80328 published against end offset 80327 (−1). The published count uses a `published_at` cut-off on the database clock, the offset was read on the VM clock, and the relay was still publishing replay events at that time (`reconcile-after-replay.json` shows 500 pending). The error is a few events, so the check cannot show whether the baseline's 2 retried events were published twice.
- **Reservation expiry in the baseline.** Reservations expire after 2 h by default (`materialflow.reservation.ttl`), and the expiry job was on. The baseline ran long enough for it to release reservations from failover 10 on: orders − reserved was 0 at failover 9, 550 at failover 10, 600 at the final snapshot and 700 after the replay. Each release adds outbox events, which is why the baseline has 75400 outbox events for 74800 orders. The tuned run was unaffected (orders = reserved throughout). The drill stack now runs with `MATERIALFLOW_RESERVATION_EXPIRY_ENABLED=false`, and analyze.py flags reserved ≠ orders.
- **App VM packages installed by hand.** cloud-init's package install timed out at first boot (outbound apt), but cloud-init still wrote the ready marker. Docker 29.1.3, Compose 2.40.3 and the client tools were installed over ssh at about 21:55Z, before any run. cloud-init now retries and writes the marker only after a verified install.
- **Activity log truncated in the baseline.** `az monitor activity-log list` returns 50 events by default, newest first. The baseline's `activity-log.json` has exactly 50 events, from 22:44:44Z on, so failovers 1–4 are missing (6 restart Started events for 10 failovers). The tuned log has 47 events and is complete. drill.sh now asks for up to 1000 events and warns when the limit is reached.
- **Tuned finish cut short, tail redone.** The tuned run's `finish` step was cut short by SIGPIPE: `java -version | head -n 1` under `pipefail`, with the tuned variant printing a `Picked up JAVA_TOOL_OPTIONS` line first. All data on the VM was complete. `versions.txt` was rewritten with `vm.sh versions` (noted in the file), and the copy, activity log and server state were collected afterwards. Fixed in `fda2166`.
- **Container logs only for tuned.** `app-*.log.gz` exist only for the tuned run, because the baseline containers were recreated before their logs were saved.
- **Clock skew.** The VM clock ran 0.4–0.7 s ahead of the operator clock (`drill-params.txt`). Gaps are measured on one clock each, so only cross-clock offsets (az command vs client events) carry this error.
- **Scrubbing.** IP addresses are replaced by placeholders (`<pg-ip-N>` = database subnet, `<ip-N>` = other). Subscription and tenant ids are removed. `scrub-report.json` lists the counts and a re-scan with no leaks.
- **One host for everything.** One app VM in one zone; a real deployment would have app instances in several zones.

## Known limitations and superseded results

Found in the 2026-11-26 review. The recorded tables above, `compare.md`, `compare.json` and the per-run
`summary.json`/`failovers.md` are unchanged; the corrected figures come from `recompute-20261126/`
(analyze.py and compare.py at `1e6ad7d`, run on the same raw data).

- **Client overhang and pool overhang: superseded.** `overhang = write gap − psql down` adds the
  difference between two start points (the app's last commit before the gap vs. the first failed psql
  probe) to the end difference. That start offset was 5.4–13.4 s in the Planned failovers and 0.1–1.7 s
  in the Forced ones. `pool overhang = pool recovery − psql down` subtracts a duration measured from the
  az command start from one measured from the first failed probe, which came 7–22 s later. End-aligned
  replacements, measured from the first successful psql probe after the outage:

  | metric, median (range) | baseline | tuned |
  |---|---|---|
  | app after psql ok (end of write gap − psql ok), all | 8.9 s (−0.1 to 33.3) | −4.4 s (−5.7 to −0.2) |
  | app after psql ok, Planned | 19.2 s (−0.1 to 33.3) | −3.7 s (−5.3 to −0.2) |
  | app after psql ok, Forced | 3.9 s (1.7–26.8) | −5.0 s (−5.7 to −2.2) |
  | pool recovered after psql ok, all | 18.0 s (2.0–35.6) | −0.5 s (−1.0 to 28.8) |

  Per failover, app after psql ok: baseline 26.8, −0.1, 1.7, 19.2, 2.8, 33.3, 4.3, 13.4, 3.9, 19.4 s;
  tuned −5.7, −3.7, −2.2, −5.3, −5.0, −0.2 s. Negative values mean the application wrote again before
  the 2 s probe saw the database; the probe's resolution is about ±2–4 s.
- **Outbox drain comparison: superseded.** The drain metric starts counting after the last failed psql
  probe and stops at the first 3 samples at or below the pre-failover backlog. When no backlog forms,
  that is simply the first successful probe. In baseline failovers 1, 4, 5, 6, 7, 8 and 10 the backlog
  peak never rose above the pre-failover level, and the recorded drain equals the psql reconnect time
  to the millisecond (50760, 67788, 47828, 45004, 47603, 56360, 49530 ms). The tuned run built a backlog
  (peak 31–126) in every failover. Where a backlog formed, the drain after psql ok was 24.0, 5.1 and
  9.9 s in baseline #2, 3, 9 and 5.8–9.1 s (median 7.0 s) tuned. analyze.py now leaves the drain empty
  when no backlog formed.
- **psql probe.** It is a read-only probe (one `SELECT`) every 2 s, with a 2 s connect timeout and a
  4 s cap; earlier wording said 1 s, 5 s and "write".
- **DNS: VM resolver vs Azure record.** "DNS moved" is when the VM's resolver returned the new address
  (baseline 26.2–67.8 s, tuned 24.6–57.7 s after the az command started). The activity log shows the
  private DNS A record write succeeding 22.3–27.3 s after the command started in baseline failovers
  5–10 (1–4 are missing, see Deviations) and 20.8–32.5 s in the tuned ones. The activity-log times
  are on Azure's clock, which was not compared with the operator clock.
