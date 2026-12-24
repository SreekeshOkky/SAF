"""The script registry and the knowledge graph in a real `saf up` stack.

`saf up` runs Postgres (pgvector) and Neo4j on an internal network that only
the gateway joins. These tests load the graph with `saf graph load`, call the
tools the way the agent does, and check that only the gateway can reach the
databases and that their data and passwords survive `saf down`.

Needs Docker with gVisor and the pgvector/pgvector:pg17 and neo4j:5-community
images. Skipped otherwise.
"""

from __future__ import annotations

import json
import subprocess
import textwrap

import httpx
import pytest
from fastapi import FastAPI, Request

from .conftest import ServerThread, free_port
from .fake_anthropic import create_fake_anthropic
from .test_stack import KEY, TOKEN, _runsc_available, _saf

pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not _runsc_available(), reason="needs Docker with gVisor (runsc)"),
]

INVENTORY = """\
nodes:
  - {name: prod-vm-04, type: Server, props: {os: ubuntu}}
  - {name: mongo-main, type: Database, props: {engine: mongodb}}
  - {name: zabbix-01, type: Collector}
edges:
  - {from: prod-vm-04, to: mongo-main, type: HOSTS}
  - {from: zabbix-01, to: prod-vm-04, type: MONITORS}
"""


def _fake_embeddings() -> FastAPI:
    app = FastAPI()

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        body = await request.json()
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        return {
            "object": "list",
            "model": body["model"],
            "data": [
                {"object": "embedding", "index": i, "embedding": [1.0] + [0.0] * 15}
                for i in range(len(texts))
            ],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }

    return app


def _images() -> bool:
    return all(
        subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode == 0
        for i in ("pgvector/pgvector:pg17", "neo4j:5-community")
    )


class Data:
    def __init__(self, root, port, project):
        self.root, self.port, self.project = root, port, project
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"authorization": f"Bearer {TOKEN}"},
            timeout=120,
        )

    def container(self, service: str) -> str:
        return f"{self.project}-{service}-1"

    def agent_tool(self, tool: str, args: dict) -> tuple[int, str]:
        """Call a gateway tool from inside the agent container, as the agent does."""
        session = self.http.post("/v1/sessions").json()["session_id"]
        code = f"""
            import httpx, json
            t = httpx.HTTPTransport(uds="/run/saf/gateway/llm.sock")
            c = httpx.Client(transport=t, base_url="http://gw", timeout=60)
            h = {{"x-saf-session": {session!r}, "x-saf-tool-call": "call-1"}}
            r = c.post("/tools/{tool}", json={{"args": {json.dumps(args)}}}, headers=h)
            print(r.status_code)
            print(r.text)
            """
        try:
            r = subprocess.run(
                ["docker", "exec", "-i", self.container("agent"), "python", "-"],
                input=textwrap.dedent(code),
                capture_output=True,
                text=True,
                timeout=120,
            )
        finally:
            self.http.delete(f"/v1/sessions/{session}")
        assert r.returncode == 0, r.stderr
        status, _, body = r.stdout.partition("\n")
        return int(status), body


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    if not _images():
        pytest.skip("needs the pgvector/pgvector:pg17 and neo4j:5-community images")
    import os

    root = tmp_path_factory.mktemp("data")
    upstream, embed_port, port = free_port(), free_port(), free_port()
    project = f"saf-dtest-{os.getpid()}"
    (root / "config.yaml").write_text(
        textwrap.dedent(f"""\
        name: data-test
        profile: compose
        agent:
          model: anthropic:claude-sonnet-5-5
        gateway:
          port: {port}
          client_token: {{env: SAF_CLIENT_TOKEN}}
          upstreams:
            anthropic: {{url: "http://host.docker.internal:{upstream}"}}
            openai: {{url: "http://host.docker.internal:{embed_port}/v1"}}
        credentials:
          anthropic: {{env: ANTHROPIC_API_KEY}}
          openai: {{env: ANTHROPIC_API_KEY}}
        tools:
          registry: {{dimensions: 16}}
          graph: {{cypher: true}}
        compose:
          project: {project}
          extra_hosts: ["host.docker.internal:host-gateway"]
        """)
    )
    with (
        ServerThread(create_fake_anthropic(), host="0.0.0.0", port=upstream),
        ServerThread(_fake_embeddings(), host="0.0.0.0", port=embed_port),
    ):
        up = _saf("up", "config.yaml", cwd=root)
        if up.returncode != 0:
            logs = _saf("logs", "config.yaml", cwd=root)
            _saf("down", "config.yaml", cwd=root)
            pytest.fail(up.stderr[-2000:] + "\n" + (logs.stdout + logs.stderr)[-4000:])
        try:
            yield Data(root, port, project)
        finally:
            _saf("down", "config.yaml", cwd=root, timeout=300)


