"""``sandbox.packages``: which entries are accepted, who may build the image, and a real build."""

from __future__ import annotations

import subprocess

import pytest

from saf.agent.builder import run_python_tool
from saf.config import ConfigError, parse_config
from saf.config.models import SandboxConfig
from saf.deploy.kubernetes import render_kubernetes
from saf.dockerproxy.app import build_policy
from saf.dockerproxy.policy import Denied
from saf.executor import Executor
from saf.executor.app import Job
from saf.sandbox import SandboxUnavailable
from saf.sandbox.docker import DockerBackend
from saf.sandbox.image import ensure_image
from saf.sandbox.spec import create_body

from .conftest import requires_docker

MODEL = {"model": "anthropic:claude-sonnet-5-5"}


def config_with(tmp_path, packages, profile="local", **extra):
    data = {
        "profile": profile,
        "agent": MODEL,
        "sandbox": {"packages": packages, "allow_runc": True},
        "gateway": {"audit": {"path": str(tmp_path / "audit")}},
        **extra,
    }
    return parse_config(data, base_dir=tmp_path, check_credentials=False).config


def test_image_name_follows_the_image_and_packages():
    plain = SandboxConfig()
    assert plain.run_image == plain.image
    a = SandboxConfig(packages=["pandas", "numpy==2.2.*"])
    assert a.run_image.startswith("saf-sandbox:")
    assert a.run_image == SandboxConfig(packages=["numpy == 2.2.*", "pandas"]).run_image
    assert a.run_image != SandboxConfig(packages=["pandas"]).run_image
    assert a.run_image != a.model_copy(update={"image": "python:3.13-slim"}).run_image


@pytest.mark.parametrize(
    "package",
    [
        "--index-url https://evil.example",
        "-r /etc/passwd",
        "pandas\n--extra-index-url https://evil.example",
        "pandas --hash=sha256:00",
        "evil @ https://evil.example/evil.whl",
        "git+https://evil.example/evil",
        "./local",
        "/etc",
        "",
    ],
)
def test_only_names_and_versions_are_accepted(tmp_path, package):
    with pytest.raises(ConfigError, match="package"):
        config_with(tmp_path, [package])


def test_conditions_are_refused_because_pip_would_skip_the_package(tmp_path):
    with pytest.raises(ConfigError, match="condition"):
        config_with(tmp_path, ["six; sys_platform=='win32'"])


def test_a_build_problem_that_is_not_the_packages_says_so(tmp_path, monkeypatch):
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\necho 'Cannot connect to the Docker daemon' >&2\nexit 1\n")
    docker.chmod(0o755)
    with pytest.raises(SandboxUnavailable, match="cannot reach Docker: Cannot connect"):
        ensure_image(config_with(tmp_path, ["six"]), str(docker))
    docker.write_text('#!/bin/sh\n[ "$1" = version ]\n')
    monkeypatch.setenv("SAF_BUILD_CA_CERT", str(tmp_path / "gone.crt"))
    with pytest.raises(SandboxUnavailable, match="CA certificate .*gone.crt"):
        ensure_image(config_with(tmp_path, ["six"]), str(docker))


def test_subprocess_backend_refuses_packages(tmp_path):
    with pytest.raises(ConfigError, match="needs backend: docker"):
        parse_config(
            {"agent": MODEL, "sandbox": {"backend": "subprocess", "packages": ["pandas"]}},
            base_dir=tmp_path,
            check_credentials=False,
        )


def test_kubernetes_refuses_packages(tmp_path):
    config = config_with(
        tmp_path, ["pandas"], profile="cluster", kubernetes={"image": "ghcr.io/x/saf:1"}
    )
    with pytest.raises(ValueError, match="sandbox.packages"):
        render_kubernetes(config, {"agent": MODEL}, tmp_path / "k8s")


def test_docker_proxy_allows_only_the_built_image_and_never_pulls_it(tmp_path):
    config = config_with(tmp_path, ["pandas"], profile="compose")
    jobs = tmp_path / "jobs"
    policy = build_policy(config, str(jobs))
    image = config.sandbox.run_image
    body = create_body(config.sandbox, "runsc", jobs / "job1" / "sandbox", [])
    assert body["Image"] == image
    policy.check_create(body)
    with pytest.raises(Denied, match="image"):
        policy.check_create({**body, "Image": config.sandbox.image})
    assert policy.check("GET", f"/images/{image}/json", {}) == "image"
    name, tag = image.split(":")
    for params in ({"fromImage": name, "tag": tag}, {"fromImage": "python", "tag": "3.12-slim"}):
        with pytest.raises(Denied):
            policy.check("POST", "/images/create", params)
    with pytest.raises(Denied):
        policy.check("POST", "/build", {})


def test_the_model_is_told_what_is_installed(tmp_path):
    tool = run_python_tool(config_with(tmp_path, ["pandas"]), tmp_path / "x.sock")
    assert "Installed besides the standard library: pandas." in tool.description
    assert "Only the standard library" not in tool.description


@requires_docker
async def test_a_missing_image_is_reported_not_pulled(tmp_path):
    config = SandboxConfig(packages=["saf-never-built==0.0.1"])
    with pytest.raises(SandboxUnavailable, match="saf up"):
        await DockerBackend(config).prepare()


@requires_docker
@pytest.mark.parametrize("packages", [[], ["saf-never-built==0.0.1"]])
async def test_an_image_deleted_mid_session_is_not_pulled(tmp_path, packages):
    backend = DockerBackend(SandboxConfig(image="saf-deleted:1", packages=packages))
    backend.runtime = "runc"  # as if prepare() had found the image
    with pytest.raises(SandboxUnavailable, match="was deleted|is missing"):
        await backend.run(tmp_path, [])


@requires_docker
async def test_packages_are_built_once_and_importable(tmp_path):
    # Not the package test_stack.py uses: this test deletes its image, whatever else runs.
    config = config_with(tmp_path, ["iniconfig==2.0.0"])
    subprocess.run(["docker", "rmi", "-f", config.sandbox.run_image], capture_output=True)
    try:
        assert ensure_image(config) is True
        assert ensure_image(config) is False
        executor = Executor(config)
        await executor.prepare()
        code = "import iniconfig, importlib.metadata as m; print(m.version('iniconfig'))"
        result = await executor.run(Job(code=code))
        assert result["exit_code"] == 0, result
        assert result["stdout"].strip() == "2.0.0"
    finally:
        subprocess.run(["docker", "rmi", "-f", config.sandbox.run_image], capture_output=True)


@requires_docker
def test_a_package_that_cannot_be_installed_is_a_clear_error(tmp_path):
    with pytest.raises(SandboxUnavailable, match="could not install sandbox.packages"):
        ensure_image(config_with(tmp_path, ["six==0.0.0.1"]))
