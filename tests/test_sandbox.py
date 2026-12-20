from pathlib import Path

import pytest

from saf.config.models import SandboxConfig
from saf.sandbox import StagedMount, stage_mount
from saf.sandbox.docker import DockerBackend
from saf.sandbox.subprocess import SubprocessBackend

from .conftest import requires_bwrap, requires_docker

NET_PROBE = """
import socket
try:
    socket.create_connection(("1.1.1.1", 53), timeout=2)
    print("NETWORK OPEN")
except OSError as e:
    print("network blocked:", type(e).__name__)
"""
WRITE_PROBE = """
import os
for path in ("/sandbox/x", "/usr/x", "/data/x"):
    try:
        open(path, "w").write("x")
        print("WROTE", path)
    except OSError:
        print("read-only", path)
open("/tmp/ok", "w").write("ok")
print("tmp ok")
"""


def script(tmp_path: Path, code: str) -> Path:
    d = tmp_path / "sandbox"
    d.mkdir(exist_ok=True)
    (d / "main.py").write_text(code)
    d.chmod(0o755)
    (d / "main.py").chmod(0o444)
    return d


def test_scrub_drops_credentials_and_links(tmp_path):
    src = tmp_path / "src"
    (src / "nested").mkdir(parents=True)
    (src / "data.csv").write_text("a,b")
    (src / ".env").write_text("KEY=1")
    (src / "nested" / "server.pem").write_text("pem")
    (src / ".aws").mkdir()
    (src / ".aws" / "credentials").write_text("aws")
    (src / "link").symlink_to("/etc/passwd")
    out = stage_mount(src, tmp_path / "staging", 0, scrub=True)
    assert (out / "data.csv").exists()
    assert not (out / ".env").exists()
    assert not (out / "nested" / "server.pem").exists()
    assert not (out / ".aws").exists()
    assert not (out / "link").exists()


def test_scrub_catches_more_credential_files(tmp_path):
    src = tmp_path / "home"
    (src / ".config" / "gcloud").mkdir(parents=True)
    (src / ".config" / "gcloud" / "credentials.db").write_text("x")
    (src / ".config" / "gh").mkdir()
    (src / ".config" / "gh" / "hosts.yml").write_text("token")
    (src / ".config" / "app").mkdir()
    (src / ".config" / "app" / "settings.toml").write_text("ok")
    (src / ".envrc").write_text("export KEY=1")
    (src / ".ENV").write_text("KEY=1")
    (src / "SERVER.PEM").write_text("pem")
    (src / ".AWS").mkdir()
    (src / ".AWS" / "config").write_text("x")
    out = stage_mount(src, tmp_path / "staging", 0, scrub=True)
    assert (out / ".config" / "app" / "settings.toml").exists()
    for gone in (".config/gcloud", ".config/gh", ".envrc", ".ENV", "SERVER.PEM", ".AWS"):
        assert not (out / gone).exists(), gone


@pytest.mark.parametrize("inner", [".aws", ".ssh", ".config/gcloud", ".aws/sub"])
def test_scrub_refuses_a_credential_directory_as_the_mount(tmp_path, inner):
    src = tmp_path / inner
    src.mkdir(parents=True)
    (src / "credentials").write_text("aws")
    (src / "config").write_text("x")
    with pytest.raises(ValueError, match="holds credentials"):
        stage_mount(src, tmp_path / "staging", 0, scrub=True)


def test_scrub_refuses_a_file_inside_a_credential_directory(tmp_path):
    (tmp_path / ".aws").mkdir()
    (tmp_path / ".aws" / "config").write_text("x")
    with pytest.raises(ValueError, match="holds credentials"):
        stage_mount(tmp_path / ".aws" / "config", tmp_path / "staging", 0, scrub=True)


@pytest.mark.parametrize("scrub", [True, False])
def test_missing_mount_source_is_a_clear_error(tmp_path, scrub):
    with pytest.raises(ValueError, match="does not exist"):
        stage_mount(tmp_path / "nope", tmp_path / "staging", 0, scrub=scrub)


def test_scrub_refuses_a_credential_file_mount(tmp_path):
    key = tmp_path / "id_rsa"
    key.write_text("x")
    with pytest.raises(ValueError, match="credential"):
        stage_mount(key, tmp_path / "staging", 0, scrub=True)


