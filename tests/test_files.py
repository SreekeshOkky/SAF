"""``sandbox.files``: files leave the sandbox, and nothing else changes because of it."""

from __future__ import annotations

import base64
import json
import os

import httpx
import pytest

from saf.agent.builder import format_result, run_python_tool
from saf.audit import AuditLog
from saf.config import ConfigError, parse_config
from saf.config.models import AuditConfig, BudgetConfig
from saf.deploy.compose import render
from saf.deploy.kubernetes import render_kubernetes
from saf.dockerproxy.app import build_policy
from saf.executor import Executor
from saf.executor.app import Job
from saf.gateway.client import create_client_app
from saf.gateway.tools import SessionState
from saf.gateway.usage import Budget
from saf.outputs import BLOCK, OutputStore
from saf.sandbox.engine import DockerEngineBackend
from saf.sandbox.files import Capture, FileChannel, cap_notes, safe_name
from saf.sandbox.spec import create_body

from .conftest import requires_bwrap, requires_docker

MODEL = {"model": "anthropic:claude-sonnet-5-5"}


def config_with(tmp_path, files=True, profile="local", sandbox=None, **extra):
    data = {
        "profile": profile,
        "agent": MODEL,
        "sandbox": {"files": files, "allow_runc": True, **(sandbox or {})},
        "gateway": {"audit": {"path": str(tmp_path / "audit")}},
        **extra,
    }
    return parse_config(data, base_dir=tmp_path, check_credentials=False).config


# ---- splitting stdout ---------------------------------------------------------


@pytest.mark.parametrize("size", [1, 3, 7, 1000])
def test_capture_splits_at_the_marker_wherever_chunks_end(size):
    data = b"out MARK put\nMARKER" + b"files"
    c = Capture(100, b"MARKER", 100)
    for i in range(0, len(data), size):
        c.feed(data[i : i + size])
    assert c.text() == "out MARK put\n" and bytes(c.extra) == b"files" and not c.cut


@pytest.mark.parametrize("size", [1, 5, 1000])
def test_capture_finds_files_after_output_that_was_cut(size):
    data = b"x" * 50 + b"MARKER" + b"y" * 50
    c = Capture(10, b"MARKER", 20)
    for i in range(0, len(data), size):
        c.feed(data[i : i + size])
    assert (c.text(), c.cut, bytes(c.extra)) == ("x" * 10, True, b"y" * 20)


def test_capture_keeps_everything_without_a_marker():
    c = Capture(100, b"MARKER", 20)
    c.feed(b"ends with MARK")
    assert c.text() == "ends with MARK" and not c.cut


# ---- a hostile sandbox --------------------------------------------------------


def line(name, content=b"x", **extra):
    data = base64.b64encode(content).decode()
    return json.dumps({"name": name, "data": data, **extra}).encode() + b"\n"


END = b'{"end": true, "skipped": []}\n'


@pytest.mark.parametrize(
    "name",
    ["../x", "/etc/passwd", "a/../../x", "a//b", "./x", "", "a\\b", "a\nb", "\x1b[2J", "\u202ea",
     "x" * 201, "/".join("abcdefghi"), "\ud800", 7, None, ["a"]],
)  # fmt: skip
def test_unsafe_names_are_refused(tmp_path, name):
    assert not safe_name(name)
    files, notes = FileChannel(config_with(tmp_path).sandbox).read(line(name) + END)
    assert files == [] and "not allowed" in notes[0] and notes[0].isprintable()


def test_forged_lines_cannot_break_the_limits(tmp_path):
    channel = FileChannel(config_with(tmp_path, {"max_files": 2, "max_bytes": 10}).sandbox)
    junk = [b"[" * 100_000, b"{", b"[]", b"7", b'{"name": "a"}', b'{"name": "a", "data": "!"}']
    extra = b"\n".join(junk) + b"\n" + line("big", b"x" * 11) + line("a") + line("b") + line("c")
    files, notes = channel.read(extra)
    assert files == [("a", b"x"), ("b", b"x")]
    assert [n.split(":")[0] for n in notes[:2]] == ["big", "c"]
    assert "some may be missing" in notes[-1]  # no last line


