"""Phase 1 pieces that need no Docker: the Docker proxy policy and staging, budgets,
egress rules, the client API and the generated compose file."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest
import yaml

from saf.audit import AuditLog
from saf.config import ConfigError, parse_config
from saf.config.models import AuditConfig, BudgetConfig, EgressConfig
from saf.deploy.compose import render
from saf.dockerproxy.app import build_policy
from saf.dockerproxy.app import create_app as create_proxy
from saf.dockerproxy.policy import Denied
from saf.dockerproxy.stage import Stager
from saf.executor import Executor
from saf.executor import create_app as create_executor
from saf.gateway.client import create_client_app
from saf.gateway.egress import EgressProxy, address_is_public, host_allowed
from saf.gateway.usage import Budget, UsageMeter
from saf.sandbox import SandboxUnavailable
from saf.sandbox.engine import Demux, DockerEngineBackend
from saf.sandbox.spec import create_body

from .conftest import ServerThread, free_port, requires_docker

MODEL = {"model": "anthropic:claude-sonnet-5-5"}


def compose_config(tmp_path, **extra):
    data = {
        "profile": "compose",
        "agent": MODEL,
        "sandbox": True,
        "gateway": {"audit": {"path": str(tmp_path / "audit")}},
        **extra,
    }
    return parse_config(data, base_dir=tmp_path, check_credentials=False).config


# ---- Docker proxy policy ----------------------------------------------------


@pytest.fixture
def policy(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    return build_policy(compose_config(tmp_path), str(jobs)), jobs


def good_body(policy, jobs):
    return create_body(policy.sandbox, "runsc", jobs / "job1" / "sandbox", [])


def test_policy_accepts_the_sandbox_spec(policy):
    p, jobs = policy
    p.check_create(good_body(p, jobs))
    assert p.check("POST", "/v1.45/containers/create", {"name": "saf-sbx-abc123"}) == "create"


@pytest.mark.parametrize(
    "change",
    [
        {"Privileged": True},
        {"CapAdd": ["SYS_ADMIN"]},
        {"Runtime": "runc"},
        {"NetworkMode": "host"},
        {"NetworkMode": "bridge"},
        {"PidMode": "host"},
        {"UsernsMode": "host"},
        {"SecurityOpt": ["seccomp=unconfined"]},
        {"SecurityOpt": ["no-new-privileges:true"]},
        {"ReadonlyRootfs": False},
        {"Devices": [{"PathOnHost": "/dev/sda"}]},
        {"Binds": ["/:/host:ro"]},
        {"Binds": ["/var/run/docker.sock:/s:ro"]},
        {"Mounts": [{"Type": "bind", "Source": "/", "Target": "/h"}]},
        {"Memory": 8 << 30, "MemorySwap": 8 << 30},
        {"PidsLimit": 0},
        {"PidsLimit": 100000},
        {"IpcMode": "host"},
        {"Tmpfs": {"/tmp": "rw,size=10g"}},
        {"Tmpfs": {"/tmp": "rw,nosuid,nodev,size=64m"}},
        # Docker lets the last option win, so these undo noexec, nosuid and nodev.
        {"Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=64m,exec,suid,dev"}},
        {"Tmpfs": {"/tmp": "exec,rw,noexec,nosuid,nodev,size=64m"}},
        {"Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=64m", "/run": "rw"}},
        {"Tmpfs": {}},
        {"LogConfig": {"Type": "none"}},
        {"LogConfig": {"Type": "json-file", "Config": {"max-size": "500g", "max-file": "1"}}},
        {"LogConfig": {"Type": "json-file", "Config": {"max-size": "junk", "max-file": "1"}}},
        {"LogConfig": {"Type": "json-file", "Config": {"max-size": "64k", "max-file": "9"}}},
        {"VolumesFrom": ["saf-gateway-1"]},
        # Empty lists replace Docker's default /proc masks with none.
        {"MaskedPaths": []},
        {"ReadonlyPaths": []},
    ],
)
def test_policy_refuses_weaker_host_config(policy, change):
    p, jobs = policy
    body = good_body(p, jobs)
    body["HostConfig"].update(change)
    with pytest.raises(Denied):
        p.check_create(body)


@pytest.mark.parametrize(
    "change",
    [
        # Docker ignores the case of JSON keys and the last one wins, so each of these
        # would undo the checked setting even though its value looks empty.
        {"runtime": ""},
        {"capdrop": []},
        {"readonlyrootfs": False},
        {"securityopt": []},
        {"memory": 0},
        {"PIDSLIMIT": 0},
        {"networkmode": ""},
        {"binds": None},
        {"maskedpaths": []},
        {"Privileged": False},
        {"LogConfig": {"Type": "json-file", "type": "", "Config": {}}},
    ],
)
def test_policy_refuses_unknown_keys_even_when_empty(policy, change):
    p, jobs = policy
    body = good_body(p, jobs)
    body["HostConfig"].update(change)
    with pytest.raises(Denied, match="fields not allowed"):
        p.check_create(body)
    for key in ("user", "networkdisabled", "hostconfig", "Healthcheck"):
        with pytest.raises(Denied, match="fields not allowed"):
            p.check_create({**good_body(p, jobs), key: None})


@pytest.mark.parametrize(
    "change",
    [
        {"Image": "alpine"},
        {"User": "0:0"},
        {"User": "root"},
        {"Cmd": ["sh", "-c", "id"]},
        {"Entrypoint": ["sh"]},
        {"Env": ["ANTHROPIC_API_KEY=x"]},
        {"NetworkDisabled": False},
        {"Tty": True},
        {"Labels": {"other": "1"}},
    ],
)
def test_policy_refuses_other_containers(policy, change):
    p, jobs = policy
    body = {**good_body(p, jobs), **change}
    with pytest.raises(Denied):
        p.check_create(body)


def test_policy_binds(policy):
    p, jobs = policy
    for bind in [
        f"{jobs}/a:/sandbox:rw",
        f"{jobs}:/sandbox:ro",
        f"{jobs}/../x:/s:ro",
        f"{jobs}/a:/proc:ro",
        "relative:/s:ro",
        f"{jobs}/a:/etc:ro",
        f"{jobs}/a:/etc/:ro",
        f"{jobs}/a://etc:ro",
        f"{jobs}/a:/usr/../etc:ro",
        f"{jobs}/a:/usr/lib:ro",
        f"{jobs}/a:/sandbox/:ro",
    ]:
        body = good_body(p, jobs)
        body["HostConfig"]["Binds"] = [bind]
        with pytest.raises(Denied):
            p.check_create(body)


def test_policy_binds_configured_mounts(tmp_path):
    jobs = tmp_path / "jobs"
    mounts = [{"src": ".", "dst": "/data"}, {"src": ".", "dst": "/etc/"}]
    p = build_policy(compose_config(tmp_path, sandbox={"mounts": mounts}), str(jobs))
    body = good_body(p, jobs)
    body["HostConfig"]["Binds"].append(f"{jobs}/a:/data:ro")
    p.check_create(body)
    # Named in the config, but still a mount over a system folder.
    body["HostConfig"]["Binds"].append(f"{jobs}/a:/etc/:ro")
    with pytest.raises(Denied, match="destination"):
        p.check_create(body)


@pytest.mark.parametrize(
    "method, path, params",
    [
        ("GET", "/containers/json", {}),
        ("POST", "/containers/create", {"name": "gateway"}),
        ("POST", "/containers/create", {"name": "saf-sbx-../../x"}),
        ("POST", "/containers/create", {"name": "saf-sbx-a", "platform": "x"}),
        ("POST", "/containers/abcdef0123456789/start", {}),
        ("POST", "/containers/abcdef0123456789/exec", {}),
        ("GET", "/containers/abcdef0123456789/archive", {}),
        ("POST", "/images/create", {"fromImage": "alpine"}),
        ("POST", "/build", {}),
        ("GET", "/volumes", {}),
        ("POST", "/networks/create", {}),
        ("GET", "/images/alpine/json", {}),
    ],
)
def test_policy_refuses_other_calls(policy, method, path, params):
    p, _ = policy
    with pytest.raises(Denied):
        p.check(method, path, params)


def test_policy_tracks_its_own_containers(policy):
    p, _ = policy
    cid = "a" * 64
    p.remember(cid, "saf-sbx-one")
    assert p.check("POST", f"/containers/{cid}/start", {}) == "start"
    assert p.check("POST", f"/containers/{cid[:12]}/wait", {}) == "wait"
    output = {"stream": "1", "stdout": "1", "stderr": "1"}
    assert p.check("POST", f"/containers/{cid}/attach", output) == "attach"
    for params in ({**output, "stdin": "1"}, {**output, "logs": "1"}, {}):
        with pytest.raises(Denied, match="attach"):
            p.check("POST", f"/containers/{cid}/attach", params)
    with pytest.raises(Denied):
        p.check("GET", f"/containers/{cid}/logs", {"stdout": "1"})
    with pytest.raises(Denied):
        p.check("POST", f"/containers/{cid[:4]}/start", {})  # short prefixes match too much
    assert p.names_for(cid) == ["saf-sbx-one"]
    p.forget(cid)
    with pytest.raises(Denied):
        p.check("POST", f"/containers/{cid}/start", {})


# ---- staging ----------------------------------------------------------------


def test_stager_copies_without_following_links(tmp_path):
    jobs, stage = tmp_path / "jobs", tmp_path / "stage"
    (jobs / "job" / "sandbox").mkdir(parents=True)
    (jobs / "job" / "sandbox" / "main.py").write_text("print(1)")
    (jobs / "job" / "sandbox" / "out").symlink_to("/etc")
    (jobs / "evil").symlink_to("/")
    s = Stager(jobs, stage)
    s.reset()

    copy = Path(s.stage("saf-sbx-a", 0, str(jobs / "job" / "sandbox")))
    assert copy.is_relative_to(stage)
    assert (copy / "main.py").read_text() == "print(1)"
    assert not (copy / "out").exists()  # links are dropped

    with pytest.raises(Denied):
        s.stage("saf-sbx-a", 1, str(jobs / "evil"))
    with pytest.raises(Denied):
        s.stage("saf-sbx-a", 2, str(jobs / "evil" / "etc"))  # a link midway is refused too
    s.remove("saf-sbx-a")
    assert not (stage / "saf-sbx-a").exists()


def test_stager_caps_size(tmp_path):
    jobs = tmp_path / "jobs"
    (jobs / "j").mkdir(parents=True)
    (jobs / "j" / "big").write_bytes(b"0" * 4096)
    s = Stager(jobs, tmp_path / "stage", max_bytes=1024)
    s.reset()
    with pytest.raises(Denied, match="too large"):
        s.stage("saf-sbx-b", 0, str(jobs / "j"))


async def test_proxy_forwards_staged_binds_and_refuses_the_rest(tmp_path, policy):
    p, jobs = policy
    script = jobs / "job1" / "sandbox"
    script.mkdir(parents=True)
    (script / "main.py").write_text("print(1)")
    seen = []

    def docker(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/containers/create"):
            return httpx.Response(201, json={"Id": "c" * 64, "Warnings": []})
        return httpx.Response(204)

    cfg = compose_config(tmp_path)
    app = create_proxy(cfg, p, str(tmp_path / "stage"), transport=httpx.MockTransport(docker))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://d"
        ) as c:
            r = await c.post(
                "/containers/create",
                params={"name": "saf-sbx-x1"},
                json=create_body(p.sandbox, "runsc", script, []),
            )
            assert r.status_code == 201
            sent = json.loads(seen[-1].content)
            src = sent["HostConfig"]["Binds"][0].split(":")[0]
            assert src.startswith(str(tmp_path / "stage"))
            assert (Path(src) / "main.py").read_text() == "print(1)"

            bad = create_body(p.sandbox, "runsc", script, [])
            bad["HostConfig"]["Privileged"] = True
            r = await c.post("/containers/create", params={"name": "saf-sbx-x2"}, json=bad)
            assert r.status_code == 403 and "denied by SAF Docker proxy" in r.text
            assert (await c.get("/containers/json")).status_code == 403

            # A second create with a name in use must not touch the first one's copies.
            r = await c.post(
                "/containers/create",
                params={"name": "saf-sbx-x1"},
                json=create_body(p.sandbox, "runsc", script, []),
            )
            assert r.status_code == 403 and Path(src).exists()

            r = await c.delete(f"/containers/{'c' * 64}", params={"force": "1"})
            assert r.status_code == 204
            assert not Path(src).exists()
    assert len(seen) == 2  # create and delete only


async def test_proxy_denials_never_delete_outside_the_stage(tmp_path, policy):
    p, _ = policy
    victim = tmp_path / "audit-victim"
    victim.mkdir()
    (victim / "gateway.jsonl").write_text("{}")
    cfg = compose_config(tmp_path)
    app = create_proxy(
        cfg,
        p,
        str(tmp_path / "stage"),
        transport=httpx.MockTransport(lambda r: httpx.Response(204)),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://d"
        ) as c:
            for name in ("../audit-victim", str(victim), "saf-sbx-../../audit-victim"):
                for method, path in (("GET", "/x"), ("POST", "/containers/create")):
                    r = await c.request(method, path, params={"name": name})
                    assert r.status_code == 403
    assert (victim / "gateway.jsonl").exists()
    with pytest.raises(ValueError):
        Stager(tmp_path, tmp_path / "stage").remove("../audit-victim")


async def test_proxy_refuses_repeated_query_keys(tmp_path, policy):
    p, _ = policy
    seen = []

    def docker(request):
        seen.append(request)
        return httpx.Response(200)

    cfg = compose_config(tmp_path)
    app = create_proxy(cfg, p, str(tmp_path / "stage"), transport=httpx.MockTransport(docker))
    name, _, tag = p.sandbox.image.partition(":")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://d"
        ) as c:
            r = await c.post(f"/images/create?fromImage=attacker/img&fromImage={name}&tag={tag}")
            assert r.status_code == 403 and "repeated" in r.text
            r = await c.post("/containers/create?name=saf-sbx-a&name=saf-sbx-b", json={})
            assert r.status_code == 403 and "repeated" in r.text
    assert seen == []


# ---- usage and budgets ------------------------------------------------------


def test_usage_meter_reads_json_and_streams():
    m = UsageMeter()
    m.feed(json.dumps({"usage": {"input_tokens": 10, "output_tokens": 5}}).encode())
    assert m.finish() == (10, 5)

    m = UsageMeter()
    m.feed(b'event: message_start\ndata: {"message": {"usage": {"input_tokens": 12, "outp')
    m.feed(b'ut_tokens": 1}}}\n\nevent: message_delta\ndata: {"usage": {"output_tokens": 40}}\n\n')
    assert m.finish() == (12, 40)

    m = UsageMeter()
    m.feed(
        json.dumps(
            {
                "usageMetadata": {
                    "promptTokenCount": 3,
                    "candidatesTokenCount": 4,
                    "thoughtsTokenCount": 2,
                }
            }
        ).encode()
    )
    assert m.finish() == (3, 6)


def test_budget_limits():
    b = Budget(BudgetConfig(session_requests=2, session_tokens=100, total_tokens=150))
    assert b.check("s1") is None and b.check("s1") is None
    assert "model call budget" in b.check("s1")
    assert b.check("s2") is None
    b.add("s2", 120)
    assert "token budget" in b.check("s2")
    b.add("s3", 40)
    assert "total token budget" in b.check("s4")


# ---- egress -----------------------------------------------------------------


def test_host_allowlist():
    allow = ["example.com", "*.pypi.org"]
    assert host_allowed("example.com", allow)
    assert host_allowed("EXAMPLE.com.", allow)
    assert host_allowed("files.pypi.org", allow)
    assert not host_allowed("pypi.org.evil.net", allow)
    assert not host_allowed("evilexample.com", allow)
    assert not host_allowed("sub.example.com", allow)


@pytest.mark.parametrize(
    "addr, public",
    [
        ("93.184.215.14", True),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("169.254.169.254", False),
        ("172.17.0.1", False),
        ("::1", False),
        ("fd00::1", False),
        ("::ffff:127.0.0.1", False),
        ("100.64.0.1", False),
    ],
)
def test_private_addresses_are_refused(addr, public):
    assert address_is_public(addr) is public


async def test_egress_proxy_refusals(sock_dir):
    proxy = EgressProxy(
        EgressConfig(allow=["localhost", "example.com"]),
        AuditLog(AuditConfig(sink="none"), "gateway"),
    )
    sock = sock_dir / "e.sock"
    server = await proxy.serve(sock)

    async def connect(line: str) -> str:
        r, w = await asyncio.open_unix_connection(str(sock))
        w.write(line.encode())
        await w.drain()
        status = (await r.readline()).decode()
        w.close()
        return status

    try:
        assert " 403 " in await connect("CONNECT evil.net:443 HTTP/1.1\r\n\r\n")
        assert " 403 " in await connect("CONNECT example.com:80 HTTP/1.1\r\n\r\n")
        assert " 405 " in await connect("GET http://example.com/ HTTP/1.1\r\n\r\n")
        # Allowed by name, but resolves to loopback: refused.
        assert " 403 " in await connect("CONNECT localhost:443 HTTP/1.1\r\n\r\n")
    finally:
        server.close()
        await server.wait_closed()


# ---- client API ----------------------------------------------------------


async def test_client_api_checks_token_and_session_ids(tmp_path):
    def agent(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"session_id": "abc", "path": request.url.path})

    app = create_client_app(
        tmp_path / "agent.sock",
        AuditLog(AuditConfig(sink="none"), "gateway"),
        Budget(BudgetConfig()),
        token="t0ken",
        transport=httpx.MockTransport(agent),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://g") as c:
        assert (await c.post("/v1/sessions")).status_code == 401
        bad = {"authorization": "Bearer nope"}
        assert (await c.post("/v1/sessions", headers=bad)).status_code == 401
        ok = {"authorization": "Bearer t0ken"}
        r = await c.post("/v1/sessions", headers=ok)
        assert r.status_code == 200 and r.json()["session_id"] == "abc"
        r = await c.post("/v1/sessions/..%2f..%2fhealth/messages", headers=ok, json={})
        assert r.status_code in (400, 404)
        r = await c.get("/v1/sessions/abc/usage", headers=ok)
        assert r.json()["session_requests"] == 0


@pytest.mark.parametrize(
    "host, origin, status",
    [
        ("127.0.0.1:8080", None, 200),
        ("localhost:8080", None, 200),
        ("[::1]:8080", None, 200),
        ("192.168.1.5:8080", None, 200),
        ("localhost:8080", "http://localhost:8080", 200),
        # A page that points its own name at 127.0.0.1 (DNS rebinding).
        ("evil.example:8080", "http://evil.example:8080", 403),
        ("evil.example:8080", None, 403),
        ("127.0.0.1.evil.example", None, 403),
        ("evil.localhost:8080", "http://evil.localhost:8080", 403),
        # A page on another site, or in a sandboxed frame.
        ("127.0.0.1:8080", "https://evil.example", 403),
        ("127.0.0.1:8080", "http://localhost:3000", 403),
        ("127.0.0.1:8080", "null", 403),
    ],
)
async def test_client_api_without_token_refuses_web_pages(tmp_path, host, origin, status):
    def agent(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"session_id": "abc"})

    async def post(token: str | None) -> int:
        app = create_client_app(
            tmp_path / "agent.sock",
            AuditLog(AuditConfig(sink="none"), "gateway"),
            Budget(BudgetConfig()),
            token=token,
            transport=httpx.MockTransport(agent),
        )
        headers = {"host": host, "authorization": f"Bearer {token}"}
        if origin:
            headers["origin"] = origin
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as c:
            return (await c.post("/v1/sessions", headers=headers)).status_code

    assert await post(None) == status
    assert await post("t0ken") == 200  # the token already keeps web pages out


# ---- generated stack ------------------------------------------------------


def test_render_isolates_services(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-render-test")
    raw = {
        "profile": "compose",
        "agent": MODEL,
        "sandbox": True,
        "gateway": {"egress": {"allow": ["example.com"]}},
    }
    config = parse_config(raw, base_dir=tmp_path).config
    rendered = render(config, raw, tmp_path / ".saf")
    compose = yaml.safe_load(rendered.compose_file.read_text())
    services = compose["services"]
    assert set(services) == {"init", "gateway", "agent", "executor", "docker-proxy"}

    for name, svc in services.items():
        assert svc.get("privileged") is not True
        if name == "init":
            continue
        assert svc["read_only"] is True
        assert svc["cap_drop"] == ["ALL"] and not svc.get("cap_add")
        assert "no-new-privileges:true" in svc["security_opt"]
        assert any(o.startswith("seccomp=") for o in svc["security_opt"])
        if name != "docker-proxy":
            assert svc["user"] != "0:0"

    # Only the gateway has a network and the keys; only the proxy has Docker.
    for name in ("agent", "executor", "docker-proxy"):
        assert services[name]["network_mode"] == "none"
        assert not services[name].get("secrets")
    assert services["gateway"]["networks"] == ["egress"]
    assert services["gateway"]["secrets"]
    with_docker = [
        n for n, s in services.items() if any("docker.sock:" in v for v in s.get("volumes", []))
    ]
    assert with_docker == ["docker-proxy"]
    assert services["gateway"]["ports"][0].startswith("127.0.0.1:")

    # The key is in a 0600 secret file, not in the compose file or the resolved config.
    assert "sk-render-test" not in rendered.compose_file.read_text()
    assert "sk-render-test" not in (tmp_path / ".saf" / "config.yaml").read_text()
    secret_files = list((tmp_path / ".saf" / "secrets").iterdir())
    assert [f.read_text() for f in secret_files] == ["sk-render-test"]
    assert all(os.stat(f).st_mode & 0o077 == 0 for f in secret_files)
    assert services["agent"]["environment"]["HTTPS_PROXY"] == "http://127.0.0.1:3128"

    # Each service mounts only its own audit folder; the agent has none.
    audit = tmp_path / ".saf" / "audit"
    for name in ("gateway", "executor", "docker-proxy"):
        vols = [v for v in services[name]["volumes"] if str(audit) in v]
        assert vols == [f"{audit / name}:/var/saf/audit"]
    assert not any(str(audit) in v for v in services["agent"]["volumes"])
    # init reaches each one through its own mount, never through the 0750 parent.
    assert f"{audit}:/var/saf/audit" not in services["init"]["volumes"]
    assert f"{audit / 'gateway'}:/var/saf/audit/gateway" in services["init"]["volumes"]

    # The image gets only the package, never the checkout's .env.
    dockerfile = services["gateway"]["build"]["dockerfile_inline"]
    assert "COPY . " not in dockerfile and "COPY src /src/src" in dockerfile


def test_render_twice_after_init_took_the_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    raw = {"profile": "compose", "agent": MODEL, "sandbox": True}
    config = parse_config(raw, base_dir=tmp_path).config
    render(config, raw, tmp_path / ".saf")
    real_stat = Path.stat

    def stat(self, *a, **k):  # as if `init` had chowned these to root
        st = real_stat(self, *a, **k)
        if self.name in ("stage", "docker-proxy"):
            return os.stat_result((st.st_mode, *st[1:4], os.getuid() + 1, *st[5:]))
        return st

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(os, "chmod", _fail_on_root_owned(os.chmod))
    render(config, raw, tmp_path / ".saf")


def test_a_changed_config_or_key_replaces_the_services_that_read_it(tmp_path, monkeypatch):
    def labels(key="sk-x", **sandbox):
        monkeypatch.setenv("ANTHROPIC_API_KEY", key)
        raw = {"profile": "compose", "agent": MODEL, "sandbox": sandbox or True}
        config = parse_config(raw, base_dir=tmp_path).config
        services = render(config, raw, tmp_path / ".saf").compose["services"]
        return {n: s["labels"]["saf.inputs"] for n, s in services.items() if "labels" in s}

    first = labels()
    assert set(first) == {"gateway", "agent", "executor", "docker-proxy"}
    assert labels() == first  # nothing changed, so nothing restarts
    rotated = labels(key="sk-y")
    assert [n for n in first if rotated[n] != first[n]] == ["gateway"]
    edited = labels(packages=["six"])
    assert all(edited[n] != first[n] for n in first)


def _fail_on_root_owned(chmod):
    def wrapped(path, mode, *a, **k):
        if Path(path).name in ("stage", "docker-proxy"):
            raise PermissionError(1, "Operation not permitted", str(path))
        return chmod(path, mode, *a, **k)

    return wrapped


def test_services_load_a_config_whose_mounts_only_the_executor_has(tmp_path):
    raw = {
        "profile": "compose",
        "agent": MODEL,
        "sandbox": {"mounts": [{"src": "/nonexistent/data", "dst": "/data"}]},
    }
    from saf.config import ConfigError

    with pytest.raises(ConfigError, match="mount sources"):
        parse_config(raw, base_dir=tmp_path, check_credentials=False)
    parse_config(raw, base_dir=tmp_path, check_credentials=False, check_mounts=False)


def test_secret_files_are_relative_to_the_config(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "token.txt").write_text("tok")
    (proj / "key.txt").write_text("sk")
    monkeypatch.chdir(tmp_path)
    raw = {
        "profile": "compose",
        "agent": MODEL,
        "credentials": {"anthropic": {"file": "key.txt"}},
        "gateway": {"client_token": {"file": "token.txt"}},
    }
    config = parse_config(raw, base_dir=proj).config
    assert config.gateway.client_token.resolve() == "tok"
    assert config.credential_for("anthropic").resolve() == "sk"


async def test_agent_server_drops_idle_sessions(tmp_path):
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    from saf.agent.server import create_app as create_agent_app

    config = compose_config(tmp_path)
    app = create_agent_app(
        config,
        tmp_path / "gw.sock",
        None,
        agent=Agent(TestModel()),
        max_sessions=2,
        idle_timeout=3600,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://a") as c:
        ids = [(await c.post("/sessions")).json()["session_id"] for _ in range(2)]
        await c.post(f"/sessions/{ids[1]}/messages", json={"prompt": "hi"})
        # Full: the least recently used session makes room instead of a 429.
        r = await c.post("/sessions")
        assert r.status_code == 200
        assert (
            await c.post(f"/sessions/{ids[0]}/messages", json={"prompt": "x"})
        ).status_code == 404
        assert (
            await c.post(f"/sessions/{ids[1]}/messages", json={"prompt": "x"})
        ).status_code == 200


def test_cluster_render_gives_gateways_a_client_token_agents_never_see(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-render-test")
    raw = {"profile": "cluster", "agent": MODEL, "sandbox": True}
    config = parse_config(raw, base_dir=tmp_path).config
    rendered = render(config, raw, tmp_path / ".saf")
    services = yaml.safe_load(rendered.compose_file.read_text())["services"]
    token_file = tmp_path / ".saf" / "secrets" / "saf_client_token"
    assert token_file.exists()
    first = token_file.read_text()
    for name, svc in services.items():
        if name.startswith("gateway-"):
            assert "saf_client_token" in svc["secrets"]
        else:
            assert "saf_client_token" not in svc.get("secrets", []), name
    resolved = yaml.safe_load((tmp_path / ".saf" / "config.yaml").read_text())
    assert resolved["gateway"]["client_token"] == {"file": "/run/secrets/saf_client_token"}
    render(config, raw, tmp_path / ".saf")
    assert token_file.read_text() == first  # reused by later runs


def test_usage_meter_reads_only_the_providers_usage():
    m = UsageMeter()
    fake = {"usage": {"output_tokens": 999}, "output_tokens": 999}
    reply = {
        "content": [{"type": "tool_use", "input": fake}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    m.feed(json.dumps(reply).encode())
    assert m.finish(4000) == (10, 5)


def test_usage_meter_estimates_a_stream_without_usage():
    m = UsageMeter()
    for word in ("Hello", " there", " you"):
        m.feed(f'data: {{"choices": [{{"delta": {{"content": "{word}"}}}}]}}\n\n'.encode())
    m.feed(b"data: [DONE]\n\n")
    tokens_in, tokens_out = m.finish(4000)
    assert tokens_in == 1000 and 3 <= tokens_out <= 10


def test_usage_meter_estimates_a_stream_that_was_cut_off():
    m = UsageMeter()
    m.feed(b'data: {"message": {"usage": {"input_tokens": 12, "output_tokens": 1}}}\n\n')
    m.feed(b'data: {"delta": {"text": "' + b"x" * 400 + b'"}}\n\n')
    assert m.finish(4000, complete=False) == (12, 100)


def test_hanging_up_early_still_counts(tmp_path, sock_dir):
    """The agent closes a stream before the usage at its end arrives."""
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse

    from saf.gateway import create_app

    upstream = FastAPI()

    @upstream.post("/chat/completions")
    async def chat():
        async def events():
            for _ in range(200):
                yield b'data: {"choices": [{"delta": {"content": "word "}}]}\n\n'
                await asyncio.sleep(0.02)

        return StreamingResponse(events(), media_type="text/event-stream")

    port, sock = free_port(), sock_dir / "g.sock"
    config = parse_config(
        {
            "agent": {"model": "acme:x"},
            "gateway": {
                "audit": {"path": str(tmp_path)},
                "upstreams": {"acme": {"url": f"http://127.0.0.1:{port}", "requires_key": False}},
            },
        },
        base_dir=tmp_path,
    ).config
    app = create_app(config)
    with ServerThread(upstream, port=port), ServerThread(app, uds=str(sock)):
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock))) as c:
            with c.stream("POST", "http://g/llm/acme/chat/completions", json={"p": "x" * 400}) as r:
                next(r.iter_bytes())
        deadline = time.monotonic() + 5
        while not app.state.budget.total_tokens and time.monotonic() < deadline:
            time.sleep(0.05)
    assert app.state.budget.total_tokens > 100
    assert "llm.request" in (tmp_path / "gateway.jsonl").read_text()


async def test_embeddings_are_not_counted_as_written_text(tmp_path):
    from saf.gateway import create_app

    reply = {
        "data": [{"object": "embedding", "index": 0, "embedding": "A" * 8192}],
        "usage": {"prompt_tokens": 5, "total_tokens": 5},
    }
    config = parse_config(
        {
            "agent": {"model": "acme:x"},
            "gateway": {
                "audit": {"sink": "none"},
                "upstreams": {"acme": {"url": "http://up", "requires_key": False}},
            },
        },
        base_dir=tmp_path,
    ).config
    upstream = httpx.MockTransport(lambda request: httpx.Response(200, json=reply))
    app = create_app(config, transport=upstream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://g") as c:
        r = await c.post("/llm/acme/embeddings", json={"input": "hi"})
    assert r.status_code == 200 and app.state.budget.total_tokens == 5


# ---- sandbox output ---------------------------------------------------------


def test_demux_keeps_the_start_of_each_stream():
    raw = b"".join(
        bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data
        for stream, data in [(1, b"first "), (2, b"oops"), (1, b"second"), (1, b"")]
    )
    for size in (1, 3, 7, len(raw)):  # frames can be split anywhere
        out = Demux(limit=8)
        for i in range(0, len(raw), size):
            out.feed(raw[i : i + size])
        assert (out.streams[1].text(), out.streams[1].cut) == ("first se", True)
        assert (out.streams[2].text(), out.streams[2].cut) == ("oops", False)


@requires_docker
async def test_large_output_keeps_its_start_and_says_it_was_cut(tmp_path):
    config = compose_config(
        tmp_path, sandbox={"allow_runc": True, "runtime": "runc", "limits": {"output": "64KiB"}}
    )
    backend = DockerEngineBackend(config.sandbox, "/var/run/docker.sock")
    script = tmp_path / "s"
    script.mkdir(mode=0o755)
    code = "print('FIRST')\nfor i in range(60000): print('x' * 20, i)\n"
    (script / "main.py").write_text(code)
    os.chmod(tmp_path, 0o755)
    result = await backend.run(script, [])
    assert result.stdout.startswith("FIRST\n") and len(result.stdout) == 64 * 1024
    assert result.stdout_truncated and result.exit_code == 0
    (script / "main.py").write_text("import sys; print('out'); print('err', file=sys.stderr)")
    result = await backend.run(script, [])
    assert (result.stdout, result.stderr, result.stdout_truncated) == ("out\n", "err\n", False)


# ---- failures people should hear about --------------------------------------


async def test_a_sandbox_that_cannot_start_is_reported_and_logged(tmp_path):
    class Broken:
        def describe(self):
            return {}

        async def prepare(self):
            pass

        async def run(self, *_):
            raise SandboxUnavailable("cannot create sandbox: no space in /srv/secret-path")

    config = compose_config(tmp_path)
    app = create_executor(config, Executor(config, backend=Broken()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://e") as c:
        r = await c.post("/jobs", json={"code": "1", "session_id": "s1"})
    assert r.status_code == 503 and "could not start" in r.json()["error"]
    assert "secret-path" not in r.text  # the agent sees no details
    record = json.loads((tmp_path / "audit" / "executor.jsonl").read_text().splitlines()[-1])
    assert record["event"] == "job.failed" and "no space" in record["error"]
    assert record["session_id"] == "s1"


def test_up_checks_for_gvisor_before_building(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from saf import cli
    from saf.sandbox import docker

    async def only_runc(*_):
        return ["runc"]

    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(docker, "docker_runtimes", only_runc)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"profile": "compose", "agent": MODEL, "sandbox": True}))
    result = CliRunner().invoke(cli.app, ["up", str(path)])
    assert result.exit_code == 1
    assert "gVisor is required" in result.output and "allow_runc" in result.output
    assert not (tmp_path / ".saf").exists()


def test_container_logs_can_be_left_to_docker(tmp_path):
    raw = {"profile": "compose", "agent": {"model": "anthropic:x"}, "credentials": {}}
    keyless = {"gateway": {"upstreams": {"anthropic": {"requires_key": False}}}}
    for logs, limited in ((None, True), ({"logs": False}, False)):
        data = {**raw, **keyless, **({"compose": logs} if logs else {})}
        config = parse_config(data, base_dir=tmp_path, check_credentials=False).config
        services = render(config, data).compose["services"]
        assert all(("logging" in s) == limited for s in services.values())


@pytest.mark.parametrize("size", [0, -1, "1k"])
def test_a_log_size_docker_would_refuse_is_a_config_error(tmp_path, size):
    data = {"profile": "compose", "agent": MODEL, "compose": {"logs": {"max_size": size}}}
    with pytest.raises(ConfigError, match="max_size must be at least"):
        parse_config(data, base_dir=tmp_path, check_credentials=False)
