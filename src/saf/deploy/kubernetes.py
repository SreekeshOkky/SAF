"""Kubernetes manifests for the ``cluster`` profile (``saf k8s``).

Writes two files into ``.saf/k8s/``:

- ``saf.yaml``: namespaces, the gVisor RuntimeClass, service accounts and RBAC,
  network policies, the admission policy for sandbox pods, Redis, and the
  gateway, agent and executor Deployments. No secret values.
- ``secrets.yaml`` (mode 0600): generated Redis passwords and node token, and,
  unless ``--no-keys``, your model keys read from the environment or files your
  config names. Apply it, then delete it or keep it out of version control.

The layout matches ``saf up`` for the cluster profile. Only the gateways reach
the internet and hold keys. Agents reach only the gateways. Executors reach only
Redis and the Kubernetes API, where they may create sandbox pods in their own
namespace and nothing else. Sandbox pods have no network at all.
"""

from __future__ import annotations

import os
import re
import secrets as pysecrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..config.models import SAFConfig
from ..sandbox.kubernetes import (
    CONTAINER,
    SANDBOX_LABEL,
    SANDBOX_SERVICE_ACCOUNT,
    deadline_seconds,
)
from ..sandbox.spec import docker_bytes
from .cluster import EXECUTOR_COMMANDS

CONFIG_DIR = "/etc/saf"
CONFIG_PATH = f"{CONFIG_DIR}/config.yaml"
UID = 10001
REDIS_IMAGE = "redis:7-alpine"
REDIS_UID = 999
APP = "app.kubernetes.io/name"
PART = "app.kubernetes.io/component"


@dataclass
class K8sRendered:
    out_dir: Path
    manifests: Path
    secrets: Path
    documents: list[dict[str, Any]]
    secret_documents: list[dict[str, Any]]
    key_commands: list[str]


def _key_name(provider: str) -> str:
    return "key-" + re.sub(r"[^a-z0-9-]", "-", provider.lower())


def _labels(part: str) -> dict[str, str]:
    return {APP: "saf", PART: part}


def _pod_security(uid: int = UID) -> dict[str, Any]:
    return {
        "runAsNonRoot": True,
        "runAsUser": uid,
        "runAsGroup": uid,
        "fsGroup": uid,
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _container_security() -> dict[str, Any]:
    return {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "privileged": False,
        "capabilities": {"drop": ["ALL"]},
    }


def _exec_probe(*cmd: str, period: int = 10) -> dict[str, Any]:
    return {
        "exec": {"command": list(cmd)},
        "periodSeconds": period,
        "timeoutSeconds": 5,
        "failureThreshold": 6,
    }


def _secret_volume(name: str, secret: str) -> dict[str, Any]:
    return {"name": name, "secret": {"secretName": secret, "defaultMode": 0o440}}


def _deployment(
    config: SAFConfig,
    part: str,
    replicas: int,
    command: list[str],
    *,
    secrets: dict[str, str],
    ports: list[int],
    probe: dict[str, Any],
    service_account: str,
    automount: bool = False,
    image: str | None = None,
    uid: int = UID,
    extra_volumes: list[dict[str, Any]] | None = None,
    extra_mounts: list[dict[str, Any]] | None = None,
    with_config: bool = True,
) -> dict[str, Any]:
    k8s = config.kubernetes
    volumes: list[dict[str, Any]] = [
        {"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}}
    ]
    mounts: list[dict[str, Any]] = [{"name": "tmp", "mountPath": "/tmp"}]
    if with_config:
        volumes.append({"name": "config", "configMap": {"name": "saf-config"}})
        mounts.append({"name": "config", "mountPath": CONFIG_DIR, "readOnly": True})
    for vol, secret in secrets.items():
        volumes.append(_secret_volume(vol, secret))
        mounts.append({"name": vol, "mountPath": f"/run/saf/{vol}", "readOnly": True})
    volumes += extra_volumes or []
    mounts += extra_mounts or []
    memory = str(docker_bytes(k8s.memory.rstrip("iI")))
    spec: dict[str, Any] = {
        "serviceAccountName": service_account,
        "automountServiceAccountToken": automount,
        "enableServiceLinks": False,
        "securityContext": _pod_security(uid),
        "containers": [
            {
                "name": part,
                "image": image or k8s.image,
                "imagePullPolicy": "IfNotPresent",
                "args" if image is None else "command": command,
                "ports": [{"containerPort": p} for p in ports],
                "securityContext": _container_security(),
                "resources": {
                    "limits": {"memory": memory, "cpu": "1"},
                    "requests": {"memory": str(int(memory) // 2), "cpu": "100m"},
                },
                "volumeMounts": mounts,
                "readinessProbe": probe,
                "livenessProbe": {**probe, "initialDelaySeconds": 20},
            }
        ],
        "volumes": volumes,
    }
    if image is None and k8s.services_use_runtime_class:
        spec["runtimeClassName"] = k8s.runtime_class
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": f"saf-{part}", "namespace": k8s.namespace, "labels": _labels(part)},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": _labels(part)},
            "template": {"metadata": {"labels": _labels(part)}, "spec": spec},
        },
    }


def _service(config: SAFConfig, name: str, part: str, ports: dict[str, int]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": name,
            "namespace": config.kubernetes.namespace,
            "labels": _labels(part),
        },
        "spec": {
            "selector": _labels(part),
            "ports": [{"name": n, "port": p, "targetPort": p} for n, p in ports.items()],
        },
    }


