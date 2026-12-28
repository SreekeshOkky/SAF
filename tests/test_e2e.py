"""Full `saf run`: gateway, executor and agent processes, a fake model upstream, a real sandbox."""

import os
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from saf.cli import app as cli

from .conftest import ServerThread, bwrap_available, docker_available, free_port
from .fake_anthropic import create_fake_anthropic

backend = "docker" if docker_available() else "subprocess" if bwrap_available() else None
pytestmark = pytest.mark.skipif(backend is None, reason="needs Docker or bubblewrap")


def test_saf_run_without_a_key_says_so_in_one_line(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(
        "agent: {model: 'anthropic:claude-sonnet-5-5'}\n"
        "credentials: {github: {env: GITHUB_TOKEN}}\n"
        "tools: {github: {repos: [acme/app]}}\n"
    )
    result = CliRunner().invoke(cli, ["run", "hi", "-c", str(config)])
    assert result.exit_code == 1
    errors = [line for line in result.output.splitlines() if "warning" not in line]
    assert errors == [
        "error: credentials not available: anthropic (env:ANTHROPIC_API_KEY), "
        "github (env:GITHUB_TOKEN)"
    ]
    assert not (tmp_path / "var").exists()  # nothing was started


REGISTRY = "tools: {registry: {url: {env: SAF_T_URL}}}\ncredentials: {openai: {env: SAF_T_KEY}}\n"
GRAPH = "tools: {graph: {url: 'bolt://localhost:1', auth: {env: SAF_T_AUTH}}}\n"
TOKEN = "profile: compose\ngateway: {client_token: {env: SAF_T_TOKEN}}\n"
NODE = "profile: cluster\ncluster: {node_token: {env: SAF_T_NODE}}\n"


@pytest.mark.parametrize(
    "extra, args, missing",
    [
        (REGISTRY, ["run", "hi", "-c"], "tools.registry.url (env:SAF_T_URL)"),
        (REGISTRY, ["registry", "list"], "tools.registry.url (env:SAF_T_URL)"),
        (REGISTRY, ["registry", "reindex"], "tools.registry.url (env:SAF_T_URL)"),
        (GRAPH, ["chat"], "tools.graph.auth (env:SAF_T_AUTH)"),
        (GRAPH, ["graph", "load", "inventory.yaml"], "tools.graph.auth (env:SAF_T_AUTH)"),
        (TOKEN, ["run", "hi", "-c"], "gateway.client_token (env:SAF_T_TOKEN)"),
        (TOKEN, ["chat"], "gateway.client_token (env:SAF_T_TOKEN)"),
        (TOKEN, ["up"], "gateway.client_token (env:SAF_T_TOKEN)"),
        (NODE, ["up"], "cluster.node_token (env:SAF_T_NODE)"),
    ],
)
def test_other_missing_secrets_give_one_line(tmp_path, monkeypatch, extra, args, missing):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("SAF_T_KEY", "x")
    (tmp_path / "inventory.yaml").write_text("nodes: []\nedges: []\n")
    (tmp_path / "config.yaml").write_text("agent: {model: 'anthropic:claude-sonnet-5-5'}\n" + extra)
    result = CliRunner().invoke(cli, [*args, "config.yaml"])
    assert result.exit_code == 1
    errors = [line for line in result.output.splitlines() if "warning" not in line]
    assert errors == [f"error: credentials not available: {missing}"]
    assert not (tmp_path / ".saf").exists()  # nothing was started


def test_saf_run_end_to_end(tmp_path):
    port = free_port()
    fake = create_fake_anthropic()
    (tmp_path / "config.yaml").write_text(
        "agent:\n"
        "  model: anthropic:claude-sonnet-5-5\n"
        f"sandbox: {{backend: {backend}}}\n"
        "gateway:\n"
        # Only the URL: the built-in Anthropic auth (x-api-key) must carry over.
        f"  upstreams: {{anthropic: {{url: 'http://127.0.0.1:{port}'}}}}\n"
    )
    env = {**os.environ, "ANTHROPIC_API_KEY": "sk-e2e-real-key"}
    with ServerThread(fake, port=port):
        proc = subprocess.run(
            [sys.executable, "-m", "saf.cli", "run", "compute", "-c", "config.yaml"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
    assert proc.returncode == 0, proc.stderr[-3000:]
    assert "TOOL SAID: exit code: 0" in proc.stdout
    assert "42" in proc.stdout
    assert "key-in-sandbox: None" in proc.stdout  # the sandbox never sees the key
    # The real key reached the upstream on every call; the placeholder never did.
    keys = {r["headers"].get("x-api-key") for r in fake.state.requests}
    assert keys == {"sk-e2e-real-key"}
    audit = (tmp_path / "var" / "audit" / "gateway.jsonl").read_text()
    assert audit.count("llm.request") == 2 and "sk-e2e-real-key" not in audit


def test_a_wrong_key_gives_one_line(tmp_path):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    upstream = FastAPI()

    @upstream.post("/v1/messages")
    async def messages():
        error = {"type": "authentication_error", "message": "invalid x-api-key"}
        return JSONResponse({"type": "error", "error": error}, 401)

    port = free_port()
    (tmp_path / "config.yaml").write_text(
        "agent: {model: 'anthropic:claude-sonnet-5-5'}\n"
        f"gateway: {{upstreams: {{anthropic: {{url: 'http://127.0.0.1:{port}'}}}}}}\n"
    )
    with ServerThread(upstream, port=port):
        proc = subprocess.run(
            [sys.executable, "-m", "saf.cli", "run", "hi", "-c", "config.yaml"],
            cwd=tmp_path,
            env={**os.environ, "ANTHROPIC_API_KEY": "wrong"},
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert proc.returncode == 1 and "Traceback" not in proc.stderr
    errors = [line for line in proc.stderr.splitlines() if line.startswith("error:")]
    assert len(errors) == 1 and "401" in errors[0] and "invalid x-api-key" in errors[0]
