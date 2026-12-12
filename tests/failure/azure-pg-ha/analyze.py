#!/usr/bin/env python3
"""Analyse one drill run directory written by drill.sh (raw files stay next to the output).

Writes summary.json and failovers.md into the run directory (or --out). Definitions (all times in
ms; "from t0" means from the start of the az failover command, on the operator clock):
  write_gap      longest interval without a successful order commit (2xx completion time) in
                 [failover command start - 30 s, failover command start + observation window]
  fail_window    send time of the first non-2xx request to the send time of the first 2xx request
                 sent after the last non-2xx one (0 when no request failed)
  p50/p99        2xx latency; "before" = 60 s ending at the command start, "after" = 60 s starting
                 30 s after the fail window closed (or after the command returned, when nothing failed)
  pool_recovery  command start to the first of 10 consecutive erp-core samples with no pending
                 Hikari requests, no new connection timeouts and a successful scrape, after the last
                 anomalous sample (0 when no sample was anomalous)
  db_unreachable first failed sampler psql probe to the next successful one. The probe is a fresh
                 read-only connection (SELECT) every 2 s with a 2 s connect timeout and a 4 s cap,
                 so its edges are only good to about 2-4 s.
  db_first_error / db_ok   first failed probe / first successful probe after the last failed one, from t0
  app_after_db_ok    end of the write gap (first commit after it) minus db_ok: how long the
                 application stayed unable to write after psql could connect again (end-aligned;
                 replaces the old "overhang" = write_gap - db_unreachable, which also mixed in the
                 difference between the two start points)
  pool_after_db_ok   pool_recovery minus db_ok (both from t0)
  outbox_drain   command start until the outbox backlog is back at or below its pre-failover
                 maximum for 3 consecutive database samples, after the last failed database sample.
                 Only defined when a backlog formed (peak above the pre-failover maximum); without a
                 backlog the old definition just returned the first successful psql probe, so it is
                 None and outbox_backlog_formed is false.
  outbox_drain_after_db_ok   outbox_drain minus db_ok
  dns_change     command start to the first sampler lookup on the VM where the server FQDN resolved
                 to a new address (the VM resolver's view, not the time the record was written)
  ready/healthy  command start to the first server poll after it with state Ready / HA Healthy
  activity_*     from the Azure activity log (activity-log.json): restart Started/Succeeded and the
                 private DNS A record write Started/Succeeded, from t0 (Azure clock vs operator clock).
                 None when the log does not reach back to this failover (activity_restart_found false).
Usage: analyze.py RUN_DIR [--window-ms 240000] [--out DIR]
"""
import argparse
import collections
import csv
import datetime
import json
import os
import statistics

TOPIC = "materialflow.domain-events.v1"


def jl(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def pct(values, p):
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, max(0, int(round(p / 100.0 * len(v) + 0.5)) - 1))]


def ok(r):
    return 200 <= r["s"] < 300


def minus(a, b):
    return None if a is None or b is None else a - b


def iso_ms(s):
    """Epoch ms of an Azure timestamp such as 2026-11-26T00:22:29.9516526Z (7 fractional digits)."""
    s = s.rstrip("Z")
    main, _, frac = s.partition(".")
    dt = datetime.datetime.strptime(main, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp() * 1000) + int((frac + "000")[:3])


def load_activity(path):
    """Activity-log events as (epoch ms, op suffix, status), oldest first; None when the file is missing."""
    if not os.path.exists(path):
        return None
    try:
        raw = json.load(open(path))
    except ValueError:
        return None
    ev = []
    for x in raw:
        op = x.get("op") or ""
        ev.append((iso_ms(x["time"]), "/".join(op.split("/")[-2:]), x.get("status")))
    return sorted(ev)