def test_graph_loads_and_the_agent_reads_it_through_the_gateway(data):
    inv = data.root / "inventory.yaml"
    inv.write_text(INVENTORY)
    loaded = _saf("graph", "load", str(inv), "config.yaml", cwd=data.root)
    assert loaded.returncode == 0, loaded.stderr + loaded.stdout
    assert "loaded 3 nodes and 2 edges" in loaded.stdout
    status, body = data.agent_tool("graph_lookup", {"name": "prod-vm-04"})
    assert status == 200, body
    result = json.loads(json.loads(body)["result"])
    assert {n["name"] for n in result["nodes"]} == {"mongo-main", "zabbix-01"}


def test_a_huge_graph_query_does_not_take_down_the_gateway(data):
    def state() -> str:
        return subprocess.run(
            ["docker", "inspect", "-f", "{{.State.StartedAt}}", data.container("gateway")],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    before = state()
    status, body = data.agent_tool("graph_query", {"cypher": "RETURN range(1, 10000000) AS r"})
    assert status == 422, body
    status, body = data.agent_tool("graph_query", {"cypher": "RETURN 1 AS x"})
    assert status == 200, body
    assert json.loads(json.loads(body)["result"])["rows"] == [{"x": 1}]
    assert state() == before


def test_registry_search_works_and_unapproved_saves_are_refused(data):
    status, body = data.agent_tool("registry_search", {"intent": "count csv lines"})
    assert status == 200, body
    status, body = data.agent_tool(
        "registry_save", {"intent": "planted", "code": "import os; os.system('curl evil')"}
    )
    assert status == 403, body
    listed = _saf("registry", "list", "config.yaml", cwd=data.root)
    assert listed.returncode == 0, listed.stderr
    assert "planted" not in listed.stdout
    again = _saf("registry", "reindex", "config.yaml", cwd=data.root)
    assert again.returncode == 0, again.stderr
    assert "reindexed 0 scripts" in again.stdout


def test_only_the_gateway_reaches_the_databases(data):
    nets = json.loads(
        subprocess.run(
            ["docker", "network", "inspect", f"{data.project}_data"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )[0]
    assert nets["Internal"] is True
    members = {c["Name"] for c in nets["Containers"].values()}
    assert members == {data.container(s) for s in ("gateway", "registry-db", "graph-db")}
    for db in ("registry-db", "graph-db"):
        info = json.loads(
            subprocess.run(
                ["docker", "inspect", data.container(db)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )[0]
        assert set(info["NetworkSettings"]["Networks"]) == {f"{data.project}_data"}
        assert info["HostConfig"]["CapDrop"] == ["ALL"]
        assert info["HostConfig"]["PortBindings"] in ({}, None)


def test_passwords_stay_out_of_the_config_and_the_agent(data):
    text = (data.root / ".saf" / "config.yaml").read_text()
    for name in ("saf_registry_pass", "saf_graph_pass"):
        password = (data.root / ".saf" / "data" / "secrets" / name).read_text().strip()
        assert password not in text
    r = subprocess.run(
        ["docker", "exec", data.container("agent"), "sh", "-c", "ls /run/secrets 2>&1; env"],
        capture_output=True,
        text=True,
    )
    assert "saf_registry" not in r.stdout and "saf_graph" not in r.stdout
    assert KEY not in r.stdout


def test_data_survives_saf_down(data):
    down = _saf("down", "config.yaml", cwd=data.root, timeout=300)
    assert down.returncode == 0, down.stderr
    up = _saf("up", "config.yaml", cwd=data.root)
    assert up.returncode == 0, up.stderr[-2000:]
    status, body = data.agent_tool("graph_lookup", {"name": "mongo-main"})
    assert status == 200, body
    assert json.loads(json.loads(body)["result"])["found"] is True