def _netpol(ns: str, name: str, selector: dict, ingress=None, egress=None) -> dict[str, Any]:
    spec: dict[str, Any] = {"podSelector": selector, "policyTypes": ["Ingress", "Egress"]}
    if ingress:
        spec["ingress"] = ingress
    if egress:
        spec["egress"] = egress
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": name, "namespace": ns},
        "spec": spec,
    }


def _from(part: str) -> dict[str, Any]:
    return {"podSelector": {"matchLabels": _labels(part)}}


def _tcp(*ports: int) -> list[dict[str, Any]]:
    return [{"protocol": "TCP", "port": p} for p in ports]


DNS_EGRESS = {
    "to": [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
        }
    ],
    "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
}


def sandbox_admission_policy(config: SAFConfig) -> list[dict[str, Any]]:
    """Refuse any pod in the sandbox namespace that is not shaped like ``sandbox_pod``."""
    assert config.sandbox is not None
    k8s, sb = config.kubernetes, config.sandbox
    memory = docker_bytes(sb.limits.memory)
    c = "object.spec.containers"
    rules = [
        (
            f"object.spec.runtimeClassName == '{k8s.runtime_class}'",
            f"sandbox pods must use the {k8s.runtime_class} RuntimeClass",
        ),
        (
            f"object.spec.serviceAccountName == '{SANDBOX_SERVICE_ACCOUNT}'",
            f"sandbox pods run as the {SANDBOX_SERVICE_ACCOUNT} service account",
        ),
        (
            "has(object.spec.automountServiceAccountToken) && "
            "!object.spec.automountServiceAccountToken",
            "sandbox pods must not mount a service account token",
        ),
        (
            "!(has(object.spec.hostNetwork) && object.spec.hostNetwork) && "
            "!(has(object.spec.hostPID) && object.spec.hostPID) && "
            "!(has(object.spec.hostIPC) && object.spec.hostIPC)",
            "sandbox pods must not share host namespaces",
        ),
        (
            f"size({c}) == 1 && !has(object.spec.initContainers) && "
            "!has(object.spec.ephemeralContainers)",
            "sandbox pods have exactly one container",
        ),
        (
            f"{c}.all(c, c.name == '{CONTAINER}' && c.image == '{sb.image}')",
            f"sandbox pods must run {sb.image}",
        ),
        (
            f"{c}.all(c, has(c.securityContext) && "
            "has(c.securityContext.allowPrivilegeEscalation) && "
            "!c.securityContext.allowPrivilegeEscalation && "
            "has(c.securityContext.readOnlyRootFilesystem) && "
            "c.securityContext.readOnlyRootFilesystem && "
            "has(c.securityContext.capabilities) && "
            "c.securityContext.capabilities.drop == ['ALL'] && "
            "!has(c.securityContext.capabilities.add) && "
            "!(has(c.securityContext.privileged) && c.securityContext.privileged))",
            "sandbox containers must drop all capabilities, block privilege escalation "
            "and use a read-only root",
        ),
        (
            "has(object.spec.securityContext) && has(object.spec.securityContext.runAsNonRoot) && "
            "object.spec.securityContext.runAsNonRoot",
            "sandbox pods must run as non-root",
        ),
        (
            "!has(object.spec.volumes) || object.spec.volumes.all(v, has(v.emptyDir) || "
            "(has(v.configMap) && v.configMap.name == object.metadata.name))",
            "sandbox pods may mount only an emptyDir and their own code ConfigMap",
        ),
        (
            f"{c}.all(c, !has(c.envFrom) && (!has(c.env) || c.env.all(e, !has(e.valueFrom))))",
            "sandbox pods must not read secrets or other values into their environment",
        ),
        (
            f"{c}.all(c, !has(c.ports) && !has(c.volumeDevices))",
            "sandbox containers expose no ports or devices",
        ),
        (
            "has(object.spec.activeDeadlineSeconds) && "
            f"object.spec.activeDeadlineSeconds <= {deadline_seconds(sb)}",
            "sandbox pods need a deadline",
        ),
        (
            "object.spec.restartPolicy == 'Never' && object.spec.dnsPolicy == 'None'",
            "sandbox pods never restart and get no cluster DNS",
        ),
        (
            f"{c}.all(c, has(c.resources.limits) && 'memory' in c.resources.limits && "
            "'cpu' in c.resources.limits && "
            f"quantity(c.resources.limits.memory).compareTo(quantity('{memory}')) <= 0)",
            f"sandbox containers need a memory limit of at most {sb.limits.memory}",
        ),
        (
            f"has(object.metadata.labels) && object.metadata.labels['{SANDBOX_LABEL}'] == '1'",
            "sandbox pods carry the SAF sandbox label",
        ),
    ]
    policy = {
        "apiVersion": "admissionregistration.k8s.io/v1",
        "kind": "ValidatingAdmissionPolicy",
        "metadata": {"name": "saf-sandbox-pods"},
        "spec": {
            "failurePolicy": "Fail",
            "matchConstraints": {
                "resourceRules": [
                    {
                        "apiGroups": [""],
                        "apiVersions": ["v1"],
                        "operations": ["CREATE", "UPDATE"],
                        "resources": ["pods", "pods/ephemeralcontainers"],
                    }
                ]
            },
            "validations": [{"expression": e, "message": m} for e, m in rules],
        },
    }
    binding = {
        "apiVersion": "admissionregistration.k8s.io/v1",
        "kind": "ValidatingAdmissionPolicyBinding",
        "metadata": {"name": "saf-sandbox-pods"},
        "spec": {
            "policyName": "saf-sandbox-pods",
            "validationActions": ["Deny"],
            "matchResources": {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": k8s.sandbox_namespace}
                }
            },
        },
    }
    return [policy, binding]