def activity_times(events, t0, t_next):
    """Azure-side times of one failover, relative to t0. The restart Started event must lie in
    [t0 - 60 s, t_next); the other events are the first ones after it. az returns the newest events
    first and drops the oldest ones beyond --max-events, so a truncated log loses whole failovers
    from the start of the run: then the Started event is missing and everything is None."""
    keys = ("activity_restart_started_ms", "activity_restart_succeeded_ms",
            "activity_dns_write_started_ms", "activity_dns_written_ms")
    out = dict.fromkeys(keys)
    started = None
    if events is not None:
        started = next((t for t, op, st in events if op == "restart/action" and st == "Started"
                        and t0 - 60000 <= t < t_next), None)
    out["activity_restart_found"] = None if events is None else started is not None
    if started is None:
        return out

    def first(op_name, status):
        return next((t - t0 for t, op, st in events if op == op_name and st == status and started <= t < t_next), None)
    out.update(zip(keys, (started - t0, first("restart/action", "Succeeded"),
                          first("A/write", "Started"), first("A/write", "Succeeded"))))
    return out


def analyse_failover(fo, reqs, samples, states, window, t_next=float("inf"), activity=None):
    t0, t1 = fo["t_cmd_start"], fo["t_cmd_end"]
    lo, hi = t0 - 30000, t0 + window + (t1 - t0)
    win = [r for r in reqs if lo <= r["t"] <= hi]
    commits = sorted(r["t"] + r["ms"] for r in win if ok(r))
    gaps = [b - a for a, b in zip([lo] + commits, commits + [hi])]
    write_gap = max(gaps) if gaps else None
    gap_at = None
    if commits:
        pts = [lo] + commits
        idx = max(range(len(gaps)), key=gaps.__getitem__)
        gap_at = pts[idx] - t0
    fails = [r for r in win if not ok(r) and r["t"] >= t0 - 5000]
    errors = collections.Counter(f'{r["s"]}:{r["e"]}' if r["s"] else r["e"] for r in fails)
    if fails:
        first_fail = min(r["t"] for r in fails)
        last_fail = max(r["t"] for r in fails)
        nxt = [r["t"] for r in win if ok(r) and r["t"] > last_fail]
        recovered_at = min(nxt) if nxt else hi
        fail_window = recovered_at - first_fail
    else:
        first_fail, recovered_at, fail_window = None, t1, 0
    before = [r["ms"] for r in reqs if ok(r) and t0 - 60000 <= r["t"] < t0]
    after = [r["ms"] for r in reqs if ok(r) and recovered_at + 30000 <= r["t"] < recovered_at + 90000]

    s_win = [s for s in samples if t0 - 60000 <= s["t"] <= hi]
    core = [(s["t"], s.get("core", {})) for s in s_win if s["t"] >= t0]
    anomalous_until, prev_to = None, None
    base_to = next((c.get("h_timeout_total") for t, c in reversed([(s["t"], s.get("core", {})) for s in s_win if s["t"] < t0])
                    if "h_timeout_total" in c), None)
    prev_to = base_to
    for t, c in core:
        bad = "err" in c or c.get("h_pending", 0) > 0 or (prev_to is not None and c.get("h_timeout_total", prev_to) > prev_to)
        if "h_timeout_total" in c:
            prev_to = c["h_timeout_total"]
        if bad:
            anomalous_until = t
    pool_recovery = None
    if anomalous_until is None:
        pool_recovery = 0
    else:
        after_bad = [t for t, _ in core if t > anomalous_until]
        if len(after_bad) >= 10:
            pool_recovery = after_bad[0] - t0
    timeouts_added = None
    if base_to is not None and prev_to is not None:
        timeouts_added = prev_to - base_to

    db_pre = [s["db"] for s in s_win if s["t"] < t0 and "db" in s and "pending" in s["db"]]
    pre_max = max((d["pending"] for d in db_pre), default=0)
    db_post = [(s["t"], s["db"]) for s in s_win if s["t"] >= t0 and "db" in s]
    last_db_err = max((t for t, d in db_post if "err" in d), default=None)
    first_db_err = min((t for t, d in db_post if "err" in d), default=None)
    db_unreachable = db_ok = None
    if first_db_err is not None:
        okt = [t for t, d in db_post if "err" not in d and t > last_db_err]
        if okt:
            db_unreachable, db_ok = okt[0] - first_db_err, okt[0] - t0
    outbox_drain, run_ok, run_start, peak = None, 0, None, 0
    for t, d in db_post:
        if "err" in d:
            run_ok = 0
            continue
        peak = max(peak, d["pending"])
        if last_db_err is not None and t <= last_db_err:
            continue
        if d["pending"] <= pre_max:
            run_start = t if run_ok == 0 else run_start
            run_ok += 1
        else:
            run_ok = 0
        if run_ok == 3:
            outbox_drain = run_start - t0
            break
    backlog_formed = peak > pre_max
    if not backlog_formed:
        outbox_drain = None
    dns_before = next((s["dns"] for s in reversed(s_win) if s["t"] < t0), None)
    dns_change = next((s["t"] - t0 for s in s_win if s["t"] >= t0 and s["dns"] != dns_before
                       and not str(s["dns"]).startswith("ERR")), None)
    addr_change = None
    addr_before = next((s["db"].get("addr") for s in reversed(s_win) if s["t"] < t0 and "addr" in s.get("db", {})), None)
    for s in s_win:
        if s["t"] >= t0 and s.get("db", {}).get("addr") not in (None, addr_before):
            addr_change = s["t"] - t0
            break
    # Server states from this failover's command start up to the next failover's command start.
    st = [(x["t"], x["server"]) for x in states if t0 <= x["t"] < t_next and x["server"]]
    not_ready = [t for t, s in st if s.get("state") not in (None, "Ready")]
    ready = next((t - t0 for t, s in st if s.get("state") == "Ready" and (not not_ready or t > not_ready[0])), None)
    not_healthy = [t for t, s in st if s.get("ha") not in (None, "Healthy")]
    # Azure reports Ready/Healthy for a short time between FailingOver and RecreatingStandby, so
    # "first healthy" is kept only for reference; "HA healthy" is the first Ready/Healthy sample after
    # the last non-healthy sample of the window (standby rebuilt and nothing pending).
    first_healthy = next((t - t0 for t, s in st if s.get("ha") == "Healthy" and not_healthy and t > not_healthy[0]), None)
    healthy = None
    if not_healthy:
        healthy = next((t - t0 for t, s in st if t > not_healthy[-1] and s.get("ha") == "Healthy"
                        and s.get("state") == "Ready"), None)
    seen_states = []
    for t, s in st:
        pair = f'{s.get("state")}/{s.get("ha")}'
        if not seen_states or seen_states[-1][1] != pair:
            seen_states.append((round((t - t0) / 1000), pair))
    gap_end = None if gap_at is None else gap_at + write_gap
    row = {
        "k": fo["k"], "type": fo["type"], "variant": fo["variant"], "rc": fo["rc"],
        "az_command_ms": t1 - t0, "wait_healthy_before_s": fo["wait_healthy_s"],
        "zone_before": fo["before"].get("zone"), "zone_after": fo["after"].get("zone"),
        "write_gap_ms": write_gap, "write_gap_starts_at_ms": gap_at, "write_gap_ends_at_ms": gap_end,
        "requests_in_window": len(win), "failed": len(fails), "errors": dict(errors),
        "first_failure_ms": None if first_fail is None else first_fail - t0, "fail_window_ms": fail_window,
        "p50_before_ms": pct(before, 50), "p99_before_ms": pct(before, 99),
        "p50_after_ms": pct(after, 50), "p99_after_ms": pct(after, 99),
        "pool_recovery_ms": pool_recovery, "hikari_timeouts_added": timeouts_added,
        "outbox_backlog_pre_max": pre_max, "outbox_backlog_peak": peak, "outbox_backlog_formed": backlog_formed,
        "outbox_drain_ms": outbox_drain, "outbox_drain_after_db_ok_ms": minus(outbox_drain, db_ok),
        "db_unreachable_ms": db_unreachable, "db_first_error_ms": minus(first_db_err, t0), "db_ok_ms": db_ok,
        "app_after_db_ok_ms": minus(gap_end, db_ok), "pool_after_db_ok_ms": minus(pool_recovery, db_ok),
        "dns_change_ms": dns_change, "server_addr_change_ms": addr_change,
        "server_ready_ms": ready, "first_healthy_ms": first_healthy, "ha_healthy_ms": healthy,
        "server_state_sequence_s": seen_states,
    }
    row.update(activity_times(activity, t0, t_next))
    return row


