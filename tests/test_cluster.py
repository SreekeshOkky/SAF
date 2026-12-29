"""Phase 3: shared state and the job bus in Redis, stateless gateway and agent nodes."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time

import httpx
import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from redis.asyncio import Redis

from saf.agent.link import Link
from saf.audit import AuditLog
from saf.cluster.agent import create_agent_node
from saf.cluster.bus import JobBus, Worker
from saf.cluster.client import create_cluster_client_app
from saf.cluster.store import RedisBudget, RedisState
from saf.config import parse_config
from saf.config.models import AuditConfig, BudgetConfig
from saf.gateway import create_app
from saf.gateway.app import JobTimeout
from saf.outputs import OutputStore

from .conftest import ServerThread, free_port

pytestmark = pytest.mark.skipif(shutil.which("redis-server") is None, reason="needs redis-server")
NODE = "node-token-for-tests"


@pytest.fixture(scope="module")
def redis_url():
    port = free_port()
    proc = subprocess.Popen(
        ["redis-server", "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if subprocess.run(["redis-cli", "-p", str(port), "ping"], capture_output=True).stdout:
            break
        time.sleep(0.1)
    yield f"redis://127.0.0.1:{port}/0"
    proc.terminate()
    proc.wait()


@pytest.fixture
async def redis(redis_url):
    r = Redis.from_url(redis_url)
    await r.flushdb()
    yield r
    await r.aclose()


def cluster_config(tmp_path, **extra):
    data = {
        "profile": "cluster",
        "agent": {"model": "anthropic:claude-sonnet-5-5"},
        "sandbox": True,
        "gateway": {"audit": {"sink": "none"}, "budgets": {"session_requests": 3}},
        **extra,
    }
    return parse_config(data, base_dir=tmp_path, check_credentials=False).config


# ---- shared state -------------------------------------------------------------


async def test_state_is_shared_between_nodes(redis):
    a, b = RedisState(redis), RedisState(redis)
    await a.add("s1")
    assert await b.known("s1") and not await b.known("nope")
    call = {"id": "c1", "tool": "github_comment", "args": {"body": "hi"}}
    await a.expect("s1", [call])
    assert await b.waiting("s1") == {"c1"}
    assert await b.decide("s1", {"other": True}) is not None
    assert await b.decide("s1", {"c1": True}) is None
    assert not await a.consume("s1", "c1", "github_comment", {"body": "changed"})
    # Two nodes race for one approval: exactly one wins.
    results = await asyncio.gather(
        a.consume("s1", "c1", "github_comment", {"body": "hi"}),
        b.consume("s1", "c1", "github_comment", {"body": "hi"}),
    )
    assert sorted(results) == [False, True]
    await a.end("s1")
    assert not await b.known("s1")


async def test_budget_is_shared_and_atomic(redis):
    budgets = [RedisBudget(redis, BudgetConfig(session_requests=5)) for _ in range(3)]
    results = await asyncio.gather(*(budgets[i % 3].check("s") for i in range(12)))
    assert results.count(None) == 5
    await budgets[0].add("s", 70)
    snap = await budgets[1].snapshot("s")
    assert snap == {"session_tokens": 70, "session_requests": 5, "total_tokens": 70}
    capped = RedisBudget(redis, BudgetConfig(total_tokens=100))
    await capped.add("t", 100)
    assert "total token budget" in await capped.check("u")


# ---- job bus ---------------------------------------------------------------------


async def test_jobs_spread_over_executors(redis):
    ran: list[str] = []

    def runner(name):
        async def run(job):
            ran.append(name)
            await asyncio.sleep(0.05)
            return {"exit_code": 0, "stdout": job["code"].upper()}

        return run

    workers = [Worker(redis, runner(f"w{i}"), consumer=f"w{i}", concurrency=2) for i in range(3)]
    tasks = [asyncio.create_task(w.serve()) for w in workers]
    bus = JobBus(redis)
    await bus.ensure_group()
    try:
        results = await asyncio.gather(*(bus.submit({"code": f"j{i}"}, 10) for i in range(12)))
        assert sorted(r["stdout"] for r in results) == sorted(f"J{i}" for i in range(12))
        assert len(set(ran)) > 1  # more than one executor did work
    finally:
        for w in workers:
            w.stopping.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 10)


async def test_job_of_a_dead_executor_is_taken_over(redis, monkeypatch):
    import saf.cluster.bus as bus_mod

    monkeypatch.setattr(bus_mod, "CLAIM_CHECK", 0.2)
    bus = JobBus(redis)
    await bus.ensure_group()
    # An executor reads the job and dies before answering.
    await redis.xadd(bus.stream, {"job": json.dumps({"job_id": "j1", "code": "x"})})
    await redis.xreadgroup("executors", "dead", {bus.stream: ">"}, count=1)

    async def run(job):
        return {"exit_code": 0, "stdout": "rescued"}

    worker = Worker(redis, run, consumer="alive", claim_idle=0.5)
    task = asyncio.create_task(worker.serve())
    try:
        got = await redis.blpop([bus.result_key("j1")], timeout=10)
        assert json.loads(got[1])["stdout"] == "rescued"
    finally:
        worker.stopping.set()
        await asyncio.wait_for(task, 10)


async def test_submit_times_out_without_executors(redis):
    bus = JobBus(redis)
    with pytest.raises(JobTimeout):
        await bus.submit({"code": "x"}, timeout=1)


# ---- gateway internal API ------------------------------------------------------------


async def gw(app, method, path, **kw):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://g") as c:
        return await c.request(method, path, **kw)


async def test_internal_api_needs_node_token_and_known_session(tmp_path, redis):
    config = cluster_config(tmp_path, approvals={"ask": ["run_python"]})
    state = RedisState(redis)
    jobs = []

    class FakeBus:
        async def submit(self, job, timeout):
            jobs.append(job)
            return {"exit_code": 0, "stdout": "ok"}

    app = create_app(
        config,
        keys={"anthropic": "k"},
        state=state,
        budget=RedisBudget(redis, config.gateway.budgets),
        bus=FakeBus(),
        node_token=NODE,
    )
    await state.add("s1")
    code = {"code": "print(1)"}
    good = {"x-saf-node-token": NODE, "x-saf-session": "s1", "x-saf-tool-call": "c1"}
    assert (await gw(app, "POST", "/jobs", json=code, headers={})).status_code == 401
    r = await gw(app, "POST", "/jobs", json=code, headers={**good, "x-saf-session": "x"})
    assert r.status_code == 403
    r = await gw(app, "POST", "/jobs", json=code, headers=good)
    assert r.status_code == 403 and "approval" in r.text  # run_python needs approval here
    await state.expect("s1", [{"id": "c1", "tool": "run_python", "args": code}])
    await state.decide("s1", {"c1": True})
    r = await gw(app, "POST", "/jobs", json=code, headers=good)
    assert r.status_code == 200 and jobs == [{"code": "print(1)", "session_id": "s1"}]
    r = await gw(
        app, "POST", "/llm/anthropic/v1/messages", json={}, headers={"x-saf-session": "s1"}
    )
    assert r.status_code == 401


# ---- a whole turn across two gateway nodes and a stateless agent ---------------------


def code_model():
    def respond(messages, info: AgentInfo) -> ModelResponse:
        last = messages[-1].parts[-1]
        if getattr(last, "part_kind", "") == "tool-return":
            return ModelResponse(parts=[TextPart(f"tool said: {last.content}")])
        prompt = last.content
        return ModelResponse(
            parts=[ToolCallPart("run_python", {"code": prompt}, tool_call_id=f"call-{prompt}")]
        )

    return FunctionModel(respond)


async def test_session_moves_between_gateway_nodes(tmp_path, redis_url, redis):
    config = cluster_config(tmp_path, approvals={"ask": ["run_python"]})

    async def run(job):
        return {"exit_code": 0, "stdout": f"ran {job['code']}", "stderr": ""}

    worker = Worker(Redis.from_url(redis_url), run, consumer="w1")
    worker_task = asyncio.create_task(worker.serve())

    # Two gateway nodes: internal API (for the agent) and client API each.
    gateway_ports = [free_port(), free_port()]
    agent_port = free_port()
    nodes = []
    for port in gateway_ports:
        # Each server runs its own event loop, so each gets its own Redis client.
        r1, r2 = Redis.from_url(redis_url), Redis.from_url(redis_url)
        internal = create_app(
            config,
            keys={"anthropic": "k"},
            state=RedisState(r1),
            budget=RedisBudget(r1, config.gateway.budgets),
            bus=JobBus(r1),
            node_token=NODE,
        )
        public = create_cluster_client_app(
            RedisState(r2),
            RedisBudget(r2, config.gateway.budgets),
            AuditLog(AuditConfig(sink="none"), "g"),
            f"http://127.0.0.1:{agent_port}",
            NODE,
        )
        nodes.append((internal, public, port))

    from saf.agent.builder import build_agent

    link = Link(url=f"http://127.0.0.1:{gateway_ports[1]}", token=NODE)
    agent = build_agent(config, link, link, model=code_model())
    agent_app = create_agent_node(config, link, NODE, agent=agent)

    with (
        ServerThread(nodes[0][0], port=free_port()),
        ServerThread(nodes[1][0], port=gateway_ports[1]),  # the agent's gateway
        ServerThread(nodes[0][1], port=gateway_ports[0]),  # client API, node A
        ServerThread(nodes[1][1], port=(public_b := free_port())),  # client API, node B
        ServerThread(agent_app, port=agent_port),
    ):
        a = httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_ports[0]}", timeout=30)
        b = httpx.AsyncClient(base_url=f"http://127.0.0.1:{public_b}", timeout=30)
        sid = (await a.post("/v1/sessions")).json()["session_id"]
        r = await b.post(f"/v1/sessions/{sid}/messages", json={"prompt": "one"})
        assert r.json()["status"] == "needs_approval", r.text
        call = r.json()["approvals"][0]
        assert call == {"id": "call-one", "tool": "run_python", "args": {"code": "one"}}
        # Approve on the other node; the job runs on the executor pool.
        r = await a.post(f"/v1/sessions/{sid}/approvals", json={"decisions": {"call-one": True}})
        assert r.json() == {**r.json(), "status": "done"}
        assert "ran one" in r.json()["output"]
        # History survived the hop: a second turn on node B still sees the first.
        r = await b.post(f"/v1/sessions/{sid}/messages", json={"prompt": "two"})
        assert r.json()["status"] == "needs_approval"
        hist, _, _ = await RedisState(redis).load(sid)
        assert b"ran one" in hist
        r = await b.post(f"/v1/sessions/{sid}/approvals", json={"decisions": {"call-two": False}})
        assert r.json()["status"] == "done"
        await a.delete(f"/v1/sessions/{sid}")
        r = await b.post(f"/v1/sessions/{sid}/messages", json={"prompt": "three"})
        assert r.status_code == 404
        await a.aclose()
        await b.aclose()
    worker.stopping.set()
    await asyncio.wait_for(worker_task, 10)


async def test_agent_node_needs_node_token(tmp_path):
    config = cluster_config(tmp_path)
    link = Link(url="http://127.0.0.1:1", token=NODE)
    app = create_agent_node(config, link, NODE, agent=object())  # never called
    r = await gw(app, "POST", "/turn", json={"session_id": "s", "prompt": "hi"})
    assert r.status_code == 401
    r = await gw(
        app,
        "POST",
        "/turn",
        json={"session_id": "s", "prompt": "hi", "history": "nope"},
        headers={"x-saf-node-token": NODE},
    )
    assert r.status_code == 400


# ---- review fixes ----------------------------------------------------------------


def _client_app(redis, handler, outputs=None):
    return create_cluster_client_app(
        RedisState(redis),
        RedisBudget(redis, BudgetConfig()),
        AuditLog(AuditConfig(sink="none"), "g"),
        "http://agent",
        NODE,
        transport=httpx.MockTransport(handler),
        outputs=outputs,
    )


async def test_a_failed_turn_still_names_its_files(tmp_path, redis):
    store = OutputStore(tmp_path, 1 << 20)

    def agent(request):
        store.save(json.loads(request.content)["session_id"], [("chart.png", b"png")])
        return httpx.Response(502, json={"error": "model down"})

    app = _client_app(redis, agent, store)
    sid = (await gw(app, "POST", "/v1/sessions")).json()["session_id"]
    r = await gw(app, "POST", f"/v1/sessions/{sid}/messages", json={"prompt": "x"})
    assert r.status_code == 502 and r.json()["error"] == "model down"
    assert [f["path"].partition("/")[2] for f in r.json()["files"]] == ["chart.png"]


PENDING = [{"id": "c1", "tool": "github_comment", "args": {"body": "hi"}}]


async def test_failed_approval_turn_can_be_retried(redis):
    """A failing agent call after an approval must leave the calls waiting, not wedged."""
    answers = [
        httpx.Response(
            200,
            json={"reply": {"status": "needs_approval"}, "history": "[]", "pending": PENDING},
        ),
        httpx.Response(502, json={"error": "model down"}),
        httpx.Response(200, json={"reply": {"status": "done"}, "history": "[]", "pending": []}),
    ]
    app = _client_app(redis, lambda req: answers.pop(0))
    sid = (await gw(app, "POST", "/v1/sessions")).json()["session_id"]
    r = await gw(app, "POST", f"/v1/sessions/{sid}/messages", json={"prompt": "x"})
    assert r.json()["status"] == "needs_approval"
    r = await gw(app, "POST", f"/v1/sessions/{sid}/approvals", json={"decisions": {"c1": True}})
    assert r.status_code == 502
    assert await RedisState(redis).waiting(sid) == {"c1"}  # back to waiting, not approved
    r = await gw(app, "POST", f"/v1/sessions/{sid}/approvals", json={"decisions": {"c1": True}})
    assert r.status_code == 200 and r.json()["status"] == "done"


async def test_expired_approvals_do_not_lock_the_session(tmp_path, redis):
    config = cluster_config(tmp_path, approvals={"ask": ["run_python"]})
    from saf.agent.builder import build_agent

    link = Link(url="http://127.0.0.1:1", token=NODE)
    agent = create_agent_node(
        config, link, NODE, agent=build_agent(config, link, link, model=code_model())
    )
    state = RedisState(redis)
    app = create_cluster_client_app(
        state,
        RedisBudget(redis, BudgetConfig()),
        AuditLog(AuditConfig(sink="none"), "g"),
        "http://agent",
        NODE,
        transport=httpx.ASGITransport(app=agent),
    )
    sid = (await gw(app, "POST", "/v1/sessions")).json()["session_id"]
    messages, approvals = f"/v1/sessions/{sid}/messages", f"/v1/sessions/{sid}/approvals"
    r = await gw(app, "POST", messages, json={"prompt": "one"})
    assert r.json()["status"] == "needs_approval"
    r = await gw(app, "POST", messages, json={"prompt": "two"})
    assert r.status_code == 409  # still waiting
    await redis.delete(f"saf:appr:{sid}")  # what Redis does when approvals.timeout passes
    r = await gw(app, "POST", approvals, json={"decisions": {"call-one": True}})
    assert r.status_code == 409 and "expired" in r.json()["error"]
    r = await gw(app, "POST", messages, json={"prompt": "two"})
    assert r.status_code == 200 and r.json()["approvals"][0]["id"] == "call-two"
    history, _, _ = await state.load(sid)
    assert b"call-one" not in history  # the abandoned turn is gone


@pytest.mark.parametrize(
    "body", [{"history": "[]"}, {"reply": "x", "history": "[]"}, {"reply": {}, "history": 3}]
)
async def test_malformed_agent_reply_is_a_502(redis, body):
    app = _client_app(redis, lambda req: httpx.Response(200, json=body))
    sid = (await gw(app, "POST", "/v1/sessions")).json()["session_id"]
    r = await gw(app, "POST", f"/v1/sessions/{sid}/messages", json={"prompt": "x"})
    assert r.status_code == 502 and "malformed" in r.json()["error"]


async def test_turn_that_outlives_its_lock_still_answers(redis, monkeypatch):
    import saf.cluster.client as client_mod

    monkeypatch.setattr(client_mod, "TURN_TIMEOUT", 0.0)
    monkeypatch.setattr(client_mod, "LOCK_SLACK", 0.2)

    async def slow(req):
        await asyncio.sleep(0.5)  # the lock expires meanwhile
        return httpx.Response(200, json={"reply": {"status": "done"}, "history": "[]"})

    app = _client_app(redis, slow)
    sid = (await gw(app, "POST", "/v1/sessions")).json()["session_id"]
    r = await gw(app, "POST", f"/v1/sessions/{sid}/messages", json={"prompt": "x"})
    assert r.status_code == 200 and r.json()["status"] == "done"


async def test_running_job_is_not_taken_from_a_live_executor(redis):
    """A job that runs longer than claim_idle stays with its executor while it renews."""
    bus = JobBus(redis)
    await bus.ensure_group()
    ran: list[str] = []

    def runner(name):
        async def run(job):
            ran.append(name)
            await asyncio.sleep(2.0)  # four times claim_idle
            return {"exit_code": 0, "stdout": name}

        return run

    slow = Worker(redis, runner("slow"), consumer="slow", claim_idle=0.5)
    slow_task = asyncio.create_task(slow.serve())
    submitted = asyncio.create_task(bus.submit({"code": "x"}, 10))
    await asyncio.sleep(0.3)  # the slow worker has it
    other = Worker(redis, runner("other"), consumer="other", claim_idle=0.5)
    other_task = asyncio.create_task(other.serve())
    try:
        assert (await submitted)["stdout"] == "slow"
        assert ran == ["slow"]
    finally:
        slow.stopping.set()
        other.stopping.set()
        await asyncio.wait_for(asyncio.gather(slow_task, other_task), 10)


async def test_stale_job_is_claimed_while_the_executor_is_busy(redis, monkeypatch):
    import saf.cluster.bus as bus_mod

    monkeypatch.setattr(bus_mod, "CLAIM_CHECK", 0.2)
    bus = JobBus(redis)
    await bus.ensure_group()
    await redis.xadd(bus.stream, {"job": json.dumps({"job_id": "dead", "code": "x"})})
    await redis.xreadgroup("executors", "dead", {bus.stream: ">"}, count=1)

    async def run(job):
        await asyncio.sleep(0.1)
        return {"exit_code": 0, "stdout": job["job_id"]}

    worker = Worker(redis, run, consumer="busy", claim_idle=0.5, concurrency=4)
    task = asyncio.create_task(worker.serve())

    async def keep_busy():
        for i in range(10_000):
            await redis.xadd(bus.stream, {"job": json.dumps({"job_id": f"b{i}", "code": "y"})})
            await asyncio.sleep(0.05)

    feeder = asyncio.create_task(keep_busy())
    try:
        got = await redis.blpop([bus.result_key("dead")], timeout=10)
        assert got is not None and json.loads(got[1])["stdout"] == "dead"
    finally:
        feeder.cancel()
        worker.stopping.set()
        await asyncio.wait_for(task, 10)


def test_job_wait_covers_a_takeover(tmp_path):
    config = cluster_config(tmp_path, cluster={"job_grace": 30})
    t = config.sandbox.limits.timeout
    # Claimed job_grace after the first executor dies near the end, then a full second run.
    assert config.job_wait >= (t + 60) + config.cluster.job_grace + (t + 60)


async def test_cluster_gateway_needs_its_own_client_token(tmp_path, monkeypatch):
    from saf.cluster.serve import serve_gateway_node

    monkeypatch.setenv("SAF_T_NODE", NODE)
    config = cluster_config(tmp_path, cluster={"node_token": {"env": "SAF_T_NODE"}})
    with pytest.raises(RuntimeError, match="client_token is required"):
        await serve_gateway_node(config, "http://agent")
    config = cluster_config(
        tmp_path,
        cluster={"node_token": {"env": "SAF_T_NODE"}},
        gateway={"audit": {"sink": "none"}, "client_token": {"env": "SAF_T_NODE"}},
    )
    with pytest.raises(RuntimeError, match="must differ"):
        await serve_gateway_node(config, "http://agent")
