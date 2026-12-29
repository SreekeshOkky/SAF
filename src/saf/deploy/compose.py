"""Generate the Docker Compose stack for the ``compose`` profile.

``saf up`` writes everything into ``<config dir>/.saf/`` and starts it:

    client ──TCP──> gateway ──Unix socket──> agent ──Unix socket──> executor
                       │  (keys, egress            (no network)       │ (no network)
                       │   allowlist, budgets)                         ▼
                       └──> model providers               docker-proxy ──> Docker
                                                          (filters every call)

Only the gateway has a network. Only the gateway gets secrets. Only the Docker
proxy sees the Docker socket. The agent and executor have ``network_mode: none``
and reach their neighbours through Unix sockets on volumes that only the two
ends of each link mount.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets as pysecrets
import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .. import __version__
from ..config.models import SAFConfig
from ..outputs import OutputStore
from ..sandbox.image import build_ca
from ..sandbox.spec import seccomp_profile
from .data import DB_ONLY, add_data_services

SOCKET_ROOT = "/run/saf"
CONFIG_PATH = "/etc/saf/config.yaml"
AUDIT_PATH = "/var/saf/audit"
SEC_PREFIX = "saf_"
# Services that write an audit log, each into its own folder under .saf/audit.
AUDITED = ("gateway", "executor", "docker-proxy")

# Volumes, one per link, each mounted only by the two services it joins.
VOLUMES = {
    "gateway": ("gateway", "agent"),  # llm.sock and egress.sock, made by the gateway
    "agent": ("agent", "gateway"),  # agent.sock, made by the agent
    "exec": ("executor", "agent"),  # executor.sock, made by the executor
    "docker": ("docker-proxy", "executor"),  # docker.sock, made by the Docker proxy
}

# `saf up` fetches it again before each build, for its security fixes.
BASE_IMAGE = "python:3.12-slim"
# Both take every package at the version and hash in uv.lock, through the lists that
# scripts/image_lock.py writes to deploy/image.
_PIP = """\
RUN --mount=type=secret,id=build_ca,required=false \\
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \\
    pip install --no-cache-dir --disable-pip-version-check """
DOCKERFILE_FROM_SOURCE = f"""\
FROM {BASE_IMAGE} AS build
COPY src/saf/deploy/image/build-requirements.txt /lock/
{_PIP}--require-hashes -r /lock/build-requirements.txt
# Only what the package needs: never a developer's .env or other local files.
COPY pyproject.toml README.md LICENSE NOTICE /src/
COPY src /src/src
RUN pip wheel --no-index --no-deps --no-build-isolation -w /wheel /src

