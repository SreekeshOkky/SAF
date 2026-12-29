"""Generate a Docker Compose stack for the ``cluster`` profile, to run a cluster on one host.

    clients ──> gateway-1..N ──(agents net)──> agent ×N      (no keys, no Redis)
                    │   └──(state net)──> redis <──(jobs net)── executor ×N ──> docker-proxy
                    └──(egress net)──> model providers                         (only Docker access)

- Only the gateways reach the internet, hold keys, and hold Redis credentials
  that can read sessions.
- Agents share a network with the gateways only. They reach them with the node
  token, and the egress proxy needs it too.
- Executors share a network with Redis only, and their Redis user can touch only
  the job stream and result keys. They cannot reach the gateways or the agents.
- A single Docker proxy holds the Docker socket, as in the ``compose`` profile.

Passwords for Redis and the node token are generated once into ``.saf/secrets``
and reused by later ``saf up`` runs; ``saf down`` deletes them.
"""

from __future__ import annotations

import secrets as pysecrets
from pathlib import Path
from typing import Any

import yaml

from ..config.models import SAFConfig
from .compose import (
    AUDIT_PATH,
    CONFIG_PATH,
    SOCKET_ROOT,
    Rendered,
    _add_build,
    _hardened,
    _label_inputs,
    _limit_logs,
    _paths,
    _probe,
    _write_config,
    _write_secret,
    outputs_mount,
    project_name,
    service_user,
)
from .data import DB_ONLY, add_data_services

REDIS_IMAGE = "redis:7-alpine"
AUDITED = ("gateway", "executor", "docker-proxy")
GATEWAY_ALIAS = "gateway"
CLIENT_TOKEN_FILE = "saf_client_token"

# The executors' Redis user: the job stream and result lists, and only the
# commands the worker loop sends.
EXECUTOR_COMMANDS = (
    "+ping +hello +client|setinfo +xgroup|create +xreadgroup +xautoclaim +xclaim +xack +xdel "
    "+exists +lpush +expire +multi +exec"
)


def _secret_once(secrets_dir: Path, name: str, make) -> str:
    """Write a generated secret unless an earlier ``saf up`` already did.

    Running containers keep the values they started with, so changing them on
    every run would lock the stack out of its own Redis."""
    path = secrets_dir / name
    if path.exists():
        return str(path)
    return _write_secret(secrets_dir, name, make())


def _http_probe(url: str) -> dict[str, Any]:
    return {
        "test": ["CMD", "saf", "probe", "--url", url],
        "interval": "2s",
        "timeout": "5s",
        "retries": 60,
        "start_period": "5s",
    }