def test_no_scrub_mounts_the_original(tmp_path):
    assert stage_mount(tmp_path, tmp_path / "s", 0, scrub=False) == tmp_path


def test_docker_argv_is_hardened(tmp_path):
    backend = DockerBackend(SandboxConfig())
    backend.runtime = "runsc"
    argv = backend.build_argv("n", tmp_path, [StagedMount(tmp_path, "/data")])
    joined = " ".join(argv)
    for flag in (
        "--network none",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--read-only",
        "--pids-limit 128",
        "--memory 256m",
        "--memory-swap 256m",
        "--ipc private",
        "--user 65534:65534",
        "--runtime runsc",
        f"{tmp_path}:/sandbox:ro",
        f"{tmp_path}:/data:ro",
    ):
        assert flag in joined, flag
    assert "noexec" in joined and "--rm" in argv


async def test_runc_refused_outside_local(monkeypatch):
    backend = DockerBackend(SandboxConfig(), profile="compose")

    async def runtimes(_docker="docker"):
        return ["runc"]

    monkeypatch.setattr("saf.sandbox.docker.docker_runtimes", runtimes)
    monkeypatch.setattr("saf.sandbox.docker.shutil.which", lambda _: "/usr/bin/docker")
    with pytest.raises(Exception, match="gVisor is required"):
        await backend.prepare()


async def test_unsandboxed_subprocess_needs_opt_in(monkeypatch):
    monkeypatch.setattr("saf.sandbox.subprocess.shutil.which", lambda _: None)
    with pytest.raises(Exception, match="bubblewrap"):
        await SubprocessBackend(SandboxConfig(backend="subprocess")).prepare()


def _backends():
    params = []
    params.append(pytest.param("docker", marks=requires_docker))
    params.append(pytest.param("subprocess", marks=requires_bwrap))
    return params


def _make(kind: str, **limits) -> DockerBackend | SubprocessBackend:
    config = SandboxConfig(backend=kind, limits=limits or {})
    return DockerBackend(config) if kind == "docker" else SubprocessBackend(config)


@pytest.mark.parametrize("kind", _backends())
class TestIsolation:
    async def test_runs_code(self, kind, tmp_path):
        r = await _make(kind).run(script(tmp_path, "print(6 * 7)"), [])
        assert r.exit_code == 0 and r.stdout.strip() == "42"

    async def test_no_network(self, kind, tmp_path):
        r = await _make(kind).run(script(tmp_path, NET_PROBE), [])
        assert "network blocked" in r.stdout, r

    async def test_read_only_except_tmp(self, kind, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        data.chmod(0o755)
        r = await _make(kind).run(script(tmp_path, WRITE_PROBE), [StagedMount(data, "/data")])
        assert "WROTE" not in r.stdout, r
        assert "tmp ok" in r.stdout

    async def test_no_host_secrets_in_env(self, kind, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
        code = "import os; print(sorted(os.environ))"
        r = await _make(kind).run(script(tmp_path, code), [])
        assert "ANTHROPIC_API_KEY" not in r.stdout

    async def test_tmp_is_size_capped(self, kind, tmp_path):
        code = (
            "try:\n"
            "    for i in range(50):\n"
            "        open(f'/tmp/f{i}', 'wb').write(b'x' * 500_000)\n"
            "    print('tmp unbounded')\n"
            "except OSError as e:\n"
            "    print('tmp full', i)\n"
        )
        r = await _make(kind, tmp="2m").run(script(tmp_path, code), [])
        assert "tmp full" in r.stdout, r

    async def test_timeout(self, kind, tmp_path):
        r = await _make(kind, timeout=2).run(script(tmp_path, "while True: pass"), [])
        assert r.timed_out

    async def test_output_is_capped(self, kind, tmp_path):
        r = await _make(kind, output=1000).run(script(tmp_path, "print('x' * 100000)"), [])
        assert len(r.stdout) == 1000 and r.stdout_truncated

    async def test_memory_limit(self, kind, tmp_path):
        code = "b = bytearray(600 * 1024 * 1024); print('ALLOCATED')"
        r = await _make(kind, memory="128m").run(script(tmp_path, code), [])
        assert "ALLOCATED" not in r.stdout
