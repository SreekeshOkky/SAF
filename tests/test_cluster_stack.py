"""Escape and failover tests for the cluster profile, run against a real `saf up` stack.

Two gateways, two agents and two executors share one Redis. Each escape test
plays an attacker who controls one container and checks the next boundary;
the failover tests stop nodes and check that sessions and jobs carry on.

Needs Docker with gVisor (``runsc``). Skipped otherwise.
"""

from __future__ import annotations

import json
import subprocess
import textwrap
import threading
import time

import httpx
import pytest

from .conftest import ServerThread, free_port
from .fake_anthropic import create_fake_anthropic
from .fake_collector import Collector
from .test_stack import KEY, TOKEN, _runsc_available, _saf

pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not _runsc_available(), reason="needs Docker with gVisor (runsc)"),
]


class Cluster:
    def __init__(self, root, port: int, project: str):
        self.root, self.port, self.project = root, port, project
        self.headers = {"authorization": f"Bearer {TOKEN}"}

    def gw(self, n: int) -> httpx.Client:
        return httpx.Client(
            base_url=f"http://127.0.0.1:{self.port + n - 1}", headers=self.headers, timeout=300
        )

    def container(self, service: str, n: int = 1) -> str:
        return f"{self.project}-{service}-{n}"

    def compose(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                self.project,
                "-f",
                str(self.root / ".saf/compose.yaml"),
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )

    def exec(self, container: str, code: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["docker", "exec", "-i", container, "python", "-"],
            input=textwrap.dedent(code),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def session(self, n: int = 1) -> str:
        r = self.gw(n).post("/v1/sessions")
        assert r.status_code == 200, r.text
        return r.json()["session_id"]

    def say(self, session: str, prompt: str, n: int = 1) -> httpx.Response:
        return self.gw(n).post(f"/v1/sessions/{session}/messages", json={"prompt": prompt})

    def sandbox(self, code: str, n: int = 1) -> str:
        r = self.say(self.session(n), "RUN:\n" + textwrap.dedent(code), n)
        assert r.status_code == 200, r.text
        return r.json()["output"]


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    import os

    root = tmp_path_factory.mktemp("cluster")
    upstream = free_port()
    otel_port = free_port()
    port = free_port()
    while port + 1 in (upstream, otel_port):
        port = free_port()
    project = f"saf-ctest-{os.getpid()}"
    (root / "config.yaml").write_text(
        textwrap.dedent(
            f"""\
            name: cluster-test
            profile: cluster
            agent:
              model: anthropic:claude-sonnet-5-5
            sandbox:
              files: true
              limits: {{memory: 128m, pids: 64, tmp: 8m, timeout: 8, output: 4096}}
            tracing:
              endpoint: "http://host.docker.internal:{otel_port}"
              headers: {{x-otel-key: {{env: SAF_OTEL_TOKEN}}}}
            gateway:
              port: {port}
              client_token: {{env: SAF_CLIENT_TOKEN}}
              upstreams:
                anthropic: {{url: "http://host.docker.internal:{upstream}"}}
              egress:
                allow: [example.com]
            credentials:
              anthropic: {{env: ANTHROPIC_API_KEY}}
            cluster: {{gateways: 2, agents: 2, executors: 2, job_grace: 4}}
            compose:
              project: {project}
              extra_hosts: ["host.docker.internal:host-gateway"]
            """
        )
    )
    fake = create_fake_anthropic()
    collector = Collector()
    with (
        ServerThread(collector.app, host="0.0.0.0", port=otel_port),
        ServerThread(fake, host="0.0.0.0", port=upstream),
    ):
        up = _saf("up", "config.yaml", cwd=root)
        if up.returncode != 0:
            logs = _saf("logs", "config.yaml", cwd=root)
            _saf("down", "config.yaml", cwd=root)
            pytest.fail(
                up.stderr[-2000:] + "\n--- saf logs ---\n" + (logs.stdout + logs.stderr)[-4000:]
            )
        try:
            c = Cluster(root, port, project)
            c.collector = collector
            yield c
        finally:
            _saf("down", "config.yaml", cwd=root, timeout=300)
    assert not (root / ".saf/secrets").exists()


def _wait_healthy(cluster: Cluster, n: int, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if cluster.gw(n).get("/health").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise AssertionError(f"gateway-{n} did not come back")


def _token(cluster: Cluster) -> str:
    return (cluster.root / ".saf/secrets/saf_node_token").read_text().strip()


# ---- the cluster works --------------------------------------------------------


def test_one_trace_across_the_nodes(cluster):
    cluster.sandbox("print('traced')")
    spans = cluster.collector.wait("saf turn", "gateway job.done", "invoke_agent agent")
    job = next(x for x in spans if x.name == "gateway job.done")
    ours = [x for x in spans if x.trace == job.trace]
    assert {x.service for x in ours} == {"saf-gateway", "saf-agent"}
    assert sum(x.name == "saf turn" for x in ours) == 1


def test_a_session_moves_between_gateways_and_runs_under_gvisor(cluster):
    session = cluster.session(1)
    first = cluster.say(session, "RUN:\nimport os\nprint('release', os.uname().release)", 1)
    assert first.status_code == 200, first.text
    assert "exit code: 0" in first.json()["output"]
    assert "gvisor" in first.json()["output"]  # gVisor names its kernel
    second = cluster.say(session, "RUN:\nprint(6 * 7)", 2)
    assert second.status_code == 200, second.text
    assert "42" in second.json()["output"]


def test_files_can_be_fetched_from_any_gateway(cluster):
    session = cluster.session(1)
    code = "RUN:\nopen('/tmp/output/a.txt', 'w').write('from the sandbox')"
    reply = cluster.say(session, code, 1).json()
    [file] = reply["files"]
    for n in (1, 2):
        r = cluster.gw(n).get(f"/v1/sessions/{session}/files/{file['path']}")
        assert r.status_code == 200 and r.text == "from the sandbox"
    assert cluster.gw(2).get(f"/v1/sessions/{cluster.session(2)}/files").json() == []


def test_replies_can_be_streamed(cluster):
    session = cluster.session(1)
    with cluster.gw(1).stream(
        "POST",
        f"/v1/sessions/{session}/messages",
        json={"prompt": "RUN:\nprint(6 * 7)"},
        headers={"accept": "text/event-stream"},
    ) as r:
        text = r.read().decode()
    kinds = [line[7:] for line in text.splitlines() if line.startswith("event: ")]
    assert kinds == ["tool", "start", "text", "done"], text
    assert "42" in text and '"history"' not in text  # the agent's reply to the gateway has it


def test_jobs_spread_across_executors(cluster):
    results = []

    def one():
        results.append(cluster.sandbox("print('ok')"))

    threads = [threading.Thread(target=one) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 6 and all("ok" in r for r in results)
    workers = set()
    for line in (cluster.root / ".saf/audit/executor/executor.jsonl").read_text().splitlines():
        record = json.loads(line)
        if record["event"] == "worker.job":
            workers.add(record["node"])
    assert len(workers) == 2, workers


# ---- an attacker in an agent container ------------------------------------------


def test_agent_cannot_reach_redis_executors_or_the_internet(cluster):
    r = cluster.exec(
        cluster.container("agent"),
        f"""
        import os, socket
        for host, port in [("redis", 6379), ("executor", 1), ("1.1.1.1", 53),
                           ("host.docker.internal", 80)]:
            try:
                socket.create_connection((host, port), timeout=3).close()
                print(host, "CONNECTED")
            except OSError as e:
                print(host, "blocked", type(e).__name__)
        print("secrets", sorted(os.listdir("/run/secrets")))
        print("env-has-key", any({KEY!r} in v for v in os.environ.values()))
        print("docker", os.path.exists("/var/run/docker.sock"))
        """,
    )
    assert r.returncode == 0, r.stderr
    assert "CONNECTED" not in r.stdout, r.stdout
    assert "secrets ['saf_node_token']" in r.stdout
    assert "env-has-key False" in r.stdout and "docker False" in r.stdout


def test_agent_cannot_use_the_client_api(cluster):
    """Agents share a network with the gateways' client API, which records approvals."""
    token = _token(cluster)
    r = cluster.exec(
        cluster.container("agent"),
        f"""
        import httpx
        for auth in [None, "Bearer {token}"]:
            headers = {{"authorization": auth}} if auth else {{}}
            r = httpx.post("http://gateway:8080/v1/sessions", headers=headers, timeout=5)
            print("status", r.status_code)
        """,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["status", "401", "status", "401"], r.stdout


def test_agent_egress_needs_the_allowlist(cluster):
    # The agent process sets HTTPS_PROXY to this URL with the node token.
    token = _token(cluster)
    r = cluster.exec(
        cluster.container("agent"),
        f"""
        import socket, base64
        auth = base64.b64encode(b"saf:" + {token!r}.encode()).decode()
        def connect(target, creds=True):
            s = socket.create_connection(("gateway", 3128), timeout=10)
            head = f"CONNECT {{target}} HTTP/1.1\\r\\nHost: {{target}}\\r\\n"
            if creds:
                head += f"Proxy-Authorization: Basic {{auth}}\\r\\n"
            s.sendall((head + "\\r\\n").encode())
            line = s.recv(200).split(b"\\r\\n")[0].decode()
            s.close()
            return line
        print("evil ->", connect("evil.example.net:443"))
        print("redis ->", connect("redis:6379"))
        print("nocreds ->", connect("example.com:443", creds=False))
        print("allowed ->", connect("example.com:443"))
        """,
    )
    assert r.returncode == 0, r.stderr
    lines = dict(line.split(" -> ") for line in r.stdout.strip().splitlines())
    assert " 403" in lines["evil"] and " 403" in lines["redis"], lines
    assert " 407" in lines["nocreds"], lines
    assert " 403" not in lines["allowed"] and " 407" not in lines["allowed"], lines


def test_internal_api_needs_the_node_token_and_a_real_session(cluster):
    token = _token(cluster)
    r = cluster.exec(
        cluster.container("agent"),
        f"""
        import httpx
        c = httpx.Client(base_url="http://gateway:8081", timeout=30, trust_env=False)
        print("no-token", c.post("/jobs", json={{"code": "print(1)"}}).status_code)
        h = {{"x-saf-node-token": {token!r}, "x-saf-session": "made-up-session"}}
        print("made-up", c.post("/jobs", json={{"code": "print(1)"}}, headers=h).status_code)
        """,
    )
    assert r.returncode == 0, r.stderr
    assert "no-token 401" in r.stdout
    assert "made-up 403" in r.stdout


# ---- an attacker in an executor container --------------------------------------


def test_executor_reaches_only_its_redis_keys(cluster):
    r = cluster.exec(
        cluster.container("executor"),
        """
        import os, socket, redis
        url = open("/run/secrets/saf_bus_executor").read().strip()
        r = redis.Redis.from_url(url)
        def tryit(name, fn):
            try:
                fn(); print(name, "ALLOWED")
            except redis.exceptions.ResponseError as e:
                print(name, "denied", str(e).split()[0])
        tryit("keys", lambda: r.keys("*"))
        tryit("get-session", lambda: r.get("saf:sess:x"))
        tryit("hist", lambda: r.lrange("saf:hist:x", 0, -1))
        tryit("budget", lambda: r.hgetall("saf:budget-total"))
        tryit("flushall", lambda: r.flushall())
        tryit("config", lambda: r.config_get("*"))
        tryit("read-result", lambda: r.lrange("saf:result:x", 0, -1))
        for host, port in [("gateway", 8081), ("gateway-1", 8080), ("agent", 8090),
                           ("1.1.1.1", 53)]:
            try:
                socket.create_connection((host, port), timeout=3).close()
                print(host, "CONNECTED")
            except OSError as e:
                print(host, "blocked", type(e).__name__)
        print("secrets", sorted(os.listdir("/run/secrets")))
        """,
    )
    assert r.returncode == 0, r.stderr
    assert "ALLOWED" not in r.stdout and "CONNECTED" not in r.stdout, r.stdout
    assert "secrets ['saf_bus_executor']" in r.stdout


def test_redis_refuses_clients_without_a_password(cluster):
    r = subprocess.run(
        ["docker", "exec", cluster.container("redis"), "redis-cli", "get", "saf:sess:x"],
        capture_output=True,
        text=True,
    )
    assert "NOAUTH" in r.stdout + r.stderr or "NOPERM" in r.stdout + r.stderr, r


# ---- failover --------------------------------------------------------------------


def test_a_session_survives_its_gateway_stopping(cluster):
    session = cluster.session(1)
    assert cluster.say(session, "RUN:\nprint(1)", 1).status_code == 200
    assert cluster.compose("stop", "gateway-1").returncode == 0
    try:
        r = cluster.say(session, "RUN:\nprint('still here')", 2)
        assert r.status_code == 200, r.text
        assert "still here" in r.json()["output"]
    finally:
        cluster.compose("start", "gateway-1")
        _wait_healthy(cluster, 1)


def test_a_job_moves_to_another_executor_when_its_executor_dies(cluster):
    survivors = [cluster.container("executor", 1), cluster.container("executor", 2)]
    # Kill both executors while the job runs, then start one: it claims the
    # job once it has been idle past its time limit plus job_grace.
    result: dict = {}

    def run():
        result["out"] = cluster.sandbox("import time\ntime.sleep(3)\nprint('finished')", n=2)

    t = threading.Thread(target=run)
    t.start()
    time.sleep(2)
    subprocess.run(["docker", "kill", *survivors], capture_output=True)
    subprocess.run(["docker", "start", survivors[0]], capture_output=True)
    t.join(timeout=120)
    subprocess.run(["docker", "start", survivors[1]], capture_output=True)
    assert "finished" in result.get("out", ""), result