def _resolved_config(raw: dict[str, Any], config: SAFConfig) -> dict[str, Any]:
    resolved = yaml.safe_load(yaml.safe_dump(raw))
    creds = {}
    for provider in sorted(config.key_providers):
        if config.credential_for(provider) is not None:
            creds[provider] = {"file": f"/run/saf/gateway/{_key_name(provider)}"}
    resolved["credentials"] = creds
    gateway = resolved.setdefault("gateway", {}) or {}
    resolved["gateway"] = gateway
    # Always: the cluster's client API refuses to run without a token (saf k8s
    # generates one when the config has none).
    gateway["client_token"] = {"file": "/run/saf/gateway/client-token"}
    gateway["audit"] = {"sink": "stdout"}
    tools = resolved.get("tools") or {}
    if config.tools.registry is not None:
        tools["registry"]["url"] = {"file": "/run/saf/gateway/registry-url"}
    if config.tools.graph is not None:
        tools["graph"]["auth"] = {"file": "/run/saf/gateway/graph-auth"}
    if config.tracing is not None:
        resolved["tracing"]["headers"] = {
            h: {"file": f"/run/saf/gateway/trace-{h}"} for h in config.tracing.headers
        }
    resolved["bus"] = {
        "url": {"file": "/run/saf/gateway/bus-url"},
        "prefix": config.bus.prefix,
    }
    if config.needs_executor:
        resolved["bus"]["executor_url"] = {"file": "/run/saf/executor/bus-url"}
    resolved.setdefault("cluster", {})
    resolved["cluster"] = {
        **(resolved["cluster"] or {}),
        "node_token": {"file": "/run/saf/node/token"},
    }
    resolved.pop("runtime_dir", None)
    return resolved


def _previous_secrets(path: Path) -> dict[str, str]:
    """Generated values from an earlier ``secrets.yaml``, if there is one."""
    found: dict[str, str] = {}
    try:
        docs = list(yaml.safe_load_all(path.read_text()))
    except (OSError, yaml.YAMLError):
        return found
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        name, data = doc.get("metadata", {}).get("name"), doc.get("stringData") or {}
        if name == "saf-node" and data.get("token"):
            found["node"] = data["token"]
        if name == "saf-gateway" and data.get("client-token"):
            found["client"] = data["client-token"]
        for secret, role in (("saf-gateway", "gateway"), ("saf-executor", "executor")):
            m = re.match(rf"redis://{role}:([^@]+)@saf-redis:", data.get("bus-url", ""))
            if name == secret and m:
                found[f"redis-{role}"] = m.group(1)
    return found