def failover_of(t, fos):
    """k of the failover whose window (command start - 30 s .. next command start - 30 s) holds t."""
    k = None
    for fo in fos:
        if t >= fo["t_cmd_start"] - 30000:
            k = fo["k"]
    return k


def reason_class(r):
    if r["s"] >= 500:
        return "http-5xx"
    if r["s"]:
        return f"http-{r['s']}"
    if "timeout" in r["e"].lower():
        return "client-timeout"
    return "connection-error"


def committed_offsets(path):
    """Sum of committed (CURRENT-OFFSET) offsets per consumer group for TOPIC, from the output of
    kafka-consumer-groups.sh --describe --all-groups; None when the file is missing."""
    if not os.path.exists(path):
        return None
    out = {}
    for line in open(path):
        c = line.split()
        if len(c) >= 4 and c[1] == TOPIC and c[3].isdigit():
            out[c[0]] = out.get(c[0], 0) + int(c[3])
    return out


def reconcile(d, reqs, fos=()):
    keys = {}
    if os.path.exists(os.path.join(d, "keys.csv")):
        with open(os.path.join(d, "keys.csv")) as f:
            for row in csv.DictReader(f):
                keys[row["idempotency_key"]] = row
    acked = [r for r in reqs if ok(r)]
    acked_missing = [r["key"] for r in acked if keys.get(r["key"], {}).get("resource_id") != r["id"]]
    acked_number_mismatch = [r["key"] for r in acked if r["key"] in keys and keys[r["key"]]["order_number"] != r["no"]]
    failed = [r for r in reqs if not ok(r)]
    ambiguous = [r for r in failed if keys.get(r["key"], {}).get("status") == "COMPLETED"]
    ambiguous_keys = {r["key"] for r in ambiguous}
    t0_of = {fo["k"]: fo["t_cmd_start"] for fo in fos}
    ambiguous_detail = []
    for r in sorted(ambiguous, key=lambda r: r["t"]):
        k = failover_of(r["t"], fos)
        ambiguous_detail.append({"key": r["key"], "failover": k, "s": r["s"], "e": r["e"], "ms": r.get("ms"),
                                 "sent_after_t0_ms": None if k is None else r["t"] - t0_of[k],
                                 "reason": reason_class(r)})
    per_failover = {}
    for r in failed:
        k = failover_of(r["t"], fos)
        c = per_failover.setdefault(str(k), {"failed": 0, "ambiguous": 0})
        c["failed"] += 1
        c["ambiguous"] += r["key"] in ambiguous_keys
    replay = {r["key"]: r for r in jl(os.path.join(d, "replay.jsonl"))}
    replay_same = sum(1 for r in ambiguous if replay.get(r["key"], {}).get("id") == keys[r["key"]]["resource_id"])
    replay_new = sum(1 for r in failed if r["key"] not in ambiguous_keys and ok(replay.get(r["key"], {"s": 0})))
    # reconcile-final.json is written by vm.sh finish; an interim analysis (bin/mf-interim.sh) of a
    # run still in progress only has the latest per-failover snapshot, copied as reconcile-latest.json.
    source = "reconcile-final.json"
    if not os.path.exists(os.path.join(d, source)):
        source = "reconcile-latest.json"
    final = json.load(open(os.path.join(d, source)))
    offsets = None
    path = os.path.join(d, "kafka-offsets.txt")
    if os.path.exists(path):
        txt = open(path).read().split()
        offsets = sum(int(x.rsplit(":", 1)[1]) for x in txt if x.count(":") == 2)
    kw = {}
    path = os.path.join(d, "kafka-window.env")
    if os.path.exists(path):
        for line in open(path):
            k, _, v = line.strip().partition("=")
            if k.startswith("published_") and v.isdigit():
                kw[k] = int(v)
    committed = committed_offsets(os.path.join(d, "kafka-consumer-groups.txt"))
    run_completed = final["idempotency_by_status"].get("COMPLETED", 0)
    published = final["outbox_by_status"].get("PUBLISHED", 0)
    events = sum(final["outbox_by_status"].values())
    reserved = final.get("reserved")
    return {
        "reconcile_source": source,
        "requests": len(reqs), "acknowledged_2xx": len(acked), "client_failures": len(failed),
        "status_counts": dict(collections.Counter(str(r["s"]) for r in reqs)),
        "acked_without_matching_order": len(acked_missing), "acked_order_number_mismatch": len(acked_number_mismatch),
        "orders": final["orders"], "completed_idempotency_keys": run_completed,
        "orders_equal_completed_keys": final["orders"] == run_completed,
        "orders_without_idempotency_record": final["orders_without_idempotency_record"],
        "orders_shared_by_two_keys": final["idempotency_completed_shared_order"],
        "duplicate_order_numbers": final["orders"] - final["orders_distinct_number"],
        "ambiguous_client_failed_but_committed": len(ambiguous),
        "ambiguous_detail": ambiguous_detail,
        "ambiguous_by_reason": dict(collections.Counter(a["reason"] for a in ambiguous_detail)),
        "failed_and_ambiguous_by_failover": per_failover,
        "ambiguous_replay_returned_same_order": replay_same,
        "failed_without_order_created_on_replay": replay_new,
        # Every order reserves quantity 1, so reserved < orders means reservations were released
        # (for example by the reservation TTL expiry); each release adds outbox events.
        "reserved": reserved, "unreserved_orders": minus(final["orders"], reserved),
        "reserved_equals_orders": None if reserved is None else reserved == final["orders"],
        "outbox_events": events, "outbox_published": published, "outbox_by_status": final["outbox_by_status"],
        "outbox_fully_published": published == events,
        "outbox_events_with_retries": final["outbox_events_with_retries"],
        "kafka_end_offset": offsets,
        # Published count over the broker's lifetime, read just before and after the end offset
        # (kafka-window.env); the earlier final-snapshot count misses events published later (replay).
        "outbox_published_in_kafka_window": [kw.get("published_before_offsets"), kw.get("published_after_offsets")],
        "relay_duplicate_publishes": None if offsets is None or "published_after_offsets" not in kw
            else [offsets - kw["published_after_offsets"], offsets - kw["published_before_offsets"]],
        "inbox_rows": final["inbox_rows"],
        # consumer_inbox has PRIMARY KEY (event_id, consumer_name), so this is 0 by construction; it
        # cannot show that a duplicate delivery was deduplicated, only that the schema held.
        "inbox_duplicates": final["inbox_rows"] - final["inbox_distinct"],
        "inbox_by_consumer": final["inbox_by_consumer"],
        # Committed consumer offsets (kafka-consumer-groups.txt, vm.sh finish). Lag 0 with a relay
        # duplicate in the topic means the consumer read past the duplicate record. The topic also
        # holds events of other aggregates, so committed offsets are not comparable to inbox_rows.
        "kafka_committed_offsets_by_group": committed,
        "kafka_consumer_lag_by_group": None if committed is None or offsets is None
            else {g: offsets - c for g, c in committed.items()},
    }