FROM {BASE_IMAGE}
COPY src/saf/deploy/image/requirements.txt /lock/
{_PIP}--require-hashes -r /lock/requirements.txt
COPY --from=build /wheel /wheel
RUN pip install --no-cache-dir --no-index --no-deps /wheel/*.whl
ENTRYPOINT ["saf"]
"""
DOCKERFILE_FROM_PYPI = f"""\
FROM {BASE_IMAGE}
COPY requirements.txt /lock/
{_PIP}--require-hashes -r /lock/requirements.txt
{_PIP}--no-deps "saf-agent=={__version__}"
ENTRYPOINT ["saf"]
"""
IMAGE_LISTS = Path(__file__).with_name("image")


@dataclass
class Rendered:
    out_dir: Path
    compose_file: Path
    project: str
    compose: dict[str, Any]
    resolved_config: dict[str, Any]


def project_name(config: SAFConfig) -> str:
    raw = config.compose.project or f"saf-{config.name}"
    return re.sub(r"[^a-z0-9_-]", "-", raw.lower()).strip("-") or "saf"


def source_root() -> Path | None:
    """The SAF checkout this package runs from, if it is one (so the image builds from it)."""
    root = Path(__file__).resolve().parents[3]
    pyproject = root / "pyproject.toml"
    if pyproject.exists() and 'name = "saf-agent"' in pyproject.read_text():
        return root
    return None


def service_user() -> str:
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        uid = gid = 10001
    return f"{uid}:{gid}"


def _secret_name(provider: str) -> str:
    return SEC_PREFIX + re.sub(r"[^a-z0-9_]", "_", provider.lower())


def _write_secret(secrets_dir: Path, name: str, value: str) -> str:
    """Compose mounts secrets as files. Values from env vars are written here, 0600,
    owned by the service user, and removed by ``saf down``."""
    secrets_dir.mkdir(mode=0o700, exist_ok=True)
    path = secrets_dir / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
    if os.getuid() == 0:
        uid, gid = (int(x) for x in service_user().split(":"))
        os.chown(path, uid, gid)
    return str(path)


def resolve_config(
    raw: dict[str, Any], config: SAFConfig, secrets_dir: Path
) -> tuple[dict, dict[str, dict]]:
    """The config as the containers see it, and the Compose secrets it needs.

    Every secret becomes a Compose secret mounted only into the gateway; paths
    become absolute; each service writes its audit log to its own folder.
    """
    resolved = yaml.safe_load(yaml.safe_dump(raw))  # deep copy
    secrets: dict[str, dict] = {}
    creds: dict[str, dict] = {}
    providers = config.key_providers
    upstreams = config.upstreams()
    for provider in sorted(providers):
        ref = config.credential_for(provider)
        if ref is None:
            continue
        upstream = upstreams.get(provider)
        if (
            ref.env
            and upstream is not None
            and not upstream.requires_key
            and not ref.is_available()
        ):
            continue  # a keyless local server
        name = _secret_name(provider)
        source = (
            _write_secret(secrets_dir, name, ref.resolve())
            if ref.env
            else str(config.resolve_path(ref.file))
        )
        secrets[name] = {"file": source}
        creds[provider] = {"file": f"/run/secrets/{name}"}
    resolved["credentials"] = creds

    gateway = resolved.setdefault("gateway", {}) or {}
    resolved["gateway"] = gateway
    token = config.gateway.client_token
    if token is not None:
        source = (
            _write_secret(secrets_dir, "saf_client_token", token.resolve())
            if token.env
            else str(config.resolve_path(token.file))
        )
        secrets["saf_client_token"] = {"file": source}
        gateway["client_token"] = {"file": "/run/secrets/saf_client_token"}
    if config.tracing is not None and config.tracing.headers:
        headers = {}
        for header, ref in config.tracing.headers.items():
            name = _secret_name(f"trace_{header}")
            source = (
                _write_secret(secrets_dir, name, ref.resolve())
                if ref.env
                else str(config.resolve_path(ref.file))
            )
            secrets[name] = {"file": source}
            headers[header] = {"file": f"/run/secrets/{name}"}
        resolved["tracing"]["headers"] = headers
    gateway["audit"] = {**(gateway.get("audit") or {}), "path": AUDIT_PATH}

    sandbox = resolved.get("sandbox")
    if isinstance(sandbox, dict):
        for mount in sandbox.get("mounts") or []:
            mount["src"] = str(config.resolve_path(mount["src"]))
        if (store := OutputStore.of(config)) is not None:
            files = sandbox["files"] if isinstance(sandbox["files"], dict) else {}
            sandbox["files"] = {**files, "dir": str(store.root)}
    resolved.pop("runtime_dir", None)
    from .data import resolve_data

    resolve_data(config, resolved, secrets, secrets_dir)
    return resolved, secrets


def _write_config(config_file: Path, resolved: dict[str, Any]) -> None:
    config_file.write_text(
        "# Generated by `saf up` from your config. Do not edit; edit the original.\n"
        + yaml.safe_dump(resolved, sort_keys=False)
    )
    os.chmod(config_file, 0o644)


def _chmod_if_owned(path: Path, mode: int) -> None:
    """``init`` hands some folders to root or the service user; leave those as they are."""
    if path.stat().st_uid == os.getuid():
        os.chmod(path, mode)


def _hardened(config: SAFConfig, seccomp_file: Path, user: str) -> dict[str, Any]:
    return {
        "image": config.compose.image,
        "user": user,
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true", f"seccomp={seccomp_file}"],
        "tmpfs": ["/tmp:rw,noexec,nosuid,nodev,size=64m"],
        "mem_limit": config.compose.memory,
        "pids_limit": config.compose.pids,
        "ipc": "private",
        "restart": "unless-stopped",
        "init": True,
    }


def _vol(link: str) -> str:
    return f"{link}-sock:{SOCKET_ROOT}/{link}"


def outputs_mount(config: SAFConfig) -> list[str]:
    """The folder for sandbox files, at the same path in the containers as on the host.
    The executor writes it; the gateway mounts it read-only to serve downloads."""
    store = OutputStore.of(config)
    if store is None:
        return []
    store.root.mkdir(parents=True, exist_ok=True)
    return [f"{store.root}:{store.root}"]


def _paths(mounts: list[str]) -> str:
    return "".join(f"{shlex.quote(m.split(':')[0])} " for m in mounts)


def _probe(socket: str, path: str) -> dict[str, Any]:
    return {
        "test": ["CMD", "saf", "probe", "--socket", socket, "--path", path],
        "interval": "2s",
        "timeout": "5s",
        "retries": 60,
        "start_period": "5s",
    }


def _add_build(config: SAFConfig, compose: dict[str, Any], out: Path) -> None:
    """Build the SAF image from this checkout (or PyPI) on the first SAF service."""
    if not config.compose.build:
        return
    services = compose["services"]
    first = next(n for n in services if n not in ("init", "redis"))
    build: dict[str, Any] = {}
    root = source_root()
    if root is not None:
        build = {"context": str(root), "dockerfile_inline": DOCKERFILE_FROM_SOURCE}
    else:
        # A folder of its own: ``out`` holds secrets.
        context = out / "image"
        context.mkdir(exist_ok=True)
        shutil.copyfile(IMAGE_LISTS / "requirements.txt", context / "requirements.txt")
        build = {"context": str(context), "dockerfile_inline": DOCKERFILE_FROM_PYPI}
    ca = build_ca(config)
    if ca is not None:
        build["secrets"] = ["build_ca"]
        compose.setdefault("secrets", {})["build_ca"] = {"file": str(ca)}
    services[first]["build"] = build
    # `saf up` builds the image first; the other services use it as is.
    for name, service in services.items():
        if name != first and service.get("image") == config.compose.image:
            service["pull_policy"] = "never"


def _limit_logs(config: SAFConfig, compose: dict[str, Any]) -> None:
    """Docker keeps everything a container prints unless it is told not to."""
    logs = config.compose.logs
    if logs is None:
        return
    for service in compose["services"].values():
        service["logging"] = {
            "driver": "json-file",
            "options": {"max-size": str(logs.max_size), "max-file": str(logs.max_files)},
        }


def _label_inputs(compose: dict[str, Any], out: Path) -> None:
    """Label each service with a digest of the config and secrets it mounts.

    Compose compares services by their definition, not by what is in the files they
    mount, and SAF's services read those files once. The label makes ``saf up`` replace
    exactly the services whose files changed. It is keyed, so that it tells nothing about
    a guessable secret to someone you show ``compose.yaml`` to."""
    key_file = out / "label.key"
    if not key_file.exists():
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pysecrets.token_bytes(32))
    key = key_file.read_bytes()
    for service in compose["services"].values():
        files = [v.split(":")[0] for v in service.get("volumes", []) if f":{CONFIG_PATH}:" in v]
        files += [compose["secrets"][name]["file"] for name in service.get("secrets", [])]
        if not files:
            continue
        digest = hmac.new(key, digestmod=hashlib.sha256)
        for file in files:
            try:
                content = Path(file).read_bytes()
            except OSError:  # your own secret file, readable only by the service user
                content = b"?"
            digest.update(hashlib.sha256(content).digest())
        service["labels"] = {"saf.inputs": digest.hexdigest()}


def render(config: SAFConfig, raw: dict[str, Any], out_dir: Path | None = None) -> Rendered:
    """Write ``compose.yaml``, the resolved config and the seccomp profile. Returns the plan."""
    out = (out_dir or config.base_dir / ".saf").resolve()
    out.mkdir(parents=True, exist_ok=True)
    jobs, stage, audit = out / "jobs", out / "stage", out / "audit"
    audit_dirs = {svc: audit / svc for svc in AUDITED}
    for d in (jobs, stage, audit, *audit_dirs.values()):
        d.mkdir(exist_ok=True)
    for d in (out, jobs, stage, audit, *audit_dirs.values()):
        _chmod_if_owned(d, 0o700 if d is out else 0o750)

    seccomp_file = out / "seccomp.json"
    seccomp_file.write_text(seccomp_profile())
    resolved, secrets = resolve_config(raw, config, out / "secrets")
    config_file = out / "config.yaml"

    if config.profile == "cluster":
        from .cluster import render_cluster

        return render_cluster(config, resolved, secrets, out, seccomp_file)
    _write_config(config_file, resolved)

    user = service_user()
    cfg_mount = f"{config_file}:{CONFIG_PATH}:ro"
    # Each service sees only its own audit folder, so a compromised executor
    # cannot rewrite the gateway's or the Docker proxy's record of it.
    audit_mount = {svc: f"{d}:{AUDIT_PATH}" for svc, d in audit_dirs.items()}
    needs_executor = config.needs_executor
    egress = bool(config.gateway.egress.allow)
    sock = {name: f"{SOCKET_ROOT}/{name}" for name in VOLUMES}

    outputs = outputs_mount(config)
    services: dict[str, Any] = {}
    private = " ".join(f"{SOCKET_ROOT}/{n}" for n in ("gateway", "agent", "exec"))
    # The Docker proxy runs as root without capabilities, so the folders it
    # writes to are shared with it through group 0 rather than ownership.
    shared = f"{SOCKET_ROOT}/docker {AUDIT_PATH}/docker-proxy"
    own = " ".join(f"{AUDIT_PATH}/{svc}" for svc in AUDITED if svc != "docker-proxy")
    uid = user.split(":")[0]
    services["init"] = {
        "image": config.compose.image,
        "user": "0:0",
        "network_mode": "none",
        "entrypoint": ["sh", "-c"],
        "command": [
            f"chown {user} {private} {jobs} {own} {_paths(outputs)}&& chmod 0700 {private} {own} "
            f"&& chmod 0755 {jobs} "
            f"&& chown {uid}:0 {shared} && chmod 0770 {shared} "
            f"&& chown 0:0 {stage} && chmod 0711 {stage}"
        ],
        # Each audit folder is mounted on its own: init's root has no
        # DAC_OVERRIDE, so it cannot look inside the user's 0750 audit folder.
        "volumes": [_vol(n) for n in VOLUMES]
        + [f"{jobs}:{jobs}", f"{stage}:{stage}"]
        + [f"{d}:{AUDIT_PATH}/{svc}" for svc, d in audit_dirs.items()]
        + outputs,
        "cap_drop": ["ALL"],
        "cap_add": ["CHOWN", "FOWNER"],
        "security_opt": ["no-new-privileges:true"],
        "restart": "no",
    }
    after_init = {"init": {"condition": "service_completed_successfully"}}

    gateway_cmd = [
        "gateway-serve",
        CONFIG_PATH,
        "--llm-socket",
        f"{sock['gateway']}/llm.sock",
        "--egress-socket",
        f"{sock['gateway']}/egress.sock",
        "--agent-socket",
        f"{sock['agent']}/agent.sock",
        "--port",
        "8080",
    ]
    services["gateway"] = {
        **_hardened(config, seccomp_file, user),
        "command": gateway_cmd,
        "ports": [f"{config.gateway.bind}:{config.gateway.port}:8080"],
        "networks": ["egress"],
        "secrets": sorted(n for n in secrets if n not in DB_ONLY),
        "volumes": [_vol("gateway"), _vol("agent"), cfg_mount, audit_mount["gateway"]]
        + [f"{o}:ro" for o in outputs],
        "extra_hosts": list(config.compose.extra_hosts),
        "depends_on": {**after_init, "agent": {"condition": "service_healthy"}},
        "healthcheck": _probe(f"{sock['gateway']}/llm.sock", "/health"),
    }

    agent_cmd = [
        "agent-server",
        CONFIG_PATH,
        "--socket",
        f"{sock['agent']}/agent.sock",
        "--gateway-socket",
        f"{sock['gateway']}/llm.sock",
    ]
    agent_vols = [_vol("gateway"), _vol("agent"), cfg_mount]
    agent_env: dict[str, str] = {}
    agent_deps: dict[str, Any] = dict(after_init)
    if needs_executor:
        agent_cmd += ["--executor-socket", f"{sock['exec']}/executor.sock"]
        agent_vols.append(_vol("exec"))
        agent_deps["executor"] = {"condition": "service_healthy"}
    if egress:
        agent_cmd += ["--egress-socket", f"{sock['gateway']}/egress.sock"]
        proxy = "http://127.0.0.1:3128"
        agent_env = {
            "HTTPS_PROXY": proxy,
            "https_proxy": proxy,
            "HTTP_PROXY": proxy,
            "http_proxy": proxy,
            "NO_PROXY": "",
            "no_proxy": "",
        }
    services["agent"] = {
        **_hardened(config, seccomp_file, user),
        "command": agent_cmd,
        "network_mode": "none",
        "volumes": agent_vols,
        "environment": agent_env,
        "depends_on": agent_deps,
        "healthcheck": _probe(f"{sock['agent']}/agent.sock", "/health"),
    }

    if needs_executor:
        assert config.sandbox is not None
        mount_srcs = [str(config.resolve_path(m.src)) for m in config.sandbox.mounts]
        services["executor"] = {
            **_hardened(config, seccomp_file, user),
            "command": [
                "executor",
                CONFIG_PATH,
                "--socket",
                f"{sock['exec']}/executor.sock",
                "--docker-socket",
                f"{sock['docker']}/docker.sock",
                "--jobs-dir",
                str(jobs),
            ],
            "network_mode": "none",
            # Jobs live at the same path on the host and here, so Docker can bind them.
            "volumes": [_vol("exec"), _vol("docker"), f"{jobs}:{jobs}", cfg_mount]
            + [audit_mount["executor"]]
            + [f"{src}:{src}:ro" for src in mount_srcs]
            + outputs,
            "depends_on": {**after_init, "docker-proxy": {"condition": "service_healthy"}},
            "healthcheck": _probe(f"{sock['exec']}/executor.sock", "/health"),
        }
        proxy = _hardened(config, seccomp_file, "0:0")
        services["docker-proxy"] = {
            **proxy,
            # Root without capabilities: enough to open the root-owned Docker
            # socket, nothing more. This service is the only one that sees it.
            "command": [
                "docker-proxy",
                CONFIG_PATH,
                "--socket",
                f"{sock['docker']}/docker.sock",
                "--jobs-dir",
                str(jobs),
                "--stage-dir",
                str(stage),
            ],
            "network_mode": "none",
            # It reads jobs (never through links) and binds its own copies from
            # the staging folder, which no other service can write.
            "volumes": [
                _vol("docker"),
                f"{jobs}:{jobs}:ro",
                f"{stage}:{stage}",
                "/var/run/docker.sock:/var/run/docker.sock",
                cfg_mount,
                audit_mount["docker-proxy"],
            ],
            "depends_on": after_init,
            "healthcheck": _probe(f"{sock['docker']}/docker.sock", "/_ping"),
        }

    networks: dict[str, Any] = {"egress": {}}
    add_data_services(config, services, networks, out, user, ["gateway"])
    compose: dict[str, Any] = {
        "name": project_name(config),
        "services": services,
        "networks": networks,
        "volumes": {f"{name}-sock": {} for name in VOLUMES},
    }
    if secrets:
        compose["secrets"] = secrets

    _add_build(config, compose, out)
    _limit_logs(config, compose)
    _label_inputs(compose, out)

    compose_file = out / "compose.yaml"
    compose_file.write_text(
        "# Generated by `saf up`. Do not edit; change config.yaml and run `saf up` again.\n"
        + yaml.safe_dump(compose, sort_keys=False, width=1000)
    )
    return Rendered(out, compose_file, project_name(config), compose, resolved)
