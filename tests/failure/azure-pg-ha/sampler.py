#!/usr/bin/env python3
"""1-second sampler for the HA failover drill (runs on the lab VM next to the stack).

Per sample: epoch ms, the IP the PostgreSQL FQDN resolves to, Hikari pool gauges of erp-core and
event-relay (from /actuator/prometheus), and every 2nd second the outbox backlog and the
in-recovery flag of the server psql reaches (fresh connection, 2 s connect timeout).
Environment: PGHOST, PGPASSWORD, PGUSER, PGDATABASE (from .env.pgha). Args: --out FILE --stop-file FILE
"""
import argparse
import json
import os
import re
import socket
import subprocess
import time
import urllib.request

APPS = {"core": "http://127.0.0.1:8080/actuator/prometheus", "relay": "http://127.0.0.1:8084/actuator/prometheus"}
METRICS = ("hikaricp_connections_active", "hikaricp_connections_idle", "hikaricp_connections_pending",
           "hikaricp_connections_timeout_total", "hikaricp_connections")
SQL = ("SELECT json_build_object('pending', count(*) FILTER (WHERE status IN ('PENDING','CLAIMED','FAILED')),"
       " 'published', count(*) FILTER (WHERE status = 'PUBLISHED'), 'recovery', pg_is_in_recovery(),"
       " 'addr', inet_server_addr()::text) FROM outbox_events")


def scrape(url):
    try:
        text = urllib.request.urlopen(url, timeout=0.8).read().decode()
    except Exception as exc:
        return {"err": type(exc).__name__}
    vals = {}
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        m = re.match(r"^(\w+)\{[^}]*\}\s+([0-9.eE+-]+)$", line)
        if m and m.group(1) in METRICS:
            vals[m.group(1).replace("hikaricp_connections", "h")] = float(m.group(2))
    return vals


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--stop-file", required=True)
    args = ap.parse_args()
    host = os.environ["PGHOST"]
    out = open(args.out, "a", buffering=1)
    n = 0
    while not os.path.exists(args.stop_file):
        t0 = time.time()
        rec = {"t": int(t0 * 1000)}
        try:
            rec["dns"] = socket.getaddrinfo(host, 5432, proto=socket.IPPROTO_TCP)[0][4][0]
        except Exception as exc:
            rec["dns"] = "ERR:" + type(exc).__name__
        for name, url in APPS.items():
            rec[name] = scrape(url)
        if n % 2 == 0:
            try:
                p = subprocess.run(["psql", "-XAtq", "-c", SQL], capture_output=True, text=True, timeout=4,
                                   env=dict(os.environ, PGCONNECT_TIMEOUT="2", PGSSLMODE="require",
                                            PGAPPNAME="pgha-sampler"))
                rec["db"] = json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else {"err": p.stderr.strip()[-120:]}
            except Exception as exc:
                rec["db"] = {"err": type(exc).__name__}
        out.write(json.dumps(rec) + "\n")
        n += 1
        time.sleep(max(0.0, 1.0 - (time.time() - t0)))


if __name__ == "__main__":
    main()