def render_cluster(
    config: SAFConfig,
    resolved: dict[str, Any],
    secrets: dict[str, dict],
    out: Path,
    seccomp_file: Path,
) -> Rendered:
    if config.bus.url is not None:
        raise ValueError(
            "`saf up` runs its own Redis for the cluster profile; remove bus.url "
            "(it is for clusters you deploy yourself, such as on Kubernetes)"
        )
    secrets_dir = out / "secrets"
    prefix = config.bus.prefix
    needs_executor = config.needs_executor
    egress = bool(config.gateway.egress.allow)

    # ---- generated secrets --------------------------------------------------
    gw_pw, ex_pw = (
        Path(_secret_once(secrets_dir, name, lambda: pysecrets.token_urlsafe(32)))
        .read_text()
        .strip()
        for name in ("saf_redis_gateway_pass", "saf_redis_executor_pass")
    )
    acl = (
        "user default off resetkeys -@all\n"
        "user health on nopass resetkeys resetchannels -@all +ping\n"
        f"user gateway on >{gw_pw} resetchannels ~{prefix}:* +@all -@dangerous\n"
        f"user executor on >{ex_pw} resetchannels ~{prefix}:jobs ~{prefix}:result:* "
        f"-@all {EXECUTOR_COMMANDS}\n"
    )
    _write_secret(secrets_dir, "saf_redis_acl", acl)  # derived, so rewriting is safe
    secrets["saf_redis_acl"] = {"file": str(secrets_dir / "saf_redis_acl")}
    secrets["saf_bus_gateway"] = {
        "file": _write_secret(
            secrets_dir, "saf_bus_gateway", f"redis://gateway:{gw_pw}@redis:6379/0"
        )
    }
    if needs_executor:
        secrets["saf_bus_executor"] = {
            "file": _write_secret(
                secrets_dir, "saf_bus_executor", f"redis://executor:{ex_pw}@redis:6379/0"
            )
        }
    token_ref = config.cluster.node_token
    if token_ref is not None:
        source = (
            _write_secret(secrets_dir, "saf_node_token", token_ref.resolve())
            if token_ref.env
            else str(config.resolve_path(token_ref.file))
        )
    else:
        source = _secret_once(secrets_dir, "saf_node_token", lambda: pysecrets.token_urlsafe(32))
    secrets["saf_node_token"] = {"file": source}

    # The gateways' client API is reachable from the agents' network, so in this
    # profile it always needs a token; agents never get this one.
    if config.gateway.client_token is None:
        secrets["saf_client_token"] = {
            "file": _secret_once(
                secrets_dir, CLIENT_TOKEN_FILE, lambda: pysecrets.token_urlsafe(32)
            )
        }
        resolved.setdefault("gateway", {})["client_token"] = {
            "file": "/run/secrets/saf_client_token"
        }

    bus = resolved.setdefault("bus", {}) or {}
    resolved["bus"] = bus
    bus["url"] = {"file": "/run/secrets/saf_bus_gateway"}
    if needs_executor:
        bus["executor_url"] = {"file": "/run/secrets/saf_bus_executor"}
    cluster = resolved.setdefault("cluster", {}) or {}
    resolved["cluster"] = cluster
    cluster["node_token"] = {"file": "/run/secrets/saf_node_token"}

    config_file = out / "config.yaml"
    _write_config(config_file, resolved)

    # ---- folders --------------------------------------------------------------
    jobs, stage, audit = out / "jobs", out / "stage", out / "audit"
    audit_dirs = {svc: audit / svc for svc in AUDITED}
    for d in audit_dirs.values():
        d.mkdir(exist_ok=True)
    user = service_user()
    uid = user.split(":")[0]
    cfg_mount = f"{config_file}:{CONFIG_PATH}:ro"
    audit_mount = {svc: f"{d}:{AUDIT_PATH}" for svc, d in audit_dirs.items()}
    docker_dir = f"{SOCKET_ROOT}/docker"
    docker_vol = f"docker-sock:{docker_dir}"
    key_secrets = sorted(
        n for n in secrets if n not in ("saf_redis_acl", "saf_bus_executor", "build_ca", *DB_ONLY)
    )

    outputs = outputs_mount(config)
    services: dict[str, Any] = {}
    own = " ".join(f"{AUDIT_PATH}/{svc}" for svc in AUDITED if svc != "docker-proxy")
    shared = f"{docker_dir} {AUDIT_PATH}/docker-proxy"
    services["init"] = {
        "image": config.compose.image,
        "user": "0:0",
        "network_mode": "none",
        "entrypoint": ["sh", "-c"],
        "command": [
            f"chown {user} {jobs} {own} {_paths(outputs)}&& chmod 0700 {own} && chmod 0755 {jobs} "
            f"&& chown {uid}:0 {shared} && chmod 0770 {shared} "
            f"&& chown 0:0 {stage} && chmod 0711 {stage}"
        ],
        "volumes": [docker_vol, f"{jobs}:{jobs}", f"{stage}:{stage}"]
        + [f"{d}:{AUDIT_PATH}/{svc}" for svc, d in audit_dirs.items()]
        + outputs,
        "cap_drop": ["ALL"],
        "cap_add": ["CHOWN", "FOWNER"],
        "security_opt": ["no-new-privileges:true"],
        "restart": "no",
    }
    after_init = {"init": {"condition": "service_completed_successfully"}}

    redis = _hardened(config, seccomp_file, user)
    redis.update(
        image=REDIS_IMAGE,
        entrypoint=["redis-server"],
        command=[
            "--aclfile",
            "/run/secrets/saf_redis_acl",
            "--save",
            "",
            "--appendonly",
            "no",
            "--protected-mode",
            "no",  # the ACL file turns the default user off
            "--port",
            "6379",
        ],
        networks=["state", "jobs"] if needs_executor else ["state"],
        secrets=["saf_redis_acl"],
        tmpfs=["/tmp:rw,noexec,nosuid,nodev,size=16m", "/data:rw,noexec,nosuid,nodev,size=8m"],
        healthcheck={
            "test": [
                "CMD",
                "redis-cli",
                "--user",
                "health",
                "--pass",
                "x",
                "--no-auth-warning",
                "ping",
            ],
            "interval": "2s",
            "timeout": "5s",
            "retries": 30,
        },
    )
    redis.pop("init")
    services["redis"] = redis

    agent_cmd = ["cluster-agent", CONFIG_PATH, "--gateway-url", f"http://{GATEWAY_ALIAS}:8081"]
    if egress:
        # The agent adds the node token to this URL itself, so it stays out of compose.yaml.
        agent_cmd += ["--egress-url", f"http://{GATEWAY_ALIAS}:3128"]
    services["agent"] = {
        **_hardened(config, seccomp_file, user),
        "command": agent_cmd,
        "networks": ["agents"],
        "secrets": ["saf_node_token"],
        "volumes": [cfg_mount],
        "depends_on": after_init,
        "deploy": {"replicas": config.cluster.agents},
        "healthcheck": _http_probe("http://127.0.0.1:8090/health"),
    }

    for n in range(1, config.cluster.gateways + 1):
        services[f"gateway-{n}"] = {
            **_hardened(config, seccomp_file, user),
            "command": ["cluster-gateway", CONFIG_PATH, "--agent-url", "http://agent:8090"],
            "ports": [f"{config.gateway.bind}:{config.gateway.port + n - 1}:8080"],
            "networks": {
                "egress": {},
                "agents": {"aliases": [GATEWAY_ALIAS]},
                "state": {},
            },
            "secrets": key_secrets,
            "volumes": [cfg_mount, audit_mount["gateway"]] + [f"{o}:ro" for o in outputs],
            "extra_hosts": list(config.compose.extra_hosts),
            "depends_on": {
                **after_init,
                "redis": {"condition": "service_healthy"},
                "agent": {"condition": "service_healthy"},
            },
            "healthcheck": _http_probe("http://127.0.0.1:8081/health"),
        }

    networks: dict[str, Any] = {
        "egress": {},
        "agents": {"internal": True},
        "state": {"internal": True},
    }
    volumes: dict[str, Any] = {}
    if needs_executor:
        assert config.sandbox is not None
        mount_srcs = [str(config.resolve_path(m.src)) for m in config.sandbox.mounts]
        networks["jobs"] = {"internal": True}
        volumes["docker-sock"] = {}
        services["executor"] = {
            **_hardened(config, seccomp_file, user),
            "command": [
                "executor-worker",
                CONFIG_PATH,
                "--docker-socket",
                f"{docker_dir}/docker.sock",
                "--jobs-dir",
                str(jobs),
            ],
            "networks": ["jobs"],
            "secrets": ["saf_bus_executor"],
            "volumes": [docker_vol, f"{jobs}:{jobs}", cfg_mount, audit_mount["executor"]]
            + [f"{src}:{src}:ro" for src in mount_srcs]
            + outputs,
            "depends_on": {
                **after_init,
                "redis": {"condition": "service_healthy"},
                "docker-proxy": {"condition": "service_healthy"},
            },
            "deploy": {"replicas": config.cluster.executors},
            "healthcheck": {
                "test": ["CMD", "saf", "probe-file", "/tmp/saf-worker-alive", "--max-age", "30"],
                "interval": "5s",
                "timeout": "5s",
                "retries": 30,
                "start_period": "10s",
            },
        }
        services["docker-proxy"] = {
            **_hardened(config, seccomp_file, "0:0"),
            "command": [
                "docker-proxy",
                CONFIG_PATH,
                "--socket",
                f"{docker_dir}/docker.sock",
                "--jobs-dir",
                str(jobs),
                "--stage-dir",
                str(stage),
            ],
            "network_mode": "none",
            "volumes": [
                docker_vol,
                f"{jobs}:{jobs}:ro",
                f"{stage}:{stage}",
                "/var/run/docker.sock:/var/run/docker.sock",
                cfg_mount,
                audit_mount["docker-proxy"],
            ],
            "depends_on": after_init,
            "healthcheck": _probe(f"{docker_dir}/docker.sock", "/_ping"),
        }

    add_data_services(
        config,
        services,
        networks,
        out,
        user,
        [f"gateway-{n}" for n in range(1, config.cluster.gateways + 1)],
    )
    compose: dict[str, Any] = {
        "name": project_name(config),
        "services": services,
        "networks": networks,
        "secrets": secrets,
    }
    if volumes:
        compose["volumes"] = volumes
    _add_build(config, compose, out)
    _limit_logs(config, compose)
    _label_inputs(compose, out)
    compose_file = out / "compose.yaml"
    compose_file.write_text(
        "# Generated by `saf up`. Do not edit; change config.yaml and run `saf up` again.\n"
        + yaml.safe_dump(compose, sort_keys=False, width=1000)
    )
    return Rendered(out, compose_file, project_name(config), compose, resolved)
