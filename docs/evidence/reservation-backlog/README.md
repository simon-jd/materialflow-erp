# Reservation expiry with a blocked queue

In a local PostgreSQL 17.11 replay, one invalid order aborted three consecutive
batches of the old scheduler. The current scheduler cleared **13,306 expired
reservations on 6,653 healthy orders in 272 batches** while 14 invalid orders
remained visible for retry. Both schedulers needed 267 batches without them.

## Controlled-clock results

The batch limit is 25 **orders**. Each order has two inventory reservations
on different balances. The success column gives orders/reservations per poll
and the number of polls with that result. Age is the peak seconds past expiry
of the oldest healthy reservation just before a poll. Retries exclude the first
failure of each order.

| Fixture and scheduler | Healthy successes per poll × polls | Polls to drain | Healthy reservations left | Peak age (s) | Failures / retries | New balance errors / duplicate effects |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| [14 invalid, before](backlog-before.json) | 0/0 × 3 | Blocked through poll 3 | 13,306 | 3,660 | 3 / 2 | 0 / 0 |
| [14 invalid, after](backlog-after.json) | 11/22 × 9, 25/50 × 262, 4/8 × 1 | 272 | 0 | 11,065 | 126 / 112 | 0 / 0 |
| [Clean, before](control-before.json) | 25/50 × 266, 3/6 × 1 | 267 | 0 | 10,915 | 0 / 0 | 0 / 0 |
| [Clean, after](control-after.json) | 25/50 × 266, 3/6 × 1 | 267 | 0 | 10,915 | 0 / 0 | 0 / 0 |

The blocked run ends at poll 3, so its age covers a shorter window. All rows
were already due in PostgreSQL. The controlled clock starts one hour after the
oldest healthy expiry and advances 30 seconds per poll for backoff and age.
These are simulated polling cycles. No wall-clock drain time is inferred.

## Why the queue moved

The [fixture](../../../apps/erp-core/src/test/resources/backlog/seed.sql)
reproduces the [missing-credit failure](../azure-2026-11-24-cloud-tests/README.md)
in a fresh Flyway schema. The same seed restores each pair. The first 14 orders
share a separate customer with no credit held. Each failed release rolls back
its inventory changes in the real Spring transaction. The
[earlier scheduler](../../../apps/erp-core/src/test/java/com/materialflow/erp/reservation/LegacyExpiryScheduler.java)
comes from a standalone source copy, renamed and excluded from component scanning.
Its first exception exits the loop. The same order heads the next poll.

The [current scheduler](../../../apps/erp-core/src/main/java/com/materialflow/erp/reservation/ReservationExpiryScheduler.java)
catches each failure, requests extra candidates for orders waiting in backoff
and retries after 1, 2, 4, 8, 16 and then 30 minutes. Each invalid order failed
on polls 1, 3, 7, 15, 31, 63, 123, 183 and 243. The failure counter and
quarantine gauge tracked all 14. Retry state is local to the process, capped
at 1,000 orders and lost on restart. The underlying orders remain in the database.

[Reconciliation](../../../apps/erp-core/src/test/resources/backlog/reconcile.sql)
found 13,306 inventory releases, 6,653 credit releases and one audit row and
outbox event per expired order. Inventory matched open quantities and its
ledger. Credit matched its ledger. The 14 invalid orders still lacked their
original $28 in credit holds and retained 28 active inventory reservations.
No invalid order committed a partial release. The test checks duplicate
inventory releases by order and balance, and credit releases, events and
audits by order.

## Reproduce

Run `tests/performance/run-reservation-backlog.sh NEW_DIRECTORY` from the
repository root with Linux, Docker, OpenSSL, Java 21 and Maven 3.9. The
[opt-in test](../../../apps/erp-core/src/test/java/com/materialflow/erp/reservation/ReservationBacklogIT.java)
uses a disposable local database. Each JSON records every poll and the final
SQL checks. The small fixture contains 40 healthy orders. See its
[before](small-before.json) and [after](small-after.json) records and the
[old](small-control-before.json) and [new](small-control-after.json) clean controls.

A second small run used a Spring task scheduler with the actual 30-second
fixed delay read from each expiry method. Across three real polls the
[earlier version](real-before.json) released 0, 0 and 0 healthy orders. The
[current version](real-after.json) released 11, 25 and 4. All 14 invalid
orders failed on polls one and three and waited on poll two. This checks
retry behavior locally. The cloud deployment was not exercised.
