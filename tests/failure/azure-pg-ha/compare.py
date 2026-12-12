#!/usr/bin/env python3
"""Baseline vs tuned comparison from two analysed run directories (summary.json from analyze.py).

Usage: compare.py BASELINE_DIR TUNED_DIR OUT_DIR   -> OUT_DIR/compare.json, OUT_DIR/compare.md
Besides the per-type medians it reports how long the application lagged behind the database:
  app_after_db_ok_ms   end of the write gap minus the first successful psql probe after the outage
                       (end-aligned, from analyze.py)
  pool_after_db_ok_ms  pool recovery minus that same psql time
The sampler's psql probe is a fresh read-only connection every 2 s (2 s connect timeout, 4 s cap),
so these values are only good to about +-2-4 s and may be negative.
overhang_ms (write gap - psql down) and pool_overhang_ms (pool recovery - psql down) are the older,
start-mixed definitions used for the 2026-11-25 drill: write gap and psql down start at different
points, and pool recovery is measured from the command start while psql down is measured from the
first failed probe. They are kept only to reproduce that write-up; use the end-aligned metrics.
Summaries written before analyze.py exported db_ok_ms give None for the end-aligned metrics.
"""
import json
import os
import statistics
import sys

METRICS = ["write_gap_ms", "db_unreachable_ms", "app_after_db_ok_ms", "pool_recovery_ms", "pool_after_db_ok_ms",
           "overhang_ms", "pool_overhang_ms", "failed", "outbox_drain_ms", "outbox_drain_after_db_ok_ms",
           "dns_change_ms", "activity_dns_written_ms", "ha_healthy_ms", "p99_after_ms"]


def minus(a, b):
    return None if a is None or b is None else a - b


def rows(d):
    s = json.load(open(os.path.join(d, "summary.json")))
    out = []
    for f in s["failovers"]:
        f = dict(f)
        f["overhang_ms"] = minus(f.get("write_gap_ms"), f.get("db_unreachable_ms"))
        f["pool_overhang_ms"] = minus(f.get("pool_recovery_ms"), f.get("db_unreachable_ms"))
        out.append(f)
    return out, s["reconciliation"]


def agg(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return {"n": len(vals), "median": statistics.median(vals), "min": min(vals), "max": max(vals)}


def compare(base_dir, tuned_dir):
    res = {}
    counts = []
    for name, d in (("baseline", base_dir), ("tuned", tuned_dir)):
        fos, rc = rows(d)
        res[name] = {"run": os.path.basename(os.path.normpath(d)), "reconciliation": rc}
        for scope in ("all", "Forced", "Planned"):
            sel = [f for f in fos if scope == "all" or f["type"] == scope]
            res[name][scope] = {m: agg([f.get(m) for f in sel]) for m in METRICS}
        res[name]["per_failover_app_after_db_ok_ms"] = [f.get("app_after_db_ok_ms") for f in fos]
        res[name]["per_failover_overhang_ms"] = [f["overhang_ms"] for f in fos]
        by_type = {t: sum(1 for f in fos if f["type"] == t) for t in ("Forced", "Planned")}
        counts.append(f'{name} {by_type["Forced"]} Forced + {by_type["Planned"]} Planned')
    res["note"] = ("lab drill; n = " + ", ".join(counts)
                   + "; medians with min/max, no significance test; a metric's n can be lower where it is None")
    return res


def markdown(res):
    def cell(a):
        return "–" if a is None else f'{a["median"]:.0f} ({a["min"]:.0f}–{a["max"]:.0f}, n={a["n"]})'

    lines = ["| metric (median, min–max, n) | scope | baseline | tuned |", "|---|---|---|---|"]
    for m in METRICS:
        for scope in ("all", "Forced", "Planned"):
            lines.append(f'| {m} | {scope} | {cell(res["baseline"][scope][m])} | {cell(res["tuned"][scope][m])} |')
    return "\n".join(lines) + "\n"


def main():
    base_dir, tuned_dir, out = sys.argv[1:4]
    res = compare(base_dir, tuned_dir)
    os.makedirs(out, exist_ok=True)
    json.dump(res, open(os.path.join(out, "compare.json"), "w"), indent=1)
    md = markdown(res)
    open(os.path.join(out, "compare.md"), "w").write(md)
    print(res["note"])
    print(md, end="")


if __name__ == "__main__":
    main()
