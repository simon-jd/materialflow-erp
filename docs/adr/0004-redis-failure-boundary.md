# ADR 0004: Redis failure boundary

Status: accepted

Redis contains no authoritative inventory, credit, approval or finance data. The
Gateway fails sensitive writes closed with an explicit 503 if its shared limiter
cannot be reached. ERP Core remains correct and uses PostgreSQL idempotency even
when Redis is empty. Read degradation may be added behind a bounded local limiter;
it must never silently weaken protection for writes.

## Planned promotion

For writes the gateway checks the quota decision added to the response by the
internal RequestRateLimiter filter before proxying. Keep the default
X-RateLimit-Remaining header enabled. Missing, negative or ambiguous values
return 503. Do not add a filter that populates this response header from input.

The optional environment variable `MATERIALFLOW_GATEWAY_RATE_LIMIT_PEER` names
a second standalone Redis endpoint in the **same replication group**. Leave it
unset for a single endpoint, Sentinel or Redis Cluster. Both members must share
port, database, authentication and TLS settings. The operator must coordinate
promotion and fencing. The gateway never promotes a node or resolves split brain.

Only a typed READONLY rejection may redirect the debit script once. A timeout,
authentication failure, broken connection or quota denial cannot trigger this
redirect. The protected backend request runs at most once per gateway attempt.
See the [paired drain results](../../PERF_REPORT.md) for scope and residual errors.
