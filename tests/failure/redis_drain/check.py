"""Recompute the drain report from portable rows with only the Python standard library."""

import argparse
import json
import math
import statistics as st
from collections import Counter
from pathlib import Path

REVISIONS = {
    "base": "3f2d90259d81d44f4dbade1ccfa8795e7e16ed01",
    "guard": "a1ffa5a97eaa96e0d76033abac961c8ab6c7ccda",
    "candidate": "fa77585d11c002c0d9ce327ddc2044a33067342c",
}


def require(value, message):
    if not value:
        raise ValueError(message)


def quantiles(values):
    times = sorted(values)
    require(all(math.isfinite(t) and t > 0 for t in times), "invalid durations")
    return {
        str(q): times[math.ceil(len(times) * q / 100) - 1] for q in (50, 95, 99, 99.9)
    }


def assess(rows):
    require(
        [r[0] for r in rows] == list(range(375)), "missing, reordered or repeated ID"
    )
    require(all(abs(r[0] / 15 - r[1]) < 0.2 for r in rows), "arrival drift")
    require(all(r[2] in (201, 503, 429) for r in rows), "unexpected HTTP status")
    require(all(r[2] == 201 for r in rows[:30] + rows[-30:]), "unhealthy start or end")
    codes = Counter(str(r[2]) for r in rows)
    missed = sum(1 for r in rows if r[2] == 201 and (r[4] is None or r[4] < 0))
    return dict(
        codes=dict(codes),
        confirmed=codes["201"] - missed,
        unconfirmed=missed,
        latency_ms=quantiles(r[3] for r in rows),
    )


def summary(data):
    require(
        data["revisions"] == REVISIONS and set(data["runs"]) == set(REVISIONS),
        "revision drift",
    )
    f = data["faults"]
    require(f["offline"] == {"503": 30}, "disconnected limiter accepted writes")
    require(
        set(f["burst"]) == {"201", "429"}
        and sum(f["burst"].values()) == 400
        and min(f["burst"].values()) > 0,
        "quota enforcement",
    )
    output = {}
    for name, items in data["runs"].items():
        require(len(items) == 6, "incomplete matrix")
        codes = Counter()
        confirmed = []
        unconfirmed = []
        times = []
        for run in items:
            obs = assess(run["rows"])
            require(obs == run["summary"], "summary mismatch")
            require(name == "base" or obs["unconfirmed"] == 0, "unconfirmed delivery")
            times.extend(r[3] for r in run["rows"])
            confirmed.append(obs["confirmed"])
            unconfirmed.append(obs["unconfirmed"])
            codes.update(obs["codes"])
            events = [
                run["events_s"][x]
                for x in ("failover", "promoted", "routed", "drain_start", "drain_end")
            ]
            require(
                events == sorted(events) and 4 <= events[0] < events[-1] < 25,
                "invalid handoff timeline",
            )
            commands = run["pre_handoff_calls"]
            require(
                commands["evalsha"] > 0
                and commands["get"]
                == commands["evalsha"] * (3 if name == "base" else 2),
                "unexpected Redis commands",
            )
        misses = [375 - x for x in confirmed]
        output[name] = dict(
            codes=dict(codes),
            confirmed=sum(confirmed),
            unconfirmed=sum(unconfirmed),
            missed=misses,
            miss_sd=st.stdev(misses),
            confirmed_per_second=sum(confirmed) / 150,
            latency_ms=quantiles(times),
            median_cpu_s=st.median(r["cpu_s"] for r in items),
            max_end_memory_mib=max(r["memory_after"] for r in items) / 2**20,
        )
    for start in ("base", "guard"):
        a, b = output[start]["missed"], output["candidate"]["missed"]
        wins = sum(x > y for x, y in zip(a, b, strict=True))
        n = sum(x != y for x, y in zip(a, b, strict=True))
        p = 2 * sum(math.comb(n, k) for k in range(min(wins, n - wins) + 1)) / 2**n
        output[start + "_vs_candidate"] = {
            "reduction_pct": 100 * (1 - sum(b) / sum(a)) if sum(a) else None,
            "wins": wins,
            "sign_p": min(1, p),
        }
    return output


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("results", type=Path)
    print(
        json.dumps(
            summary(json.loads(p.parse_args().results.read_text())),
            indent=2,
            allow_nan=False,
        )
    )
