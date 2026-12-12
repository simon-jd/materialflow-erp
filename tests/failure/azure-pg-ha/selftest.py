#!/usr/bin/env python3
"""Offline self-test of analyze.py, compare.py and loadgen.describe_failure on synthetic runs (no cloud).

Run A  Forced: app and psql outage over the same interval, outbox backlog forms, ambiguous client
       timeouts, activity log, Kafka consumer offsets.
Run B  Planned: psql outage starts 16 s after t0 while the app gap starts at 10 s (start offset), no
       outbox backlog, empty-body 500s, a transient Ready/Healthy between FailingOver and
       RecreatingStandby, an activity log that does not reach back to this failover.
Run C  Forced: psql never recovers inside the window (db_unreachable None) and 5 reservations released.
compare.py runs on B vs C, and on A vs B. Temporary files go to $TMPDIR and are removed afterwards.
"""
import csv
import datetime
import json
import os
import subprocess
import sys
import tempfile

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
import loadgen  # noqa: E402  (describe_failure only; main() is not run)

T0 = 1_000_000_000_000


def iso(ms):
    dt = datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}1234Z"


def write_jsonl(path, rows):
    with open(path, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


def make_run(d, *, typ, app_bad, db_bad, backlog, fail_status, fail_error, states, activity, unreserved=0,
             consumer_groups=None):
    """app_bad / db_bad: (from, to) offsets in ms from T0; db_bad to=None means never recovers."""
    os.makedirs(d)
    reqs, keys = [], []
    for i in range(0, 1800):  # 10/s for 180 s starting 60 s before the failover
        t = T0 - 60_000 + i * 100
        bad = T0 + app_bad[0] <= t < T0 + app_bad[1]
        r = {"i": i, "key": f"R-{i}", "t": t, "ms": 10_005 if bad and fail_status == 0 else 20,
             "s": fail_status if bad else 201, "e": fail_error if bad else "",
             "id": None if bad else f"id-{i}", "no": None if bad else f"SO-{i}"}
        reqs.append(r)
        if not bad or (fail_status == 0 and i % 50 == 0):  # some timed-out requests still committed (ambiguous)
            keys.append({"idempotency_key": r["key"], "status": "COMPLETED", "response_status": "201",
                         "resource_id": f"id-{i}", "order_number": f"SO-{i}"})
    write_jsonl(os.path.join(d, "requests.jsonl"), reqs)
    with open(os.path.join(d, "keys.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(keys[0]))
        w.writeheader()
        w.writerows(keys)
    write_jsonl(os.path.join(d, "replay.jsonl"),
                [dict(r, s=201, e="", id=f"id-{r['i']}", no=f"SO-{r['i']}") for r in reqs if r["s"] != 201])
    samples = []
    db_from = T0 + db_bad[0]
    db_to = float("inf") if db_bad[1] is None else T0 + db_bad[1]
    for s in range(-60, 120):
        t = T0 + s * 1000
        app_down = T0 + app_bad[0] <= t < T0 + app_bad[1]
        rec = {"t": t, "dns": "10.0.0.5" if t < T0 + 15_000 else "10.0.0.6",
               "core": {"h_active": 2, "h_idle": 8, "h_pending": 5 if app_down else 0,
                        "h_timeout_total": 3 if t >= T0 + app_bad[0] else 0},
               "relay": {}}
        if s % 2 == 0:  # psql probe every 2 s
            if db_from <= t < db_to:
                rec["db"] = {"err": "timeout"}
            else:
                pending = 40 if backlog and db_to <= t < db_to + 6000 else 2
                rec["db"] = {"pending": pending, "published": 1, "recovery": False,
                             "addr": "10.0.0.5" if t < T0 + 15_000 else "10.0.0.6"}
        samples.append(rec)
    write_jsonl(os.path.join(d, "samples.jsonl"), samples)
    write_jsonl(os.path.join(d, "server-states.jsonl"),
                [{"t": T0 + s * 1000, "server": {"state": st, "ha": ha}} for s, st, ha in states])
    write_jsonl(os.path.join(d, "failovers.jsonl"),
                [{"k": 1, "type": typ, "variant": "x", "wait_healthy_s": 0, "t_cmd_start": T0, "t_cmd_end": T0 + 40_000,
                  "rc": 0, "before": {"zone": "1"}, "after": {"zone": "2"}}])
    # az returns the newest events first
    events = [{"time": iso(T0 + ms), "op": f"Microsoft.X/{op}", "status": st, "sub": "", "caller": False}
              for ms, op, st in activity]
    json.dump(list(reversed(events)), open(os.path.join(d, "activity-log.json"), "w"))
    committed = len(keys)
    json.dump({"orders": committed, "orders_distinct_number": committed, "orders_without_idempotency_record": 0,
               "idempotency_by_status": {"COMPLETED": committed}, "idempotency_completed_shared_order": 0,
               "outbox_by_status": {"PUBLISHED": committed}, "outbox_published_all_topics": committed,
               "outbox_events_with_retries": 0, "inbox_rows": committed, "inbox_distinct": committed,
               "inbox_by_consumer": {"x": committed}, "reserved": committed - unreserved},
              open(os.path.join(d, "reconcile-final.json"), "w"))
    with open(os.path.join(d, "kafka-offsets.txt"), "w") as f:
        f.write(f"materialflow.domain-events.v1:0:{committed + 3}\n")
    with open(os.path.join(d, "kafka-window.env"), "w") as f:
        f.write(f"kafka_started_at=x\npublished_before_offsets={committed}\npublished_after_offsets={committed + 1}\n")
    if consumer_groups is not None:
        with open(os.path.join(d, "kafka-consumer-groups.txt"), "w") as f:
            f.write("\nGROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG CONSUMER-ID HOST CLIENT-ID\n")
            f.write(f"g1 materialflow.domain-events.v1 0 {committed + consumer_groups} {committed + 3} 0 - - -\n")
            f.write("g1 materialflow.domain-events.v1.DLQ 0 0 0 0 - - -\n")
    return committed


def analyse(d):
    subprocess.run([sys.executable, "-B", os.path.join(here, "analyze.py"), d, "--window-ms", "100000"], check=True,
                   stdout=subprocess.DEVNULL)
    s = json.load(open(os.path.join(d, "summary.json")))
    return s["failovers"][0], s["reconciliation"]


def compare(a, b, out):
    subprocess.run([sys.executable, "-B", os.path.join(here, "compare.py"), a, b, out], check=True,
                   stdout=subprocess.DEVNULL)
    return json.load(open(os.path.join(out, "compare.json")))


HEALTHY_AFTER_90 = [(s, "Ready" if s < 0 or s > 30 else "Updating", "Healthy" if s < 0 or s > 90 else "CreatingStandby")
                    for s in range(-10, 120, 5)]
# Ready/Healthy shows up for one poll at 60 s, between FailingOver and RecreatingStandby.
TRANSIENT = ([(s, "Ready", "Healthy") for s in (-10, -5)] + [(s, "Updating", "FailingOver") for s in range(0, 60, 5)]
             + [(60, "Ready", "Healthy")] + [(s, "Updating", "RecreatingStandby") for s in range(65, 100, 5)]
             + [(s, "Ready", "Healthy") for s in range(100, 120, 5)])

checks = {}
with tempfile.TemporaryDirectory(prefix="pgha-selftest-") as tmp:
    A, B, C = (os.path.join(tmp, n) for n in "ABC")
    committed_a = make_run(A, typ="Forced", app_bad=(2_000, 22_000), db_bad=(2_000, 22_000), backlog=True,
                           fail_status=0, fail_error="TimeoutError", states=HEALTHY_AFTER_90,
                           activity=[(1_000, "restart/action", "Started"), (1_100, "restart/action", "Accepted"),
                                     (14_000, "A/write", "Started"), (14_500, "A/write", "Succeeded"),
                                     (39_000, "restart/action", "Succeeded")],
                           consumer_groups=2)
    make_run(B, typ="Planned", app_bad=(10_000, 40_000), db_bad=(15_000, 35_000), backlog=False,
             fail_status=500, fail_error="empty-body", states=TRANSIENT,
             activity=[(70_000, "A/write", "Succeeded")])
    make_run(C, typ="Forced", app_bad=(2_000, 22_000), db_bad=(2_000, None), backlog=False,
             fail_status=500, fail_error="empty-body", states=HEALTHY_AFTER_90, activity=[], unreserved=5)

    fo, rc = analyse(A)
    checks.update({
        "A write gap 20.1 s": fo["write_gap_ms"] == 20_100,
        "A write gap ends 22.02 s": fo["write_gap_ends_at_ms"] == 22_020,
        "A fail window 20 s": fo["fail_window_ms"] == 20_000,
        "A failed 200": fo["failed"] == 200,
        "A dns moved at 15 s": fo["dns_change_ms"] == 15_000,
        "A psql down 20 s, ok at 22 s": (fo["db_unreachable_ms"], fo["db_first_error_ms"], fo["db_ok_ms"]) == (20_000, 2_000, 22_000),
        "A app after psql ok 20 ms": fo["app_after_db_ok_ms"] == 20,
        "A pool recovery 22 s, 0 after psql ok": (fo["pool_recovery_ms"], fo["pool_after_db_ok_ms"]) == (22_000, 0),
        "A backlog formed, drain 28 s": (fo["outbox_backlog_formed"], fo["outbox_drain_ms"]) == (True, 28_000),
        "A drain 6 s after psql ok": fo["outbox_drain_after_db_ok_ms"] == 6_000,
        "A ha healthy 95 s": fo["ha_healthy_ms"] == 95_000,
        "A activity times": (fo["activity_restart_found"], fo["activity_restart_started_ms"], fo["activity_dns_written_ms"],
                             fo["activity_restart_succeeded_ms"]) == (True, 1_000, 14_500, 39_000),
        "A ambiguous 4": rc["ambiguous_client_failed_but_committed"] == 4,
        "A ambiguous detail": [(a["failover"], a["reason"], a["ms"]) for a in rc["ambiguous_detail"]] == [(1, "client-timeout", 10_005)] * 4,
        "A per-failover counts": rc["failed_and_ambiguous_by_failover"] == {"1": {"failed": 200, "ambiguous": 4}},
        "A replay same 4": rc["ambiguous_replay_returned_same_order"] == 4,
        "A acked all matched": rc["acked_without_matching_order"] == 0,
        "A relay duplicates 3": rc["relay_duplicate_publishes"] == [2, 3],
        "A reserved = orders": (rc["unreserved_orders"], rc["reserved_equals_orders"]) == (0, True),
        "A consumer committed offsets and lag 1": (rc["kafka_committed_offsets_by_group"], rc["kafka_consumer_lag_by_group"])
                                                   == ({"g1": committed_a + 2}, {"g1": 1}),
    })
    fo, rc = analyse(B)
    checks.update({
        "B psql down 20 s from 16 s": (fo["db_first_error_ms"], fo["db_ok_ms"], fo["db_unreachable_ms"]) == (16_000, 36_000, 20_000),
        "B write gap 30.1 s ending 40.02 s": (fo["write_gap_ms"], fo["write_gap_ends_at_ms"]) == (30_100, 40_020),
        "B app after psql ok 4.02 s": fo["app_after_db_ok_ms"] == 4_020,
        "B no backlog: drain None": (fo["outbox_backlog_formed"], fo["outbox_drain_ms"], fo["outbox_drain_after_db_ok_ms"])
                                    == (False, None, None),
        "B empty-body 500 class": fo["errors"] == {"500:empty-body": 300},
        "B transient healthy kept apart": (fo["first_healthy_ms"], fo["ha_healthy_ms"]) == (60_000, 100_000),
        "B state sequence": [p for _, p in fo["server_state_sequence_s"]]
                            == ["Updating/FailingOver", "Ready/Healthy", "Updating/RecreatingStandby", "Ready/Healthy"],
        "B activity log too late": (fo["activity_restart_found"], fo["activity_dns_written_ms"]) == (False, None),
        "B no ambiguous for 500s": rc["ambiguous_client_failed_but_committed"] == 0,
        "B no consumer offsets file": rc["kafka_committed_offsets_by_group"] is None,
    })
    fo, rc = analyse(C)
    checks.update({
        "C psql never back: None": (fo["db_unreachable_ms"], fo["db_ok_ms"], fo["app_after_db_ok_ms"]) == (None, None, None),
        "C unreserved 5": (rc["unreserved_orders"], rc["reserved_equals_orders"]) == (5, False),
        "C empty activity log": fo["activity_restart_found"] is False,
    })
    cmp_bc = compare(B, C, os.path.join(tmp, "cmp-bc"))
    checks.update({
        "compare: start-offset run, end-aligned 4.02 s": cmp_bc["baseline"]["all"]["app_after_db_ok_ms"]["median"] == 4_020,
        "compare: start-offset run, legacy overhang 10.1 s": cmp_bc["baseline"]["all"]["overhang_ms"]["median"] == 10_100,
        "compare: None rows tolerated": (cmp_bc["tuned"]["all"]["overhang_ms"], cmp_bc["tuned"]["all"]["pool_overhang_ms"],
                                        cmp_bc["tuned"]["all"]["app_after_db_ok_ms"]) == (None, None, None),
        "compare: drain None when no backlog": cmp_bc["baseline"]["all"]["outbox_drain_ms"] is None,
        "compare: note from counts": "baseline 0 Forced + 1 Planned, tuned 1 Forced + 0 Planned" in cmp_bc["note"],
    })
    cmp_ab = compare(A, B, os.path.join(tmp, "cmp-ab"))
    checks["compare: per-type scope"] = (cmp_ab["baseline"]["Forced"]["app_after_db_ok_ms"]["n"] == 1
                                         and cmp_ab["baseline"]["Planned"]["app_after_db_ok_ms"] is None)

# loadgen: what a non-2xx response records
df = loadgen.describe_failure
checks.update({
    "loadgen empty body": df(500, None, b"") == {"e": "empty-body", "ct": "", "body": ""},
    "loadgen JSON error code": df(500, "application/json", b'{"errorCode":"DB_UNAVAILABLE"}')["e"] == "DB_UNAVAILABLE",
    "loadgen JSON without code": df(500, "application/json", b'{"status":500}')["e"] == "json-without-code",
    "loadgen text body kept, 200 bytes": (lambda r: (r["ct"], len(r["body"]), r["e"][:5]))(df(502, "text/html", b"<h1>x</h1>" * 40))
                                         == ("text/html", 200, "<h1>x"),
})

bad = [k for k, v in checks.items() if not v]
print("selftest:", f"FAIL ({len(bad)}/{len(checks)}): " + "; ".join(bad) if bad else f"PASS ({len(checks)} checks)")
sys.exit(1 if bad else 0)