def test_notes_about_forged_files_do_not_reach_the_model_unbounded(tmp_path):
    channel = FileChannel(config_with(tmp_path, {"max_files": 2}).sandbox)
    forged = [line("../" + "x" * 5000, b""), line("/".join(["y" * 190] * 8), b"")] * 5000
    files, notes = channel.read(b"".join(forged) + END)
    assert len(files) == 2 and len(notes) < 200  # it stopped reading
    text = format_result({"exit_code": 0, "stdout": "", "file_notes": cap_notes(notes)})
    assert len(text) < 7000 and "more" in text.splitlines()[-1]
    many = [{"path": f"run/{'z' * 200}{i}", "bytes": 0} for i in range(1000)]
    text = format_result({"exit_code": 0, "stdout": "", "files": many})
    assert len(text) < 2500 and text.endswith("more")


def test_store_never_follows_links_or_leaves_its_folder(tmp_path):
    store = OutputStore(tmp_path / "out", 1 << 20)
    (tmp_path / "secret").write_text("key")
    [saved], notes = store.save("s1", [("a/b.txt", b"hello")])
    assert notes == [] and store.list("s1") == [saved]
    with store.open("s1", saved["path"]) as f:
        assert f.read() == b"hello"
    session = tmp_path / "out" / "s1"
    (session / "run").mkdir()
    (session / "run" / "link").symlink_to(tmp_path / "secret")
    (session / "dir").symlink_to(tmp_path)
    (tmp_path / "out" / "s2").symlink_to(tmp_path)
    os.mkfifo(session / "run" / "fifo")
    assert store.list("s1") == [saved] and store.list("s2") == [] and store.list("..") == []
    for sid, path in [("s1", "run/link"), ("s1", "dir/secret"), ("s2", "out/s1"),
                      ("s1", "run/fifo"), ("s1", "../../secret"), ("s1", "run"),
                      ("..", "a/secret"), ("s1", "run/../run/link")]:  # fmt: skip
        assert store.open(sid, path) is None, path


def test_store_stops_when_full_and_on_clashing_names(tmp_path):
    store = OutputStore(tmp_path / "out", 6 * BLOCK)  # two folders, and four blocks of files
    first = [("a", b"1" * (BLOCK + 1)), ("b", b"1" * (3 * BLOCK)), ("a", b"1"), ("a/c", b"")]
    saved, notes = store.save("s", first)
    assert [f["bytes"] for f in saved] == [BLOCK + 1] and len(notes) == 3 and "full" in notes[0]
    saved, notes = store.save("other", [("x", b"123")])  # the limit is for the whole folder
    assert saved == [] and "full" in notes[0]
    with pytest.raises(ValueError):
        store.save("../up", [("x", b"")])


def test_empty_files_and_folders_are_not_free(tmp_path):
    store = OutputStore(tmp_path / "out", 100 * BLOCK)
    for _ in range(3):
        store.save("s", [(f"{i}/a/b/c", b"") for i in range(1000)])
    assert 90 < len(list((tmp_path / "out").rglob("*"))) <= 100


# ---- configuration ------------------------------------------------------------


def test_files_leave_the_container_shape_alone(tmp_path):
    on = config_with(tmp_path, profile="compose")
    off = config_with(tmp_path, files=False, profile="compose")
    jobs = tmp_path / "jobs"
    a, b = (create_body(c.sandbox, "runsc", jobs / "j" / "sandbox", []) for c in (on, off))
    assert a.pop("Cmd") == ["timeout", "-k", "2", "40", "python", "-I", "/sandbox/saf_run.py"]
    assert b.pop("Cmd") == ["timeout", "-k", "2", "30", "python", "-I", "/sandbox/main.py"]
    assert a == b
    policy = build_policy(on, str(jobs))
    policy.check_create(create_body(on.sandbox, "runsc", jobs / "j" / "sandbox", []))