def render_kubernetes(
    config: SAFConfig, raw: dict[str, Any], out_dir: Path | None = None, keys: bool = True
) -> K8sRendered:
    k8s = config.kubernetes
    if config.profile != "cluster":
        raise ValueError("`saf k8s` needs `profile: cluster`")
    if not k8s.image:
        raise ValueError(
            "set kubernetes.image to a SAF image your cluster can pull "
            "(build one with `docker build` from this repo, see docs/cluster.md)"
        )
    if config.sandbox is not None and config.sandbox.mounts:
        raise ValueError("sandbox.mounts are not supported on Kubernetes")
    if config.sandbox is not None and config.sandbox.files:
        raise ValueError("sandbox.files is not supported on Kubernetes yet")
    if config.sandbox is not None and config.sandbox.packages:
        raise ValueError(
            "sandbox.packages is built on this machine, where your cluster can't pull it. Build "
            "an image with those packages, push it, and set sandbox.image (see docs/cluster.md)"
        )
    if config.tools.registry is not None and config.tools.registry.url is None:
        raise ValueError("on Kubernetes, set tools.registry.url to your Postgres with pgvector")
    if config.tools.graph is not None and config.tools.graph.url is None:
        raise ValueError("on Kubernetes, set tools.graph.url and auth to your Neo4j")
    if not k8s.redis and config.bus.url is None:
        raise ValueError("kubernetes.redis is off; set bus.url (and bus.executor_url)")
    out = (out_dir or config.base_dir / ".saf" / "k8s").resolve()
    out.mkdir(parents=True, exist_ok=True)
    ns, sns = k8s.namespace, k8s.sandbox_namespace
    needs_executor = config.needs_executor
    egress = bool(config.gateway.egress.allow)
    docs: list[dict[str, Any]] = []

    # ---- namespaces and runtime --------------------------------------------
    for name in (ns, sns):
        docs.append(
            {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {
                    "name": name,
                    "labels": {
                        "pod-security.kubernetes.io/enforce": "restricted",
                        "pod-security.kubernetes.io/enforce-version": "latest",
                    },
                },
            }
        )
    if k8s.create_runtime_class:
        docs.append(
            {
                "apiVersion": "node.k8s.io/v1",
                "kind": "RuntimeClass",
                "metadata": {"name": k8s.runtime_class},
                "handler": k8s.runtime_handler,
            }
        )

    # ---- config ------------------------------------------------------------
    resolved = _resolved_config(raw, config)
    docs.append(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "saf-config", "namespace": ns},
            "data": {"config.yaml": yaml.safe_dump(resolved, sort_keys=False)},
        }
    )

    # ---- service accounts and RBAC -----------------------------------------
    for part in ("gateway", "agent", "executor", "redis"):
        docs.append(
            {
                "apiVersion": "v1",
                "kind": "ServiceAccount",
                "metadata": {"name": f"saf-{part}", "namespace": ns},
                "automountServiceAccountToken": False,
            }
        )
    if needs_executor:
        docs += [
            {
                "apiVersion": "v1",
                "kind": "ServiceAccount",
                "metadata": {"name": SANDBOX_SERVICE_ACCOUNT, "namespace": sns},
                "automountServiceAccountToken": False,
            },
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "Role",
                "metadata": {"name": "saf-executor", "namespace": sns},
                "rules": [
                    {
                        "apiGroups": [""],
                        "resources": ["pods"],
                        "verbs": ["create", "get", "list", "delete"],
                    },
                    {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
                    {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["create"]},
                ],
            },
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "RoleBinding",
                "metadata": {"name": "saf-executor", "namespace": sns},
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "Role",
                    "name": "saf-executor",
                },
                "subjects": [{"kind": "ServiceAccount", "name": "saf-executor", "namespace": ns}],
            },
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "ClusterRole",
                "metadata": {"name": "saf-executor-runtimeclass"},
                "rules": [
                    {
                        "apiGroups": ["node.k8s.io"],
                        "resources": ["runtimeclasses"],
                        "resourceNames": [k8s.runtime_class],
                        "verbs": ["get"],
                    }
                ],
            },
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "ClusterRoleBinding",
                "metadata": {"name": "saf-executor-runtimeclass"},
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "ClusterRole",
                    "name": "saf-executor-runtimeclass",
                },
                "subjects": [{"kind": "ServiceAccount", "name": "saf-executor", "namespace": ns}],
            },
            *sandbox_admission_policy(config),
        ]

    # ---- network policies --------------------------------------------------
    docs.append(_netpol(ns, "saf-default-deny", {}))
    docs.append(_netpol(sns, "saf-sandbox-deny-all", {}))
    docs.append(
        _netpol(
            ns,
            "saf-gateway",
            {"matchLabels": _labels("gateway")},
            ingress=[
                {"ports": _tcp(8080)},  # the client API; put an ingress or load balancer here
                {"from": [_from("agent")], "ports": _tcp(8081, *([3128] if egress else []))},
            ],
            egress=[
                DNS_EGRESS,
                {"to": [_from("redis")], "ports": _tcp(6379)},
                {"to": [_from("agent")], "ports": _tcp(8090)},
                # Model providers and egress for agent tools. Never the cloud metadata service.
                {"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["169.254.0.0/16"]}}]},
            ],
        )
    )
    docs.append(
        _netpol(
            ns,
            "saf-agent",
            {"matchLabels": _labels("agent")},
            ingress=[{"from": [_from("gateway")], "ports": _tcp(8090)}],
            egress=[
                DNS_EGRESS,
                {"to": [_from("gateway")], "ports": _tcp(8081, *([3128] if egress else []))},
            ],
        )
    )
    if k8s.redis:
        docs.append(
            _netpol(
                ns,
                "saf-redis",
                {"matchLabels": _labels("redis")},
                ingress=[{"from": [_from("gateway"), _from("executor")], "ports": _tcp(6379)}],
            )
        )
    if needs_executor:
        api = {"ports": _tcp(443, 6443)}
        if k8s.api_server_cidr:
            api["to"] = [{"ipBlock": {"cidr": k8s.api_server_cidr}}]
        docs.append(
            _netpol(
                ns,
                "saf-executor",
                {"matchLabels": _labels("executor")},
                egress=[DNS_EGRESS, {"to": [_from("redis")], "ports": _tcp(6379)}, api],
            )
        )

    # ---- secrets -----------------------------------------------------------
    secrets_file = out / "secrets.yaml"
    old = _previous_secrets(secrets_file)
    # Reuse earlier values: running pods keep the ones they started with.
    redis_pw = {
        r: old.get(f"redis-{r}") or pysecrets.token_urlsafe(32) for r in ("gateway", "executor")
    }
    prefix = config.bus.prefix
    gateway_data: dict[str, str] = {}
    key_commands: list[str] = []
    for provider, ref in sorted((p, config.credential_for(p)) for p in config.key_providers):
        if ref is None:
            continue
        if keys and ref.is_available():
            gateway_data[_key_name(provider)] = ref.resolve()
        else:
            key_commands.append(f"{_key_name(provider)}=<{ref.describe()}>")
    for key, ref in (
        ("registry-url", config.tools.registry.url if config.tools.registry else None),
        ("graph-auth", config.tools.graph.auth if config.tools.graph else None),
        *((f"trace-{h}", r) for h, r in (config.tracing.headers if config.tracing else {}).items()),
    ):
        if ref is None:
            continue
        if keys and ref.is_available():
            gateway_data[key] = ref.resolve()
        else:
            key_commands.append(f"{key}=<{ref.describe()}>")
    if config.gateway.client_token is not None:
        token = config.gateway.client_token
        if keys and token.is_available():
            gateway_data["client-token"] = token.resolve()
        else:
            key_commands.append(f"client-token=<{token.describe()}>")
    else:
        # Every pod in the cluster can reach port 8080, so the API always needs a token.
        gateway_data["client-token"] = old.get("client") or pysecrets.token_urlsafe(32)
    executor_url = ""
    if k8s.redis:
        gateway_data["bus-url"] = f"redis://gateway:{redis_pw['gateway']}@saf-redis:6379/0"
        executor_url = f"redis://executor:{redis_pw['executor']}@saf-redis:6379/0"
    else:
        assert config.bus.url is not None
        gateway_data["bus-url"] = config.bus.url.resolve()
        executor_url = (config.bus.executor_url or config.bus.url).resolve()
    node = (
        config.cluster.node_token.resolve()
        if config.cluster.node_token is not None
        else old.get("node") or pysecrets.token_urlsafe(32)
    )

    def secret(name: str, data: dict[str, str]) -> dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": name, "namespace": ns},
            "stringData": data,
        }

    secret_docs = [secret("saf-gateway", gateway_data), secret("saf-node", {"token": node})]
    if needs_executor:
        secret_docs.append(secret("saf-executor", {"bus-url": executor_url}))
    if k8s.redis:
        acl = (
            "user default off resetkeys -@all\n"
            "user health on nopass resetkeys resetchannels -@all +ping\n"
            f"user gateway on >{redis_pw['gateway']} resetchannels ~{prefix}:* "
            "+@all -@dangerous\n"
            f"user executor on >{redis_pw['executor']} resetchannels ~{prefix}:jobs "
            f"~{prefix}:result:* -@all {EXECUTOR_COMMANDS}\n"
        )
        secret_docs.append(secret("saf-redis", {"users.acl": acl}))

    # ---- workloads ---------------------------------------------------------
    if k8s.redis:
        docs.append(
            _deployment(
                config,
                "redis",
                1,
                [
                    "redis-server",
                    "--aclfile",
                    "/run/saf/redis/users.acl",
                    "--save",
                    "",
                    "--appendonly",
                    "no",
                    "--protected-mode",
                    "no",
                    "--port",
                    "6379",
                ],
                secrets={"redis": "saf-redis"},
                ports=[6379],
                probe=_exec_probe(
                    "redis-cli", "--user", "health", "--pass", "x", "--no-auth-warning", "ping"
                ),
                service_account="saf-redis",
                image=REDIS_IMAGE,
                uid=REDIS_UID,
                extra_volumes=[{"name": "data", "emptyDir": {"sizeLimit": "64Mi"}}],
                extra_mounts=[{"name": "data", "mountPath": "/data"}],
                with_config=False,
            )
        )
        docs.append(_service(config, "saf-redis", "redis", {"redis": 6379}))

    agent_args = ["cluster-agent", CONFIG_PATH, "--gateway-url", "http://saf-gateway-internal:8081"]
    if egress:
        agent_args += ["--egress-url", "http://saf-gateway-internal:3128"]
    docs.append(
        _deployment(
            config,
            "agent",
            config.cluster.agents,
            agent_args,
            secrets={"node": "saf-node"},
            ports=[8090],
            probe=_exec_probe("saf", "probe", "--url", "http://127.0.0.1:8090/health"),
            service_account="saf-agent",
        )
    )
    docs.append(_service(config, "saf-agent", "agent", {"agent": 8090}))

    docs.append(
        _deployment(
            config,
            "gateway",
            config.cluster.gateways,
            ["cluster-gateway", CONFIG_PATH, "--agent-url", "http://saf-agent:8090"],
            secrets={"gateway": "saf-gateway", "node": "saf-node"},
            ports=[8080, 8081, *([3128] if egress else [])],
            probe=_exec_probe("saf", "probe", "--url", "http://127.0.0.1:8081/health"),
            service_account="saf-gateway",
        )
    )
    docs.append(_service(config, "saf-gateway", "gateway", {"api": 8080}))
    docs.append(
        _service(
            config,
            "saf-gateway-internal",
            "gateway",
            {"internal": 8081, **({"egress": 3128} if egress else {})},
        )
    )

    if needs_executor:
        docs.append(
            _deployment(
                config,
                "executor",
                config.cluster.executors,
                [
                    "executor-worker",
                    CONFIG_PATH,
                    "--kubernetes-namespace",
                    sns,
                    "--runtime-class",
                    k8s.runtime_class,
                    "--jobs-dir",
                    "/tmp",
                ],
                secrets={"executor": "saf-executor"},
                ports=[],
                probe=_exec_probe("saf", "probe-file", "/tmp/saf-worker-alive", "--max-age", "30"),
                service_account="saf-executor",
                automount=True,
            )
        )

    manifests = out / "saf.yaml"
    header = "# Generated by `saf k8s`. Do not edit; change config.yaml and run it again.\n"
    manifests.write_text(header + yaml.safe_dump_all(docs, sort_keys=False, width=1000))
    fd = os.open(secrets_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# Generated by `saf k8s`. Holds secrets: apply it, then keep it private.\n")
        f.write(yaml.safe_dump_all(secret_docs, sort_keys=False, width=1000))
    return K8sRendered(out, manifests, secrets_file, docs, secret_docs, key_commands)
