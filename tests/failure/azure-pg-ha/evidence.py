#!/usr/bin/env python3
"""Copy drill run directories into docs/evidence with addresses and cloud identifiers replaced.

Usage: evidence.py --out docs/evidence/azure-pg-ha-YYYYMMDD RUN_DIR [RUN_DIR ...]
Each run lands in OUT/<run name>/. Large JSONL/CSV files are gzipped.
Replaced everywhere (also inside the gzipped files):
  IPv4 addresses     -> <pg-ip-N> (database subnet 10.40.2.0/24), <lab-ip-N> (other 10.x), <ip-N>
  subscription id    -> <subscription-id>   (from AZ_TRIAL_SUB, plus any /subscriptions/<guid> path)
  tenant id          -> <tenant-id>         (AZ_TENANT_ID if set)
  e-mail addresses   -> <email>
The mapping itself is never written. After writing, the output tree is scanned again and the script
fails if any IPv4 address, identifier or e-mail address is left.
"""
import argparse
import gzip
import json
import os
import re
import shutil
import sys

KEEP = ["drill-params.txt", "drill.log", "versions.txt", "meta.env", "failovers.jsonl", "failovers.md",
        "summary.json", "server-before.json", "server-after.json", "activity-log.json", "kafka-offsets.txt",
        "kafka-window.env", "kafka-consumer-groups.txt", "loadgen.log", "sampler.log"]
KEEP_RE = [re.compile(r"reconcile-.*\.json$"), re.compile(r"failover-\d+-az\.err$")]
GZIP = ["requests.jsonl", "samples.jsonl", "replay.jsonl", "server-states.jsonl", "keys.csv", "keys-after-replay.csv"]

IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
SUBPATH = re.compile(r"(/subscriptions/)[0-9a-fA-F-]{36}")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Dotted quads that are package/runtime versions, not addresses (e.g. "16.15-0ubuntu0.24.04.1",
# 'openjdk version "25.0.1.1"').
VERSION_CTX = re.compile(r'(ubuntu|version "|version |build |\+)$', re.I)


def is_version(s, start):
    return bool(VERSION_CTX.search(s[max(0, start - 12):start]))


class Scrubber:
    def __init__(self):
        self.ips = {}
        self.counts = {}
        self.ids = {}
        for env, tag in (("AZ_TRIAL_SUB", "<subscription-id>"), ("AZ_TENANT_ID", "<tenant-id>")):
            v = os.environ.get(env, "").strip()
            if v:
                self.ids[v.lower()] = tag

    def _ip(self, m):
        ip = m.group(0)
        if is_version(m.string, m.start()):
            self.counts["version-like-kept"] = self.counts.get("version-like-kept", 0) + 1
            return ip
        if ip not in self.ips:
            if ip.startswith("10.40.2."):
                kind = "pg-ip"
            elif ip.startswith("10."):
                kind = "lab-ip"
            else:
                kind = "ip"
            n = 1 + sum(1 for v in self.ips.values() if v.startswith(f"<{kind}-"))
            self.ips[ip] = f"<{kind}-{n}>"
        self.counts["ipv4"] = self.counts.get("ipv4", 0) + 1
        return self.ips[ip]

    def text(self, s):
        for v, tag in self.ids.items():
            s, n = re.subn(re.escape(v), tag, s, flags=re.I)
            if n:
                self.counts[tag] = self.counts.get(tag, 0) + n
        s, n = SUBPATH.subn(r"\1<subscription-id>", s)
        if n:
            self.counts["subscription-path"] = self.counts.get("subscription-path", 0) + n
        s, n = EMAIL.subn("<email>", s)
        if n:
            self.counts["email"] = self.counts.get("email", 0) + n
        return IPV4.sub(self._ip, s)


def leaks(s, ids):
    found = []
    for m in IPV4.finditer(s):
        if not is_version(s, m.start()):
            found.append("ipv4:" + m.group(0).split(".")[0] + ".x.x.x")
            break
    for v in ids:
        if v in s.lower():
            found.append("identifier")
    if SUBPATH.search(s):
        found.append("subscription-path")
    if EMAIL.search(s):
        found.append("email")
    return found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("runs", nargs="+")
    a = ap.parse_args()
    sc = Scrubber()
    for run in a.runs:
        name = os.path.basename(os.path.normpath(run))
        dst = os.path.join(a.out, name)
        if os.path.exists(dst):
            shutil.rmtree(dst)
        os.makedirs(dst)
        for f in sorted(os.listdir(run)):
            src = os.path.join(run, f)
            if not os.path.isfile(src):
                continue
            if f in KEEP or any(r.search(f) for r in KEEP_RE):
                with open(src, encoding="utf-8", errors="replace") as fh:
                    data = sc.text(fh.read())
                with open(os.path.join(dst, f), "w") as fh:
                    fh.write(data)
            elif f.startswith("app-") and f.endswith(".log.gz"):  # container logs, already gzipped
                with gzip.open(src, "rt", encoding="utf-8", errors="replace") as fh:
                    data = sc.text(fh.read())
                with gzip.open(os.path.join(dst, f), "wt", compresslevel=9) as fh:
                    fh.write(data)
            elif f in GZIP:
                with open(src, encoding="utf-8", errors="replace") as fh:
                    data = sc.text(fh.read())
                with gzip.open(os.path.join(dst, f + ".gz"), "wt", compresslevel=9) as fh:
                    fh.write(data)
    # Verify the whole output tree, gzipped files included.
    bad = []
    for root, _, files in os.walk(a.out):
        for f in files:
            p = os.path.join(root, f)
            opener = gzip.open if f.endswith(".gz") else open
            with opener(p, "rt", encoding="utf-8", errors="replace") as fh:
                hit = leaks(fh.read(), sc.ids)
            if hit:
                bad.append((os.path.relpath(p, a.out), sorted(set(hit))))
    report = {"replacements": sc.counts, "distinct_ipv4_replaced": len(sc.ips),
              "placeholders": sorted(set(sc.ips.values())), "identifiers_checked": len(sc.ids),
              "leaks_after_scrub": bad}
    with open(os.path.join(a.out, "scrub-report.json"), "w") as fh:
        json.dump(report, fh, indent=1)
    print(json.dumps(report))
    sys.exit(1 if bad or not sc.ids else 0)


if __name__ == "__main__":
    main()
