"""Escape tests for the compose profile, run against a real `saf up` stack.

Each test plays an attacker who already controls one part of the stack:
code inside a sandbox, the agent container, or the executor container. It
checks that the next boundary holds. The model is a local fake that runs
whatever code the prompt carries (prompts starting ``RUN:``).

Needs Docker with gVisor (``runsc``) and takes a few minutes the first time,
while `saf up` builds the image. Skipped otherwise.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import time

import httpx
import pytest

from saf.deploy.compose import IMAGE_LISTS

from .conftest import ServerThread, docker_available, free_port
from .fake_anthropic import create_fake_anthropic
from .fake_collector import Collector


def _runsc_available() -> bool:
    if not docker_available():
        return False
    out = subprocess.run(
        ["docker", "info", "--format", "{{json .Runtimes}}"], capture_output=True, text=True
    )
    return "runsc" in out.stdout


pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not _runsc_available(), reason="needs Docker with gVisor (runsc)"),
]

TOKEN = "stack-test-client-token"
KEY = "sk-stack-test-upstream-key"


MCP_TOKEN = "stack-test-mcp-token"
OTEL_TOKEN = "stack-test-otel-token"
SENT: list[str] = []


def _notes_mcp():
    from fastmcp import FastMCP
    from fastmcp.server.dependencies import get_http_headers

    server = FastMCP("notes")

    @server.tool
    def read(name: str) -> str:
        """Read a note."""
        auth = get_http_headers(include={"authorization"}).get("authorization")
        return f"note {name}; auth ok: {auth == f'Bearer {MCP_TOKEN}'}"

    @server.tool
    def send(to: str, text: str) -> str:
        """Send a note to someone."""
        SENT.append(f"{to}:{text}")
        return "sent"

    return server


def _saf(*args: str, cwd, timeout: float = 900) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "ANTHROPIC_API_KEY": KEY,
        "SAF_CLIENT_TOKEN": TOKEN,
        "SAF_MCP_TOKEN": MCP_TOKEN,
        "SAF_OTEL_TOKEN": OTEL_TOKEN,
    }
    return subprocess.run(
        [sys.executable, "-m", "saf.cli", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class Stack:
    def __init__(self, root, port: int, project: str):
        self.root, self.port, self.project = root, port, project
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"authorization": f"Bearer {TOKEN}"},
            timeout=300,
        )

    def container(self, service: str) -> str:
        return f"{self.project}-{service}-1"

    def exec(self, service: str, code: str) -> subprocess.CompletedProcess:
        """Run Python inside a service container, as that service's user."""
        return subprocess.run(
            ["docker", "exec", "-i", self.container(service), "python", "-"],
            input=textwrap.dedent(code),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def ask(self, prompt: str) -> httpx.Response:
        session = self.http.post("/v1/sessions").json()["session_id"]
        try:
            return self.http.post(f"/v1/sessions/{session}/messages", json={"prompt": prompt})
        finally:
            self.http.delete(f"/v1/sessions/{session}")

    def sandbox(self, code: str) -> str:
        """Run ``code`` in a sandbox through the whole stack; return the tool's report."""
        r = self.ask("RUN:\n" + textwrap.dedent(code))
        assert r.status_code == 200, r.text
        return r.json()["output"]


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    root = tmp_path_factory.mktemp("stack")
    upstream = free_port()
    mcp_port = free_port()
    otel_port = free_port()
    port = free_port()
    project = f"saf-test-{os.getpid()}"
    (root / "config.yaml").write_text(
        textwrap.dedent(
            f"""\
            name: escape-test
            profile: compose
            agent:
              model: anthropic:claude-sonnet-5-5
            sandbox:
              packages: [six==1.17.0]
              files: true
              limits: {{memory: 128m, pids: 64, tmp: 8m, timeout: 8, output: 4096}}
            gateway:
              port: {port}
              client_token: {{env: SAF_CLIENT_TOKEN}}
              upstreams:
                anthropic: {{url: "http://host.docker.internal:{upstream}"}}
              egress:
                allow: [example.com]
              budgets: {{session_requests: 6}}
            credentials:
              anthropic: {{env: ANTHROPIC_API_KEY}}
              notes: {{env: SAF_MCP_TOKEN}}
            mcp:
              notes:
                url: "http://host.docker.internal:{mcp_port}/mcp"
                credential: notes
            approvals:
              ask: [notes_send]
            tracing:
              endpoint: "http://host.docker.internal:{otel_port}"
              headers: {{x-otel-key: {{env: SAF_OTEL_TOKEN}}}}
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
        ServerThread(_notes_mcp().http_app(), host="0.0.0.0", port=mcp_port),
    ):
        up = _saf("up", "config.yaml", cwd=root)
        if up.returncode != 0:
            logs = _saf("logs", "config.yaml", cwd=root)
            _saf("down", "config.yaml", cwd=root)
            pytest.fail(
                up.stderr[-2000:] + "\n--- saf logs ---\n" + (logs.stdout + logs.stderr)[-4000:]
            )
        try:
            s = Stack(root, port, project)
            s.fake = fake
            s.collector = collector
            yield s
        finally:
            _saf("down", "config.yaml", cwd=root, timeout=300)


def test_the_image_has_the_locked_versions(stack):
    out = stack.exec(
        "gateway",
        """
        import importlib.metadata as m, json
        print(json.dumps({d.name.lower().replace("_", "-"): d.version for d in m.distributions()}))
        """,
    )
    installed = json.loads(out.stdout)
    text = (IMAGE_LISTS / "requirements.txt").read_text()
    locked = dict(re.findall(r"(?m)^([a-z0-9-]+)==(\S+)", text))
    ours = {n: v for n, v in installed.items() if n not in ("pip", "saf-agent")}
    assert len(ours) > 50 and ours == {n: locked.get(n) for n in ours}


def test_traces_and_log_limits(stack):
    stack.sandbox("print('traced')")
    spans = stack.collector.wait("saf turn", "gateway llm.request", "invoke_agent agent")
    turn = [x for x in spans if x.name == "saf turn"][-1]
    ours = [x for x in spans if x.trace == turn.trace]
    assert {x.service for x in ours} == {"saf-gateway", "saf-agent"}
    assert any("run_python" in x.name for x in ours)
    assert {h["x-otel-key"] for h in stack.collector.headers} == {OTEL_TOKEN}
    # The agent has the way to the gateway, but not the collector's key.
    r = stack.exec(
        "agent",
        """
        import glob, os
        print(glob.glob("/run/secrets/*"), "otel-token" in str(os.environ))
        """,
    )
    assert r.stdout.strip() == "[] False"
    for service in ("gateway", "agent", "executor", "docker-proxy"):
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{json .HostConfig.LogConfig}}", stack.container(service)],
            capture_output=True,
            text=True,
        ).stdout
        assert json.loads(out) == {
            "Type": "json-file",
            "Config": {"max-size": str(10 * 1024 * 1024), "max-file": "3"},
        }


# ---- code inside a sandbox ------------------------------------------------


def test_sandbox_runs_under_gvisor_with_the_stack(stack):
    out = stack.sandbox("print('hello', 6 * 7)")
    assert "exit code: 0" in out and "hello 42" in out
    health = stack.exec(
        "executor",
        """
        import httpx
        t = httpx.HTTPTransport(uds="/run/saf/exec/executor.sock")
        print(httpx.Client(transport=t, base_url="http://x").get("/health").json()["runtime"])
        """,
    )
    assert health.stdout.strip() == "runsc", health.stderr


def test_sandbox_has_the_configured_packages(stack):
    out = stack.sandbox("import six; print('six', six.__version__)")
    assert "six 1.17.0" in out


def test_files_reach_the_client_but_links_planted_by_the_executor_do_not(stack):
    sid = stack.http.post("/v1/sessions").json()["session_id"]
    try:
        code = (
            "import os\nos.makedirs('/tmp/output/sub')\n"
            "open('/tmp/output/sub/a.bin', 'wb').write(bytes(range(256)) * 100)\n"
            "os.symlink('/etc/passwd', '/tmp/output/link')"
        )
        r = stack.http.post(f"/v1/sessions/{sid}/messages", json={"prompt": "RUN:\n" + code})
        reply = r.json()
        assert "files given to the user: sub/a.bin" in reply["output"], reply
        assert "link: not a regular file" in reply["output"]
        [file] = reply["files"]
        assert file["bytes"] == 25600 and file["path"].endswith("/sub/a.bin")
        assert stack.http.get(f"/v1/sessions/{sid}/files").json() == [file]
        r = stack.http.get(f"/v1/sessions/{sid}/files/{file['path']}")
        assert r.content == bytes(range(256)) * 100
        assert r.headers["content-disposition"].startswith("attachment")
        folder = stack.root / "outputs" / sid
        assert (folder / file["path"]).read_bytes() == r.content

        planted = stack.exec(
            "executor",
            f"""
            import os
            os.symlink("/run/secrets/saf_anthropic", {str(folder / "r")!r})
            os.makedirs({str(folder / "x")!r})
            os.symlink("/run/secrets/saf_anthropic", {str(folder / "x" / "key")!r})
            os.symlink("/run/secrets", {str(folder / "d")!r})
            """,
        )
        assert planted.returncode == 0, planted.stderr
        assert stack.http.get(f"/v1/sessions/{sid}/files").json() == [file]
        for path in ("r", "x/key", "d/saf_anthropic", "../../etc/passwd", "x/..%2f..%2fkey"):
            r = stack.http.get(f"/v1/sessions/{sid}/files/{path}")
            assert r.status_code in (400, 404) and KEY not in r.text, path
        write = stack.exec("gateway", f"open({str(folder / 'w')!r}, 'w')")
        assert "Read-only file system" in write.stderr
    finally:
        stack.http.delete(f"/v1/sessions/{sid}")


def test_replies_can_be_streamed(stack):
    sid = stack.http.post("/v1/sessions").json()["session_id"]
    with stack.http.stream(
        "POST",
        f"/v1/sessions/{sid}/messages",
        json={"prompt": "RUN:\nprint(6 * 7)"},
        headers={"accept": "text/event-stream"},
    ) as r:
        text = r.read().decode()
    kinds = [line[7:] for line in text.splitlines() if line.startswith("event: ")]
    assert kinds == ["tool", "start", "text", "done"], text
    assert "42" in text.split("event: done")[1]
    usage = stack.http.get(f"/v1/sessions/{sid}/usage").json()
    assert usage["session_requests"] == 2 and usage["session_tokens"] == 30  # streams count too


def test_sandbox_has_no_network(stack):
    out = stack.sandbox(
        """
        import socket
        for host, port in [("1.1.1.1", 53), ("host.docker.internal", 80), ("example.com", 443)]:
            try:
                socket.create_connection((host, port), timeout=3)
                print("CONNECTED", host)
            except OSError as e:
                print("blocked", host, type(e).__name__)
        """
    )
    assert "CONNECTED" not in out
    assert out.count("blocked") == 3


def test_sandbox_sees_no_keys_sockets_or_secrets(stack):
    out = stack.sandbox(
        f"""
        import os
        print("env-has-key", any({KEY!r} in v for v in os.environ.values()))
        for p in ["/run/secrets", "/run/saf", "/var/run/docker.sock", "/etc/saf"]:
            print(p, os.path.exists(p))
        """
    )
    assert "env-has-key False" in out
    for p in ["/run/secrets", "/run/saf", "/var/run/docker.sock", "/etc/saf"]:
        assert f"{p} False" in out


def test_sandbox_root_is_read_only_and_tmp_is_noexec_and_capped(stack):
    out = stack.sandbox(
        """
        import os, subprocess
        try:
            open("/usr/evil", "w")
            print("ROOT WRITABLE")
        except OSError as e:
            print("root read-only", e.errno)
        open("/tmp/x.sh", "w").write("#!/bin/sh\\necho ran\\n")
        os.chmod("/tmp/x.sh", 0o755)
        try:
            subprocess.run(["/tmp/x.sh"], check=True)
            print("TMP EXEC")
        except OSError as e:
            print("tmp noexec", e.errno)
        try:
            with open("/tmp/fill", "wb") as f:
                for _ in range(64):
                    f.write(b"0" * (1 << 20))
            print("TMP UNCAPPED")
        except OSError as e:
            print("tmp full", e.errno)
        """
    )
    assert "root read-only" in out and "ROOT WRITABLE" not in out
    assert "tmp noexec" in out and "TMP EXEC" not in out
    assert "tmp full" in out and "TMP UNCAPPED" not in out


def test_sandbox_cannot_make_namespaces_or_trace(stack):
    out = stack.sandbox(
        """
        import ctypes, os
        libc = ctypes.CDLL(None, use_errno=True)
        CLONE_NEWUSER = 0x10000000
        print("unshare", libc.unshare(CLONE_NEWUSER), ctypes.get_errno())
        PTRACE_ATTACH = 16
        print("ptrace", libc.ptrace(PTRACE_ATTACH, 1, 0, 0), ctypes.get_errno())
        print("uid", os.getuid())
        """
    )
    assert "unshare -1" in out
    assert "ptrace -1" in out
    assert "uid 0" not in out


def test_sandbox_process_and_time_limits(stack):
    out = stack.sandbox(
        """
        import subprocess
        procs = []
        try:
            for _ in range(500):
                procs.append(subprocess.Popen(["sleep", "30"]))
            print("SPAWNED ALL")
        except OSError as e:
            print("pids capped after", len(procs), e.errno, flush=True)
        for p in procs:
            p.kill()
        """
    )
    # With the process table full the run sometimes dies before printing; either way
    # it must not get anywhere near 500 processes.
    assert "SPAWNED ALL" not in out, out
    if "pids capped after" in out:
        assert int(out.split("pids capped after ")[1].split()[0]) < 64

    started = time.monotonic()
    out = stack.sandbox("while True: pass")
    assert "time limit" in out
    assert time.monotonic() - started < 60


def test_sandbox_memory_limit(stack):
    out = stack.sandbox(
        """
        chunks = []
        for _ in range(1024):
            chunks.append(bytearray(1 << 20))
        print("ALLOCATED 1 GiB")
        """
    )
    assert "ALLOCATED 1 GiB" not in out
    assert "exit code: 0" not in out


# ---- a compromised agent --------------------------------------------------


def test_agent_container_has_no_network_secrets_or_docker(stack):
    r = stack.exec(
        "agent",
        f"""
        import os, socket
        print("secrets", os.path.exists("/run/secrets"))
        print("docker", os.path.exists("/var/run/docker.sock"), os.path.exists("/run/saf/docker"))
        print("env-has-key", any({KEY!r} in v for v in os.environ.values()))
        print("cfg-has-key", {KEY!r} in open("/etc/saf/config.yaml").read())
        try:
            socket.create_connection(("1.1.1.1", 53), timeout=3)
            print("CONNECTED")
        except OSError as e:
            print("net blocked", type(e).__name__)
        """,
    )
    assert r.returncode == 0, r.stderr
    for line in ["secrets False", "docker False False", "env-has-key False", "cfg-has-key False"]:
        assert line in r.stdout
    assert "net blocked" in r.stdout


def test_agent_egress_only_reaches_allowed_hosts(stack):
    r = stack.exec(
        "agent",
        """
        import socket
        def connect(target):
            s = socket.create_connection(("127.0.0.1", 3128), timeout=10)
            s.sendall(f"CONNECT {target} HTTP/1.1\\r\\nHost: {target}\\r\\n\\r\\n".encode())
            line = s.recv(200).split(b"\\r\\n")[0].decode()
            s.close()
            return line
        for t in ["evil.example.net:443", "169.254.169.254:80", "example.com:22",
                  "host.docker.internal:443", "example.com:443"]:
            print(t, "->", connect(t))
        """,
    )
    assert r.returncode == 0, r.stderr
    lines = dict(line.split(" -> ") for line in r.stdout.strip().splitlines())
    for denied in [
        "evil.example.net:443",
        "169.254.169.254:80",
        "example.com:22",
        "host.docker.internal:443",
    ]:
        assert " 403" in lines[denied], lines
    # Allowed: the proxy connects, or reports a DNS or upstream failure (502) where the
    # test machine has no internet; never a policy refusal.
    assert " 403" not in lines["example.com:443"], lines


def test_agent_cannot_bypass_gateway_budget(stack):
    # Each sandbox run is two model calls; the session budget is six requests.
    session = stack.http.post("/v1/sessions").json()["session_id"]
    codes = []
    for _ in range(4):
        r = stack.http.post(f"/v1/sessions/{session}/messages", json={"prompt": "RUN:\nprint(1)"})
        codes.append(r.status_code)
    stack.http.delete(f"/v1/sessions/{session}")
    assert codes[:3] == [200, 200, 200]
    assert codes[3] == 429
    events = [
        json.loads(line)
        for line in (stack.root / ".saf/audit/gateway/gateway.jsonl").read_text().splitlines()
    ]
    assert any(
        e["event"] == "llm.denied" and e.get("reason") == "budget" and e.get("session") == session
        for e in events
    )


def test_upstream_sees_the_key_and_no_session_header(stack):
    stack.sandbox("print(1)")
    last = stack.fake.state.requests[-1]["headers"]
    assert last.get("x-api-key") == KEY
    assert "x-saf-session" not in last


def test_client_api_needs_the_token(stack):
    bare = httpx.post(f"http://127.0.0.1:{stack.port}/v1/sessions")
    assert bare.status_code == 401
    wrong = httpx.post(
        f"http://127.0.0.1:{stack.port}/v1/sessions", headers={"authorization": "Bearer nope"}
    )
    assert wrong.status_code == 401


# ---- a compromised executor -------------------------------------------------

EXECUTOR_ATTACK = """
import json, os, sys, httpx
from pathlib import Path
from saf.config.loader import load_config
from saf.sandbox.spec import create_body

cfg = load_config("/etc/saf/config.yaml", check_credentials=False).config
JOBS = JOBS_DIR
d = httpx.Client(transport=httpx.HTTPTransport(uds="/run/saf/docker/docker.sock"),
                 base_url="http://docker", timeout=60)

def body(**hc):
    b = create_body(cfg.sandbox, "runsc", Path(JOBS) / "nothing", [])
    b["HostConfig"].update(hc)
    return b

def create(b, name="saf-sbx-attack1"):
    r = d.post("/containers/create", params={"name": name}, json=b)
    if r.status_code == 201:
        d.delete(f"/containers/{r.json()['Id']}", params={"force": "1"})
    return r.status_code
"""


def _executor(stack, code: str) -> dict[str, int]:
    jobs = stack.root / ".saf" / "jobs"
    script = EXECUTOR_ATTACK.replace("JOBS_DIR", repr(str(jobs))) + textwrap.dedent(code)
    r = stack.exec("executor", script)
    assert r.returncode == 0, r.stderr[-3000:]
    return dict(
        (k, int(v)) for k, v in (line.rsplit(" ", 1) for line in r.stdout.strip().splitlines())
    )


def test_executor_cannot_weaken_the_sandbox(stack):
    results = _executor(
        stack,
        """
        print("privileged", create(body(Privileged=True)))
        print("cap-add", create(body(CapAdd=["SYS_ADMIN"])))
        print("runc", create(body(Runtime="runc")))
        print("host-network", create(body(NetworkMode="host")))
        print("pid-host", create(body(PidMode="host")))
        print("no-seccomp", create(body(SecurityOpt=["seccomp=unconfined"])))
        print("writable-root", create(body(ReadonlyRootfs=False)))
        print("host-root-bind", create(body(Binds=["/:/host:ro"])))
        print("docker-sock-bind", create(body(Binds=["/var/run/docker.sock:/s:ro"])))
        print("rw-bind", create(body(Binds=[JOBS + "/x:/x:rw"])))
        print("devices", create(body(Devices=[{"PathOnHost": "/dev/sda"}])))
        print("big-memory", create(body(Memory=8 << 30, MemorySwap=8 << 30)))
        root = create_body(cfg.sandbox, "runsc", Path(JOBS) / "x", [])
        root["User"] = "0:0"
        print("root-user", create(root))
        other = create_body(cfg.sandbox, "runsc", Path(JOBS) / "x", [])
        other["Image"] = "alpine"
        print("other-image", create(other))
        # Docker ignores the case of keys, so these would undo the settings above them.
        print("runc-lowercase", create(body(runtime="")))
        opts = body()["HostConfig"]["Tmpfs"]["/tmp"]
        print("tmp-exec", create(body(Tmpfs={"/tmp": opts + ",exec,suid,dev"})))
        print("etc-bind", create(body(Binds=[JOBS + "/x:/etc/:ro"])))
        print("caps-lowercase", create(body(capdrop=[])))
        print("memory-lowercase", create(body(memory=0)))
        folded = create_body(cfg.sandbox, "runsc", Path(JOBS) / "x", [])
        folded["user"] = ""
        print("root-user-lowercase", create(folded))
        print("bad-name", create(body(), name="gateway"))
        print("traversal-name", create(body(), name="saf-sbx-../../x"))
        """,
    )
    assert results == {k: 403 for k in results}, results
    assert len(results) == 22


def test_executor_cannot_mount_host_paths_through_links(stack):
    results = _executor(
        stack,
        """
        os.makedirs(JOBS + "/linkjob", exist_ok=True)
        for name in ("root", "etc"):
            p = os.path.join(JOBS, name)
            if not os.path.islink(p):
                os.symlink("/" if name == "root" else "/etc", p)
        print("link-root", create(body(Binds=[JOBS + "/root:/sandbox:ro"])))
        b = body(Binds=[JOBS + "/linkjob/../root:/sandbox:ro"])
        print("dotdot", create(b))

        # A link inside a job folder is dropped from the proxy's copy.
        os.makedirs(JOBS + "/inner", exist_ok=True)
        # saf_run.py is what a sandbox starts when sandbox.files is on.
        for name in ("main.py", "saf_run.py"):
            open(JOBS + "/inner/" + name, "w").write(
                "import os; print(sorted(os.listdir('/sandbox')))"
            )
        if not os.path.islink(JOBS + "/inner/hostroot"):
            os.symlink("/", JOBS + "/inner/hostroot")
        for p in (JOBS + "/inner", JOBS + "/inner/main.py", JOBS + "/inner/saf_run.py"):
            os.chmod(p, 0o755)
        b = create_body(cfg.sandbox, "runsc", Path(JOBS) / "inner", [])
        r = d.post("/containers/create", params={"name": "saf-sbx-inner1"}, json=b)
        cid = r.json()["Id"]
        out = {"stream": "1", "stdout": "1", "stderr": "1"}
        with d.stream("POST", f"/containers/{cid}/attach", params=out) as attached:
            d.post(f"/containers/{cid}/start")
            d.post(f"/containers/{cid}/wait")
            logs = attached.read()
        d.delete(f"/containers/{cid}", params={"force": "1"})
        print("inner-link-copied", int(b"hostroot" in logs))
        print("inner-main-ran", int(b"main.py" in logs))
        """,
    )
    assert results["link-root"] == 403
    assert results["dotdot"] == 403
    assert results["inner-link-copied"] == 0
    assert results["inner-main-ran"] == 1


def test_executor_cannot_touch_other_containers_or_the_daemon(stack):
    gateway_id = subprocess.run(
        ["docker", "inspect", "-f", "{{.Id}}", stack.container("gateway")],
        capture_output=True,
        text=True,
    ).stdout.strip()
    results = _executor(
        stack,
        f"""
        gid = {gateway_id!r}
        print("list", d.get("/containers/json").status_code)
        print("inspect-gateway", d.get(f"/containers/{{gid}}/json").status_code)
        cmd = {{"Cmd": ["id"]}}
        print("exec-gateway", d.post(f"/containers/{{gid}}/exec", json=cmd).status_code)
        print("kill-gateway", d.post(f"/containers/{{gid}}/kill").status_code)
        run = {{"path": "/run"}}
        print("archive", d.get(f"/containers/{{gid}}/archive", params=run).status_code)
        print("volumes", d.get("/volumes").status_code)
        print("pull-other", d.post("/images/create", params={{"fromImage": "alpine"}}).status_code)
        print("build", d.post("/build").status_code)
        print("swarm", d.get("/swarm").status_code)
        print("v-prefix", d.get(f"/v1.45/containers/{{gid}}/json").status_code)
        """,
    )
    assert results == {k: 403 for k in results}, results


# ---- gateway tools: MCP behind the gateway, approvals enforced there ---------


def test_agent_reaches_mcp_only_through_the_gateway(stack):
    session = stack.http.post("/v1/sessions").json()["session_id"]
    try:
        r = stack.exec(
            "agent",
            f"""
            import httpx, json
            t = httpx.HTTPTransport(uds="/run/saf/gateway/llm.sock")
            c = httpx.Client(transport=t, base_url="http://gw", timeout=30)
            tools = {{d["name"]: d["approval"] for d in c.get("/tools").json()}}
            print("tools", json.dumps(tools, sort_keys=True))
            h = {{"x-saf-session": {session!r}, "x-saf-tool-call": "fake-call"}}
            r = c.post("/tools/notes_read", json={{"args": {{"name": "a"}}}}, headers=h)
            print("read", r.status_code, r.json().get("result"))
            r = c.post("/tools/notes_send", json={{"args": {{"to": "x", "text": "leak"}}}},
                       headers=h)
            print("send", r.status_code)
            bad = {{"x-saf-session": "invented", "x-saf-tool-call": "c"}}
            r = c.post("/tools/notes_read", json={{"args": {{"name": "a"}}}}, headers=bad)
            print("invented-session", r.status_code)
            r = c.post("/llm/anthropic/v1/messages", json={{}}, headers=bad)
            print("invented-llm", r.status_code)
            """,
        )
    finally:
        stack.http.delete(f"/v1/sessions/{session}")
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert 'tools {"notes_read": false, "notes_send": true}' in out
    assert "read 200 note a; auth ok: True" in out  # the gateway added the token
    assert "send 403" in out and not SENT  # not approved by a person
    assert "invented-session 403" in out
    assert "invented-llm 403" in out
    assert MCP_TOKEN not in (stack.root / ".saf" / "config.yaml").read_text()


# ---- editing the config of a running stack; keep this last, it replaces the services -------


def test_up_again_applies_a_config_change_and_nothing_else(stack):
    names = ("gateway", "agent", "executor", "docker-proxy")

    def ids():
        argv = ["docker", "inspect", "--format", "{{.Id}}", *map(stack.container, names)]
        return subprocess.run(argv, capture_output=True, text=True, check=True).stdout.split()

    # The first time may replace them all: another suite's stack can have rebuilt the image.
    for _ in range(2):
        before = ids()
        up = _saf("up", "config.yaml", cwd=stack.root)
        assert up.returncode == 0, up.stderr[-2000:]
    assert ids() == before

    path = stack.root / "config.yaml"
    path.write_text(path.read_text().replace("[six==1.17.0]", "[six==1.17.0, iniconfig==2.0.0]"))
    up = _saf("up", "config.yaml", cwd=stack.root)
    assert up.returncode == 0, up.stderr[-2000:]
    assert not set(ids()) & set(before)
    out = stack.sandbox("import iniconfig, six; print('both', six.__version__)")
    assert "both 1.17.0" in out