def fmt(v):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.0f}"
    return str(v)


COLUMNS = [("k", "#"), ("type", "type"), ("zone_before", "zone→"), ("zone_after", "→zone"), ("az_command_ms", "az cmd ms"),
           ("write_gap_ms", "write gap ms"), ("fail_window_ms", "fail window ms"), ("failed", "failed"),
           ("errors", "error types"), ("p50_before_ms", "p50 pre"), ("p99_before_ms", "p99 pre"),
           ("p50_after_ms", "p50 post"), ("p99_after_ms", "p99 post"), ("pool_recovery_ms", "pool recovery ms"),
           ("hikari_timeouts_added", "hikari timeouts"), ("outbox_drain_ms", "outbox drain ms"),
           ("outbox_backlog_peak", "backlog peak"), ("db_unreachable_ms", "psql down ms"), ("db_ok_ms", "psql ok ms"),
           ("app_after_db_ok_ms", "app after psql ok ms"), ("dns_change_ms", "VM DNS answer moved ms"),
           ("activity_restart_started_ms", "Azure restart started ms"), ("activity_dns_written_ms", "Azure DNS record written ms"),
           ("ha_healthy_ms", "HA healthy ms")]


def write_table(rows, path):
    with open(path, "w") as f:
        f.write("| " + " | ".join(c[1] for c in COLUMNS) + " |\n|" + "---|" * len(COLUMNS) + "\n")
        for r in rows:
            vals = []
            for key, _ in COLUMNS:
                v = r.get(key)
                if key == "errors":
                    v = ", ".join(f"{k} ×{n}" for k, n in sorted(v.items(), key=lambda x: -x[1])) or "none"
                vals.append(fmt(v))
            f.write("| " + " | ".join(vals) + " |\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--window-ms", type=int, default=240000)
    ap.add_argument("--out", help="write summary.json and failovers.md here instead of RUN_DIR")
    a = ap.parse_args()
    d = a.run_dir
    out = a.out or d
    os.makedirs(out, exist_ok=True)
    reqs = jl(os.path.join(d, "requests.jsonl"))
    samples = jl(os.path.join(d, "samples.jsonl"))
    states = jl(os.path.join(d, "server-states.jsonl"))
    fos = jl(os.path.join(d, "failovers.jsonl"))
    activity = load_activity(os.path.join(d, "activity-log.json"))
    nexts = [f["t_cmd_start"] for f in fos[1:]] + [float("inf")]
    rows = [analyse_failover(fo, reqs, samples, states, a.window_ms, tn, activity) for fo, tn in zip(fos, nexts)]
    snaps = {}
    for fo in fos:
        p = os.path.join(d, f'reconcile-f{fo["k"]}.json')
        if os.path.exists(p) and os.path.getsize(p):
            snaps[fo["k"]] = json.load(open(p))
    for r in rows:
        s = snaps.get(r["k"], {})
        r["snapshot_outbox_not_published"] = sum(v for k, v in s.get("outbox_by_status", {}).items() if k != "PUBLISHED") if s else None
        r["snapshot_orders_eq_completed_keys"] = (s.get("orders") == s.get("idempotency_by_status", {}).get("COMPLETED")) if s else None
        r["snapshot_unreserved_orders"] = minus(s.get("orders"), s.get("reserved")) if s else None
    summary = {"failovers": rows, "reconciliation": reconcile(d, reqs, fos)}
    if activity is not None:
        summary["activity_log_events"] = len(activity)
        summary["activity_log_first_event_ms"] = activity[0][0] if activity else None
    for typ in ("Forced", "Planned"):
        sel = [r for r in rows if r["type"] == typ]
        if sel:
            agg = {}
            for key in ("write_gap_ms", "fail_window_ms", "failed", "pool_recovery_ms", "outbox_drain_ms",
                        "app_after_db_ok_ms", "pool_after_db_ok_ms", "az_command_ms", "p99_after_ms"):
                vals = [r[key] for r in sel if r[key] is not None]
                agg[key] = {"n": len(vals), "min": min(vals, default=None), "median": statistics.median(vals) if vals else None,
                            "max": max(vals, default=None)}
            summary[f"aggregate_{typ.lower()}"] = agg
    json.dump(summary, open(os.path.join(out, "summary.json"), "w"), indent=2)
    write_table(rows, os.path.join(out, "failovers.md"))
    rc = {k: v for k, v in summary["reconciliation"].items() if k != "ambiguous_detail"}
    print(json.dumps({"failovers": len(rows), "reconciliation": rc}, indent=1))


if __name__ == "__main__":
    main()
