#!/usr/bin/env python3
"""Constant-rate order load (open model) for the PostgreSQL HA failover drill.

Every request POSTs one synthetic order with its own Idempotency-Key and is sent exactly once;
the scheduler never waits for responses, so a database stall shows up as latency and errors, not as
a lower offered rate. One JSON line per request:
  {"i", "key", "t" (send epoch ms), "ms" (latency), "s" (HTTP status, 0 = no response),
   "e" (error class or ""), "id" (order id), "no" (order number)}
Non-2xx responses also carry "ct" (Content-Type) and "body" (first 200 bytes of the body, decoded);
"e" is the error code from a JSON body, "empty-body" when the body is empty, otherwise the start of
the body. The 2026-11-25 drill ran before these fields existed: its 500s all have e="".

Usage: loadgen.py --base http://127.0.0.1:8080 --rate 10 --run-id R --material M --location L
                  --customer-prefix P --customers 50 --out requests.jsonl --stop-file STOP
"""
import argparse
import http.client
import json
import os
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

ORG = "11111111-1111-1111-1111-111111111111"
WAREHOUSE = "22222222-2222-2222-2222-222222222222"
HEADERS = {
    "Content-Type": "application/json",
    "X-Organization-Id": ORG,
    "X-Actor-Id": "66666666-6666-6666-6666-666666666601",
    "X-Roles": "SALES_ORDER_WRITE",
    "X-Warehouse-Scope": WAREHOUSE,
}


BODY_KEEP = 200


def describe_failure(status, content_type, data):
    """Fields recorded for a non-2xx response: error class, Content-Type and the start of the body."""
    body = data[:BODY_KEEP].decode("utf-8", "replace")
    if not data.strip():
        e = "empty-body"
    else:
        try:
            j = json.loads(data)
            e = str(j.get("errorCode") or j.get("code") or j.get("title") or j.get("error") or "json-without-code")[:80]
        except (ValueError, AttributeError):
            e = body[:80]
    return {"e": e, "ct": content_type or "", "body": body}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8080")
    ap.add_argument("--rate", type=float, default=10.0)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--material", required=True)
    ap.add_argument("--location", required=True)
    ap.add_argument("--customer-prefix", required=True)
    ap.add_argument("--customers", type=int, default=50)
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--stop-file", required=True)
    ap.add_argument("--start-index", type=int, default=0)
    ap.add_argument("--replay", help="requests.jsonl of an earlier run: resend its non-2xx requests once")
    args = ap.parse_args()

    url = urllib.parse.urlparse(args.base)
    lock = threading.Lock()
    out = open(args.out, "a", buffering=1)

    def one(i):
        key = f"{args.run_id}-{i}"
        customer = args.customer_prefix + str(i % args.customers).zfill(12)
        body = json.dumps({
            "customerId": customer,
            "allowPartialFulfillment": True,
            "lines": [{"materialId": args.material, "warehouseId": WAREHOUSE,
                       "locationId": args.location, "quantity": 1}],
        })
        t0 = time.time()
        rec = {"i": i, "key": key, "t": int(t0 * 1000), "s": 0, "e": "", "id": None, "no": None}
        try:
            conn = http.client.HTTPConnection(url.hostname, url.port, timeout=args.timeout)
            conn.request("POST", "/api/v1/orders", body, dict(HEADERS, **{"Idempotency-Key": key}))
            resp = conn.getresponse()
            data = resp.read()
            rec["s"] = resp.status
            if 200 <= resp.status < 300:
                try:
                    j = json.loads(data)
                    rec["id"], rec["no"] = j.get("id"), j.get("orderNumber")
                except ValueError:
                    rec["e"] = "bad-json"
            else:
                rec.update(describe_failure(resp.status, resp.getheader("Content-Type"), data))
            conn.close()
        except Exception as exc:  # timeouts, refused connections, resets
            rec["e"] = type(exc).__name__
        rec["ms"] = int((time.time() - t0) * 1000)
        with lock:
            out.write(json.dumps(rec) + "\n")

    if args.replay:
        # Resend every request that got no 2xx, once, with the same key and body: a 2xx/replayed answer
        # for a request the client saw fail means the order had been created (ambiguous outcome).
        failed = []
        with open(args.replay) as f:
            for line in f:
                r = json.loads(line)
                if not 200 <= r["s"] < 300:
                    failed.append(r["i"])
        for i in failed:
            one(i)
        out.close()
        return

    pool = ThreadPoolExecutor(max_workers=300)
    interval = 1.0 / args.rate
    start = time.monotonic()
    n = 0
    while not os.path.exists(args.stop_file):
        target = start + n * interval
        delay = target - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        pool.submit(one, args.start_index + n)
        n += 1
    pool.shutdown(wait=True)
    out.close()


if __name__ == "__main__":
    main()
