"""Paired node drains on a disposable, private three-node kind cluster."""

import argparse
import contextlib
import json
import math
import os
import platform
import secrets
import subprocess as sp
import tempfile
import time
from collections import Counter
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = "3f2d90259d81d44f4dbade1ccfa8795e7e16ed01"
REDIS = "redis:7.4-alpine"
PYTHON = "python:3.12.13-slim"
JRE = "eclipse-temurin:21-jre"
NODE = "kindest/node:v1.34.0"
CLUSTER = "mf-drill-" + secrets.token_hex(5)
VICTIM = CLUSTER + "-worker"
PASS = secrets.token_hex(24)
RATE = 15
COUNT = 375


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def shell(*args, stdin=None, cwd=None, timeout=180):
    return sp.run(
        args,
        cwd=cwd,
        input=stdin,
        text=True,
        stdout=sp.PIPE,
        check=True,
        timeout=timeout,
    ).stdout.strip()


def k(*args, **kwargs):
    return shell("kubectl", "--context", "kind-" + CLUSTER, *args, **kwargs)


def apply(obj):
    k("apply", "-f", "-", stdin=json.dumps(obj))


def service(name, target, port):
    apply(
        dict(
            apiVersion="v1",
            kind="Service",
            metadata=dict(name=name),
            spec=dict(selector={"app": target}, ports=[{"port": port}]),
        )
    )


def deploy(name, image, port, args=None, env=None, victim=False):
    container = dict(
        name="app",
        image=image,
        imagePullPolicy="Never",
        env=[dict(name=x, value=y) for x, y in (env or {}).items()],
        readinessProbe=dict(
            tcpSocket={"port": port}, periodSeconds=1, timeoutSeconds=1
        ),
    )
    if args:
        container["command"] = args
    pod = dict(
        containers=[container],
        terminationGracePeriodSeconds=4,
        automountServiceAccountToken=False,
    )
    if victim:
        match = dict(key="kubernetes.io/hostname", operator="In", values=[VICTIM])
        prefer = dict(weight=100, preference=dict(matchExpressions=[match]))
        pod["affinity"] = dict(
            nodeAffinity=dict(preferredDuringSchedulingIgnoredDuringExecution=[prefer])
        )
    else:
        pod["nodeSelector"] = {"kubernetes.io/hostname": VICTIM + "2"}
    label = {"app": name}
    apply(
        dict(
            apiVersion="apps/v1",
            kind="Deployment",
            metadata=dict(name=name),
            spec=dict(
                replicas=1,
                selector=dict(matchLabels=label),
                template=dict(metadata=dict(labels=label), spec=pod),
            ),
        )
    )
    k("rollout", "status", "deploy/" + name, "--timeout=100s")


def redis(app, *args):
    return k("exec", "deploy/" + app, "--", "redis-cli", "--raw", *args)


def pod_field(app, path):
    return k(
        "get", "pods", "-l", "app=" + app, "-o", "jsonpath={.items[0]." + path + "}"
    )