@pytest.mark.parametrize("folder", [".", "..", "/"])
def test_the_folder_may_not_hold_the_config(tmp_path, folder):
    with pytest.raises(ConfigError, match="holds this config"):
        config_with(tmp_path, {"dir": folder})


@pytest.mark.parametrize(
    "folder",
    [".saf", ".saf/x", "audit", "keys", "/etc/x", "home", "home/.ssh", "home/.config/gh/x"],
)
def test_the_folder_may_not_be_one_with_keys_or_logs(tmp_path, monkeypatch, folder):
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    with pytest.raises(ConfigError, match=r"sandbox\.files\.dir .*(overlaps|holds|not a folder)"):
        config_with(tmp_path, {"dir": folder}, credentials={"anthropic": {"file": "keys/a"}})


@pytest.mark.parametrize("folder", ["data", "data/out", "outer"])
def test_the_folder_may_not_overlap_a_mount(tmp_path, folder):
    (tmp_path / "data").mkdir()
    (tmp_path / "outer" / "in").mkdir(parents=True)
    src = "outer/in" if folder == "outer" else "data"
    with pytest.raises(ConfigError, match="overlaps"):
        config_with(tmp_path, {"dir": folder}, sandbox={"mounts": [{"src": src, "dst": "/data"}]})


def test_only_the_executor_can_write_the_folder_in_a_stack(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    raw = {"profile": "compose", "agent": MODEL, "sandbox": {"files": True}}
    for profile, gateway in (("compose", "gateway"), ("cluster", "gateway-1")):
        raw["profile"] = profile
        config = parse_config(raw, base_dir=tmp_path).config
        rendered = render(config, raw)
        folder = str(tmp_path / "outputs")
        services = rendered.compose["services"]
        assert rendered.resolved_config["sandbox"]["files"] == {"dir": folder}
        assert f"{folder}:{folder}:ro" in services[gateway]["volumes"]
        assert f"{folder}:{folder}" in services["executor"]["volumes"]
        for name in ("agent", "docker-proxy"):
            assert not any(folder in v for v in services[name]["volumes"])


def test_kubernetes_refuses_files(tmp_path):
    config = config_with(tmp_path, profile="cluster", kubernetes={"image": "ghcr.io/x/saf:1"})
    with pytest.raises(ValueError, match="sandbox.files"):
        render_kubernetes(config, {"agent": MODEL}, tmp_path / "k8s")


def test_what_the_model_sees(tmp_path):
    tool = run_python_tool(config_with(tmp_path), tmp_path / "x.sock")
    assert "/tmp/output" in tool.description
    assert "/tmp/output" not in run_python_tool(config_with(tmp_path, False), tmp_path).description
    text = format_result(
        {"exit_code": 0, "stdout": "", "files": [{"path": "run/a/b.png", "bytes": 3}],
         "file_notes": ["c: too big"]}
    )  # fmt: skip
    assert "files given to the user: a/b.png (3 bytes)" in text and "c: too big" in text


# ---- the client API -----------------------------------------------------------


async def test_client_api_serves_files_and_ignores_what_the_agent_claims(tmp_path):
    store = OutputStore(tmp_path / "out", 1 << 20)

    def agent(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "s1"})
        if b"fail" in request.content:
            store.save("s1", [("chart.png", b"png")])
            return httpx.Response(502, json={"error": "the model failed"})
        store.save("s1", [("page.html", b"<script>")])
        claimed = [{"path": "../../etc/passwd", "bytes": 1}]
        return httpx.Response(200, json={"status": "done", "output": "ok", "files": claimed})

    app = create_client_app(
        tmp_path / "a.sock",
        AuditLog(AuditConfig(sink="none"), "gateway"),
        Budget(BudgetConfig()),
        transport=httpx.MockTransport(agent),
        state=SessionState(enforce=True),
        outputs=store,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as c:
        await c.post("/v1/sessions")
        first = (await c.post("/v1/sessions/s1/messages", json={"prompt": "x"})).json()["files"]
        second = (await c.post("/v1/sessions/s1/messages", json={"prompt": "x"})).json()["files"]
        assert len(first) == len(second) == 1 and first != second  # only the new ones
        assert first[0]["path"].endswith("/page.html")
        r = await c.get(f"/v1/sessions/s1/files/{first[0]['path']}")
        assert r.content == b"<script>"
        assert r.headers["content-type"] == "application/octet-stream"
        assert r.headers["content-disposition"].startswith("attachment")
        assert r.headers["x-content-type-options"] == "nosniff"
        assert len((await c.get("/v1/sessions/s1/files")).json()) == 2
        store.save("s2", [("a", b"1")])
        assert (await c.get("/v1/sessions/s2/files")).status_code == 404  # not a known session
        failed = await c.post("/v1/sessions/s1/messages", json={"prompt": "fail"})
        assert failed.status_code == 502 and failed.json()["error"] == "the model failed"
        assert [f["path"].partition("/")[2] for f in failed.json()["files"]] == ["chart.png"]


# ---- real sandboxes -----------------------------------------------------------

CODE = """
import os, sys
print("hello"); print("oops", file=sys.stderr)
os.makedirs("/tmp/output/sub")
open("/tmp/output/sub/data.bin", "wb").write(bytes(range(256)) * 1000)
open("/tmp/output/empty.txt", "w")
open("/tmp/output/too-big", "wb").write(b"0" * 200_000)
os.symlink("/etc/passwd", "/tmp/output/link")
sys.exit(3)
"""

BACKENDS = [
    pytest.param("docker", marks=requires_docker),
    pytest.param("engine", marks=requires_docker),
    pytest.param("subprocess", marks=requires_bwrap),
]


@pytest.fixture
def executor(tmp_path, request):
    kind = request.param
    config = config_with(
        tmp_path,
        {"max_bytes": 300_000},
        sandbox={
            "backend": "docker" if kind == "engine" else kind,
            "limits": {"timeout": 4, "output": 1000},
        },
    )
    backend = None
    if kind == "engine":
        backend = DockerEngineBackend(config.sandbox, "/var/run/docker.sock", profile="local")
    return Executor(config, backend=backend)


@pytest.mark.parametrize("executor", BACKENDS, indirect=True)
async def test_files_come_out_of_a_real_sandbox(executor):
    await executor.prepare()
    result = await executor.run(Job(code=CODE, session_id="s1"))
    assert (result["exit_code"], result["stdout"], result["stderr"]) == (3, "hello\n", "oops\n")
    assert "extra" not in result and not result["stdout_truncated"]
    content = {}
    for f in result["files"]:
        with executor.outputs.open("s1", f["path"]) as opened:
            content[f["path"].partition("/")[2]] = opened.read()
    assert content == {"empty.txt": b"", "sub/data.bin": bytes(range(256)) * 1000}
    notes = " ".join(result["file_notes"])
    assert "too-big: over the limit" in notes and "link: not a regular file" in notes


@pytest.mark.parametrize("executor", BACKENDS, indirect=True)
async def test_a_run_that_times_out_keeps_its_files(executor):
    await executor.prepare()
    code = (
        "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "open('/tmp/output/a', 'w').write('kept')\nprint('x' * 5000, flush=True)\ntime.sleep(60)"
    )
    result = await executor.run(Job(code=code, session_id="s1"))
    assert result["timed_out"] and result["exit_code"] == 124
    assert result["stdout"] == "x" * 1000 and result["stdout_truncated"]
    assert [f["bytes"] for f in result["files"]] == [4] and result["file_notes"] == []


@pytest.mark.parametrize("executor", BACKENDS, indirect=True)
async def test_code_that_kills_the_runner_loses_only_its_files(executor):
    await executor.prepare()
    code = "import os\nprint('hi', flush=True)\nos.kill(os.getppid(), 9)"
    result = await executor.run(Job(code=code, session_id="s1"))
    assert result["stdout"] == "hi\n" and result["files"] == []
    assert "some may be missing" in result["file_notes"][0]
