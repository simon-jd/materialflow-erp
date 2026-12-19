"""Fixed-rate load from inside the private cluster. No retries or request shedding."""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BODY = json.dumps(
    {
        "customerId": "33333333-3333-3333-3333-333333333333",
        "allowPartialFulfillment": True,
        "lines": [
            {
                "materialId": "55555555-5555-5555-5555-555555555555",
                "warehouseId": "22222222-2222-2222-2222-222222222222",
                "locationId": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1",
                "quantity": 0.001,
            }
        ],
    }
).encode()


def send(prefix, i, start, authorized=True):
    key = f"{prefix}:{i}"
    headers = {
        "Idempotency-Key": key,
        "Content-Type": "application/json",
        "X-Request-Id": key,
        "X-Organization-Id": "11111111-1111-1111-1111-111111111111",
    }
    if authorized:
        headers["Authorization"] = "Bearer " + os.environ["DRILL_TOKEN"]
    req = urllib.request.Request("http://gateway:8081/api/v1/orders", BODY, headers)
    t = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=4) as r:
            code = r.status
            if json.load(r)["id"] != key:
                raise ValueError("response mismatch")
            remaining = r.headers.get("X-RateLimit-Remaining")
    except urllib.error.HTTPError as e:
        code, remaining = e.code, e.headers.get("X-RateLimit-Remaining")
        if (
            code == 503
            and json.load(e)["error_code"] != "SHARED_RATE_LIMITER_UNAVAILABLE"
        ):
            raise ValueError("unexpected 503") from e
    return [
        i,
        t - start,
        code,
        (time.monotonic() - t) * 1000,
        int(remaining) if remaining else None,
    ]


def main(prefix, n, rate):
    with ThreadPoolExecutor(24) as pool:
        start = time.monotonic()
        pending = []
        for i in range(n):
            time.sleep(max(0, start + i / rate - time.monotonic()))
            pending.append(pool.submit(send, prefix, i, start, prefix != "no-auth"))
        rows = [f.result() for f in pending]
    with urllib.request.urlopen("http://localhost:8080/seen", timeout=3) as r:
        seen = json.load(r)
    actual = [x for x in seen if x.startswith(prefix + ":")]
    expected = [f"{prefix}:{r[0]}" for r in rows if r[2] == 201]
    if sorted(actual) != sorted(expected):
        raise ValueError("missing, extra or duplicate downstream deliveries")
    print(json.dumps(rows))


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))