def wait_for(fn, message, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if fn():
            return
        time.sleep(0.15)
    raise RuntimeError(message)


def setup_backend():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    public.update(kid="fixture", alg="RS256", use="sig")
    now = int(time.time())
    token = jwt.encode(
        dict(sub="load-user", iss="http://echo:8080", iat=now, exp=now + 3600),
        private,
        algorithm="RS256",
        headers={"kid": "fixture"},
    )
    service("echo", "echo", 8080)
    service("gateway", "gateway", 8081)
    deploy(
        "echo",
        PYTHON,
        8080,
        ["python", "-c", (HERE / "backend.py").read_text()],
        {"PUBLIC_KEYS": json.dumps({"keys": [public]}), "DRILL_TOKEN": token},
    )


def gateway(image):
    deploy(
        "gateway",
        image,
        8081,
        env={
            "SPRING_DATA_REDIS_PASSWORD": PASS,
            "REDIS_HOST": "redis",
            "MATERIALFLOW_GATEWAY_RATE_LIMIT_PEER": "redis-peer",
            "ERP_CORE_URI": "http://echo:8080",
            "SERVER_PORT": "8081",
            "JAVA_TOOL_OPTIONS": "-XX:ActiveProcessorCount=2 -Xmx512m",
            "MATERIALFLOW_SECURITY_ENABLED": "true",
            "OIDC_ISSUER_URI": "http://echo:8080",
            "OIDC_JWK_SET_URI": "http://echo:8080/keys",
        },
    )


def command(prefix, count, rate=RATE):
    return [
        "exec",
        "deploy/echo",
        "--",
        "python",
        "-c",
        (HERE / "load.py").read_text(),
        prefix,
        str(count),
        str(rate),
    ]


def load(prefix, count, rate=RATE):
    return json.loads(k(*command(prefix, count, rate)))


def start_pair(prefix):
    k("uncordon", VICTIM)
    k(
        "delete",
        "deployment",
        "primary",
        "secondary",
        "--ignore-not-found",
        "--wait=true",
        "--timeout=60s",
    )
    service("redis", "primary", 6379)
    service("redis-peer", "secondary", 6379)
    opts = [
        "redis-server",
        "--appendonly",
        "yes",
        "--appendfsync",
        "always",
        "--repl-diskless-sync-delay",
        "0",
        "--requirepass",
        PASS,
        "--masterauth",
        PASS,
    ]
    k("cordon", VICTIM + "2")
    try:
        deploy("primary", REDIS, 6379, opts, {"REDISCLI_AUTH": PASS}, victim=True)
    finally:
        k("uncordon", VICTIM + "2")
    check(pod_field("primary", "spec.nodeName") == VICTIM, "wrong drain target")
    ip = pod_field("primary", "status.podIP")
    deploy(
        "secondary",
        REDIS,
        6379,
        opts + ["--replicaof", ip, "6379"],
        {"REDISCLI_AUTH": PASS},
    )
    check(redis("primary", "SET", "verify", prefix) == "OK", "sentinel write")
    wait_for(lambda: redis("secondary", "GET", "verify") == prefix, "replication lag")


def stats():
    raw = k(
        "exec",
        "deploy/gateway",
        "--",
        "sh",
        "-c",
        "cat /sys/fs/cgroup/cpu.stat; echo memory $(cat /sys/fs/cgroup/memory.current)",
    )
    return {k: int(v) for k, v in (s.split() for s in raw.splitlines())}


def run(image, prefix):
    k(
        "delete",
        "deployment",
        "gateway",
        "--ignore-not-found",
        "--wait=true",
        "--timeout=60s",
    )
    start_pair(prefix)
    gateway(image)
    # A Ready pod is not proof that the client's Service routes to it yet.
    # This TCP-only probe runs outside the load, never retry a benchmark POST.
    k(
        "exec",
        "deploy/echo",
        "--",
        "python",
        "-c",
        """
import socket, time
deadline = time.monotonic() + 15
while True:
    try:
        with socket.create_connection(("gateway",8081),timeout=1):
            break
    except OSError:
        if time.monotonic() > deadline:
            raise
        time.sleep(0.2)
""",
    )
    check(load("no-auth", 1)[0][2] == 401, "authentication was not enforced")
    warm = load(prefix + "-warm", 25)
    check(
        all(r[2] == 201 and r[4] is not None and r[4] >= 0 for r in warm),
        "warmup failed",
    )
    check(redis("primary", "CONFIG", "RESETSTAT") == "OK", "stats reset")
    start_stats = stats()
    events = {}
    begin = time.monotonic()

    def mark(label):
        events[label] = time.monotonic() - begin

    with sp.Popen(
        ["kubectl", "--context", "kind-" + CLUSTER, *command(prefix, COUNT)],
        text=True,
        stdout=sp.PIPE,
    ) as proc:
        time.sleep(4)
        info = redis("primary", "INFO", "commandstats")
        addr = pod_field("secondary", "status.podIP")
        mark("failover")
        check(
            redis("primary", "FAILOVER", "TO", addr, "6379", "TIMEOUT", "3000") == "OK",
            "handoff failed",
        )
        wait_for(
            lambda: redis("secondary", "ROLE").splitlines()[0] == "master",
            "promotion failed",
        )
        check(redis("secondary", "GET", "verify") == prefix, "sentinel lost")
        mark("promoted")
        service("redis", "secondary", 6379)
        mark("routed")
        time.sleep(1)
        mark("drain_start")
        k("drain", VICTIM, "--ignore-daemonsets", "--timeout=40s")
        mark("drain_end")
        stdout, _ = proc.communicate(timeout=40)
        check(proc.returncode == 0, "load generator failed")
    end_stats = stats()
    k("uncordon", VICTIM)
    rows = json.loads(stdout)
    result = summarize(rows)
    check(
        all(
            r[2] == 201 and r[4] is not None and r[4] >= 0
            for r in load(prefix + "-cool", 25)
        ),
        "cooldown failed",
    )
    calls = {
        s.split(":")[0][8:]: int(s.split("calls=")[1].split(",")[0])
        for s in info.splitlines()
        if s.startswith("cmdstat_")
    }
    return dict(
        rows=rows,
        summary=result,
        events_s=events,
        pre_handoff_calls=calls,
        cpu_s=(end_stats["usage_usec"] - start_stats["usage_usec"]) / 1e6,
        memory_before=start_stats["memory"],
        memory_after=end_stats["memory"],
    )


def summarize(rows):
    check([r[0] for r in rows] == list(range(COUNT)), "missing request")
    check(max(abs(r[1] - r[0] / RATE) for r in rows) < 0.2, "late arrival")
    check(all(r[2] in (201, 429, 503) for r in rows), "unexpected status code")
    check(all(r[2] == 201 for r in rows[:30] + rows[-30:]), "unhealthy window")
    latency = sorted(r[3] for r in rows)
    unsafe = sum(r[2] == 201 and (r[4] is None or r[4] < 0) for r in rows)
    return dict(
        codes=dict(Counter(r[2] for r in rows)),
        unconfirmed=unsafe,
        confirmed=sum(r[2] == 201 for r in rows) - unsafe,
        latency_ms={
            str(p): latency[math.ceil(len(rows) * p / 100) - 1]
            for p in (50, 95, 99, 99.9)
        },
    )


def build(work, arm, revision):
    folder = work / arm
    folder.mkdir()
    shell("git", "archive", "-o", folder / "source.tar", revision, cwd=ROOT)
    shell("tar", "xf", "source.tar", cwd=folder)
    shell(
        "mvn",
        "-B",
        "-q",
        "-pl",
        "apps/edge-gateway",
        "-am",
        "package",
        cwd=folder,
        timeout=600,
    )
    context = folder / "image"
    context.mkdir()
    jar = folder / "apps/edge-gateway/target/edge-gateway-0.1.0-SNAPSHOT.jar"
    jar.rename(context / "gateway.jar")
    (context / "Dockerfile").write_text(
        "FROM "
        + JRE
        + '\nCOPY gateway.jar /app.jar\nUSER 10001\nENTRYPOINT ["java","-jar","/app.jar"]\n'
    )
    tag = CLUSTER + ":" + arm
    shell("docker", "build", "-q", "-t", tag, ".", cwd=context)
    return tag


@contextlib.contextmanager
def cluster(work, images):
    os.environ["KUBECONFIG"] = str(work / "kubeconfig")
    config = work / "kind.yaml"
    config.write_text(
        "kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nnodes:\n- role: control-plane\n- role: worker\n- role: worker\n"
    )
    check(
        CLUSTER not in shell("kind", "get", "clusters").splitlines(), "cluster exists"
    )
    try:
        shell(
            "kind",
            "create",
            "cluster",
            "--name",
            CLUSTER,
            "--config",
            config,
            "--image",
            NODE,
            "--kubeconfig",
            os.environ["KUBECONFIG"],
            "--wait",
            "150s",
            timeout=240,
        )
        # A registry image may carry an OCI index with uncached foreign layers.
        # Import only the native platform into the two workers in this cluster.
        arch = shell("docker", "version", "-f", "{{.Server.Arch}}")
        platform_name = "linux/" + arch
        archive = work / "linux.tar"
        shell(
            "docker",
            "image",
            "save",
            "--platform",
            platform_name,
            "-o",
            archive,
            *images,
            REDIS,
            PYTHON,
            timeout=240,
        )
        for host in [VICTIM, VICTIM + "2"]:
            with archive.open("rb") as source:
                sp.run(
                    [
                        "docker",
                        "exec",
                        "-i",
                        host,
                        "ctr",
                        "-n",
                        "k8s.io",
                        "images",
                        "import",
                        "--platform",
                        platform_name,
                        "-",
                    ],
                    stdin=source,
                    check=True,
                    timeout=180,
                    stdout=sp.DEVNULL,
                )
        k("wait", "--for=condition=Ready", "nodes", "--all", "--timeout=90s")
        setup_backend()
        yield
    finally:
        shell("kind", "delete", "cluster", "--name", CLUSTER)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--candidate")
    p.add_argument("--hardened", action="store_true")
    p.add_argument("--reference", default=BASE)
    a = p.parse_args()
    a.out.mkdir()
    check(
        len(a.reference) == 40 and all(c in "0123456789abcdef" for c in a.reference),
        "use a full revision",
    )
    revisions = {"base": a.reference}
    if a.candidate:
        check(
            len(a.candidate) == 40
            and all(c in "0123456789abcdef" for c in a.candidate),
            "use a full commit",
        )
        revisions["guard"] = "a1ffa5a97eaa96e0d76033abac961c8ab6c7ccda"
        revisions["candidate"] = a.candidate
    machine = dict(
        os=platform.platform(),
        cpu=next(
            x.split(":")[-1].strip()
            for x in Path("/proc/cpuinfo").read_text().splitlines()
            if x.startswith("model name")
        ),
        java=shell("java", "--version"),
        kind=shell("kind", "version"),
        images={
            i: shell("docker", "image", "inspect", i, "-f", "{{.Id}}")
            for i in [PYTHON, NODE, REDIS, JRE]
        },
    )
    record = dict(
        hardware=machine, revisions=revisions, runs={k: [] for k in revisions}
    )
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        images = {}
        try:
            for name, revision in revisions.items():
                images[name] = build(work, name, revision)
            with cluster(work, list(images.values())):
                for j in range(6 if a.candidate else 3):
                    for name in list(images)[:: (-1 if j % 2 else 1)]:
                        prefix = f"{name}-{j}"
                        record["runs"][name].append(run(images[name], prefix))
                        summary = record["runs"][name][-1]["summary"]
                        print(prefix, summary, flush=True)
                        if name != "base" or a.hardened:
                            check(
                                summary["unconfirmed"] == 0,
                                "accepted without a confirmed token",
                            )
                        if (name == "candidate" or a.hardened) and j == 0:
                            burst = load("burst", 400, 300)
                            check(
                                all(
                                    x[2] == 429
                                    or (x[2] == 201 and x[4] is not None and x[4] >= 0)
                                    for x in burst
                                )
                                and any(x[2] == 429 for x in burst),
                                "quota not enforced",
                            )
                            k(
                                "scale",
                                "deployment/primary",
                                "deployment/secondary",
                                "--replicas=0",
                            )
                            for label in ("primary", "secondary"):
                                wait_for(
                                    lambda app=label: not k(
                                        "get", "pods", "-l", "app=" + app, "-o", "name"
                                    ),
                                    "redis stop",
                                )
                            offline = load("offline", 30)
                            check(
                                all(x[2] == 503 for x in offline),
                                "disconnected limiter did not close",
                            )
                            record["faults"] = {
                                "burst": dict(Counter(x[2] for x in burst)),
                                "offline": dict(Counter(x[2] for x in offline)),
                            }
                        (a.out / "results.json").write_text(
                            json.dumps(record, allow_nan=False) + "\n"
                        )
        finally:
            for image in images.values():
                shell("docker", "image", "rm", image)


if __name__ == "__main__":
    main()
