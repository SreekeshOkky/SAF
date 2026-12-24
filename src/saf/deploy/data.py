"""Postgres (pgvector) and Neo4j for the script registry and the knowledge graph.

When ``tools.registry`` or ``tools.graph`` is on and has no URL, ``saf up`` runs
the database itself:

- on a ``data`` network that is internal (no internet) and that only the
  gateways and the databases join, so agents and executors cannot reach them;
- with a password generated on the first ``saf up`` and kept with the data in
  ``.saf/data`` (mode 0700), which survives ``saf down``;
- as the SAF service user, with no capabilities and no privilege escalation.

When the config gives a URL, the gateway uses that database instead.
"""

from __future__ import annotations

import secrets as pysecrets
from pathlib import Path
from typing import Any

from ..config.models import SAFConfig

REGISTRY_SERVICE = "registry-db"
GRAPH_SERVICE = "graph-db"
# Secrets only the database containers need, never the gateway.
DB_ONLY = ("saf_registry_pass",)


def _secret_file(config: SAFConfig, ref, secrets_dir: Path, name: str) -> str:
    from .compose import _write_secret

    return (
        _write_secret(secrets_dir, name, ref.resolve())
        if ref.env
        else str(config.resolve_path(ref.file))
    )


def _once(secrets_dir: Path, name: str) -> Path:
    """A database password, generated on the first ``saf up``.

    It lives with the data in ``.saf/data/secrets`` rather than in
    ``.saf/secrets``: the database keeps the password it was created with, so it
    must survive ``saf down``. Delete ``.saf/data`` to start the databases afresh.
    """
    from .compose import _write_secret

    keep = secrets_dir.parent / "data" / "secrets"
    keep.parent.mkdir(exist_ok=True)
    path = keep / name
    if not path.exists():
        # Hex, because Neo4j's image passes the password as a command argument, and one
        # that starts with "-" (1 in 64 from ``token_urlsafe``) is read as an option.
        _write_secret(keep, name, pysecrets.token_hex(24))
    return path


def resolve_data(
    config: SAFConfig, resolved: dict[str, Any], secrets: dict[str, dict], secrets_dir: Path
) -> None:
    """Point the containers' config at secret files for the registry and the graph."""
    from .compose import _write_secret

    tools = resolved.get("tools") or {}
    reg, graph = config.tools.registry, config.tools.graph
    if reg is not None:
        if reg.url is not None:
            source = _secret_file(config, reg.url, secrets_dir, "saf_registry_url")
        else:
            kept = _once(secrets_dir, "saf_registry_pass")
            password = kept.read_text().strip()
            secrets["saf_registry_pass"] = {"file": str(kept)}
            source = _write_secret(
                secrets_dir,
                "saf_registry_url",
                f"postgresql://saf:{password}@{REGISTRY_SERVICE}:5432/saf",
            )
        secrets["saf_registry_url"] = {"file": source}
        tools["registry"]["url"] = {"file": "/run/secrets/saf_registry_url"}
    if graph is not None:
        if graph.auth is not None:
            source = _secret_file(config, graph.auth, secrets_dir, "saf_graph_auth")
        else:
            password = _once(secrets_dir, "saf_graph_pass").read_text().strip()
            source = _write_secret(secrets_dir, "saf_graph_auth", f"neo4j/{password}")
            tools["graph"]["url"] = f"bolt://{GRAPH_SERVICE}:7687"
        secrets["saf_graph_auth"] = {"file": source}
        tools["graph"]["auth"] = {"file": "/run/secrets/saf_graph_auth"}


def add_data_services(
    config: SAFConfig,
    services: dict[str, Any],
    networks: dict[str, Any],
    out: Path,
    user: str,
    gateways: list[str],
) -> None:
    """Add the database containers ``saf up`` runs, and join the gateways to them."""
    want_registry = config.tools.registry is not None and config.tools.registry.url is None
    want_graph = config.tools.graph is not None and config.tools.graph.url is None
    if not (want_registry or want_graph):
        return
    networks["data"] = {"internal": True}
    data = out / "data"
    data.mkdir(exist_ok=True)
    dirs = []
    hardened = {
        "user": user,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": "1g",
        "pids_limit": 512,
        "restart": "unless-stopped",
        "networks": ["data"],
        "depends_on": {"init": {"condition": "service_completed_successfully"}},
    }
    if want_registry:
        d = data / "registry"
        d.mkdir(exist_ok=True)
        dirs.append(d)
        services[REGISTRY_SERVICE] = {
            **hardened,
            "image": config.compose.registry_image,
            "read_only": True,
            "environment": {
                "POSTGRES_USER": "saf",
                "POSTGRES_DB": "saf",
                "POSTGRES_PASSWORD_FILE": "/run/secrets/saf_registry_pass",
                "PGDATA": "/var/lib/postgresql/data/pgdata",
            },
            "secrets": ["saf_registry_pass"],
            "volumes": [f"{d}:/var/lib/postgresql/data"],
            "tmpfs": [
                "/var/run/postgresql:rw,nosuid,nodev,size=8m",
                "/tmp:rw,noexec,nosuid,nodev,size=64m",
            ],
            "shm_size": "128m",
            "healthcheck": {
                "test": ["CMD", "pg_isready", "-U", "saf", "-d", "saf", "-h", "127.0.0.1"],
                "interval": "2s",
                "timeout": "5s",
                "retries": 60,
            },
        }
    if want_graph:
        d = data / "graph"
        d.mkdir(exist_ok=True)
        dirs.append(d)
        services[GRAPH_SERVICE] = {
            **hardened,
            "image": config.compose.graph_image,
            "environment": {
                "NEO4J_AUTH_FILE": "/run/secrets/saf_graph_auth",
                "NEO4J_server_memory_heap_max__size": "512m",
                "NEO4J_server_memory_pagecache_size": "128m",
                # No browser or HTTP API: the gateway uses Bolt only.
                "NEO4J_server_http_enabled": "false",
                "NEO4J_dbms_usage__report_enabled": "false",
            },
            "secrets": ["saf_graph_auth"],
            "volumes": [f"{d}:/data"],
            "tmpfs": ["/logs:rw,nosuid,nodev,size=64m"],
            "healthcheck": {
                "test": ["CMD-SHELL", "bash -c '</dev/tcp/127.0.0.1/7687'"],
                "interval": "3s",
                "timeout": "5s",
                "retries": 80,
                "start_period": "10s",
            },
        }
    init = services["init"]
    paths = " ".join(str(d) for d in dirs)
    init["command"] = [init["command"][0] + f" && chown {user} {paths} && chmod 0700 {paths}"]
    init["volumes"] = [*init["volumes"], *(f"{d}:{d}" for d in dirs)]
    for name in gateways:
        gw = services[name]
        nets = gw["networks"]
        if isinstance(nets, list):
            nets.append("data")
        else:
            nets["data"] = {}
        deps = gw.setdefault("depends_on", {})
        if want_registry:
            deps[REGISTRY_SERVICE] = {"condition": "service_healthy"}
        if want_graph:
            deps[GRAPH_SERVICE] = {"condition": "service_healthy"}
