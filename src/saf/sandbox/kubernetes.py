"""Kubernetes backend: one pod per run, in the sandbox namespace, under gVisor.

Used by executor pods made with ``saf k8s``. For each run the executor creates
a pod, then a ConfigMap holding the code, owned by the pod so it goes when the
pod goes. The pod:

- runs under the gVisor RuntimeClass, as nobody, with no capabilities, no
  privilege escalation, a read-only root and a memory-backed ``/tmp``;
- has no service account token, no service links and no DNS;
- sits in a namespace whose NetworkPolicy denies all traffic, and whose
  ValidatingAdmissionPolicy refuses any pod that is not shaped like this one,
  so a compromised executor cannot create a stronger pod;
- has ``activeDeadlineSeconds``, so Kubernetes stops it even if its executor dies.

The executor's service account may only create, read and delete pods and
ConfigMaps in that namespace and read pod logs: no exec, attach or secrets.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from ..config.models import SandboxConfig
from .base import RunResult, StagedMount
from .docker import SandboxUnavailable
from .files import FileChannel
from .spec import SANDBOX_ENV, docker_bytes, sandbox_command

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
SANDBOX_LABEL = "saf.dev/sandbox"
CONTAINER = "sandbox"
# Has no permissions, and its token is never mounted.
SANDBOX_SERVICE_ACCOUNT = "saf-sandbox"
# Extra time on top of the run's limit for the pod to start and stop.
DEADLINE_SLACK = 60
# How often an executor looks for sandbox pods left by executors that died.
SWEEP_EVERY = 300.0


def _user(user: str) -> tuple[int, int]:
    uid, _, gid = user.partition(":")
    return int(uid), int(gid or uid)


def deadline_seconds(config: SandboxConfig) -> int:
    return int(config.limits.timeout) + DEADLINE_SLACK


def sandbox_pod(config: SandboxConfig, name: str, runtime_class: str) -> dict[str, Any]:
    """The only pod shape the sandbox namespace's admission policy accepts."""
    lim = config.limits
    uid, gid = _user(config.user)
    # Sizes use Docker's rule (256m is 256 MiB); Kubernetes wants plain bytes.
    memory, tmp = str(docker_bytes(lim.memory)), str(docker_bytes(lim.tmp))
    resources = {"cpu": f"{lim.cpus:g}", "memory": memory}
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "labels": {SANDBOX_LABEL: "1"}},
        "spec": {
            "runtimeClassName": runtime_class,
            "serviceAccountName": SANDBOX_SERVICE_ACCOUNT,
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "hostNetwork": False,
            "hostPID": False,
            "hostIPC": False,
            "dnsPolicy": "None",
            "dnsConfig": {"nameservers": ["127.0.0.1"]},
            "activeDeadlineSeconds": deadline_seconds(config),
            "terminationGracePeriodSeconds": 0,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": uid,
                "runAsGroup": gid,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": CONTAINER,
                    "image": config.image,
                    "imagePullPolicy": "IfNotPresent",
                    "command": sandbox_command(config),
                    "workingDir": "/tmp",
                    "env": [
                        {"name": k, "value": v}
                        for k, _, v in (e.partition("=") for e in SANDBOX_ENV)
                    ],
                    "resources": {"limits": resources, "requests": resources},
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "privileged": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [
                        {"name": "code", "mountPath": "/sandbox", "readOnly": True},
                        {"name": "tmp", "mountPath": "/tmp"},
                    ],
                }
            ],
            "volumes": [
                {"name": "code", "configMap": {"name": name, "defaultMode": 0o444}},
                {"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": tmp}},
            ],
        },
    }


class KubernetesBackend:
    name = "kubernetes"

    def __init__(
        self,
        config: SandboxConfig,
        namespace: str,
        runtime_class: str = "gvisor",
        api: str | None = None,
        token: str | None = None,
        ca: str | bool | None = None,
    ):
        if config.mounts:
            raise SandboxUnavailable("sandbox.mounts are not supported on Kubernetes")
        if config.packages:
            raise SandboxUnavailable("sandbox.packages is not supported on Kubernetes")
        if config.files:
            raise SandboxUnavailable("sandbox.files is not supported on Kubernetes")
        self.config = config
        self.namespace = namespace
        self.runtime_class = runtime_class
        host = os.environ.get("KUBERNETES_SERVICE_HOST")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        self.api = api or (f"https://{host}:{port}" if host else "")
        self._token = token
        self.ca = ca if ca is not None else str(SA_DIR / "ca.crt")
        self._last_sweep = 0.0

    def _client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        if not self.api:
            raise SandboxUnavailable("not running in Kubernetes (no KUBERNETES_SERVICE_HOST)")
        # The token rotates; read it for each client.
        token = self._token or (SA_DIR / "token").read_text().strip()
        return httpx.AsyncClient(
            base_url=self.api,
            headers={"authorization": f"Bearer {token}"},
            verify=self.ca,
            timeout=httpx.Timeout(timeout, connect=5.0),
            trust_env=False,
        )

    def _ns(self, kind: str, name: str = "") -> str:
        path = f"/api/v1/namespaces/{self.namespace}/{kind}"
        return f"{path}/{name}" if name else path

    async def prepare(self) -> None:
        async with self._client() as client:
            try:
                r = await client.get(self._ns("pods"), params={"limit": "1"})
            except httpx.HTTPError as e:
                raise SandboxUnavailable(f"cannot reach the Kubernetes API: {e}") from e
            if r.status_code != 200:
                raise SandboxUnavailable(
                    f"cannot list pods in {self.namespace}: {r.status_code} {r.text[:300]}"
                )
            rc = await client.get(f"/apis/node.k8s.io/v1/runtimeclasses/{self.runtime_class}")
            if rc.status_code == 404:
                raise SandboxUnavailable(f"RuntimeClass {self.runtime_class!r} does not exist")
            await self.sweep(client)

    async def sweep(self, client: httpx.AsyncClient) -> int:
        """Delete sandbox pods (and so their ConfigMaps) left by executors that died.

        A live executor is done with its pod within ``deadline_seconds + 10`` of
        creating it, so only pods older than that, with room to spare, are removed.
        """
        self._last_sweep = time.monotonic()
        r = await client.get(self._ns("pods"), params={"labelSelector": f"{SANDBOX_LABEL}=1"})
        if r.status_code != 200:
            return 0
        cutoff = time.time() - deadline_seconds(self.config) - 2 * DEADLINE_SLACK
        removed = 0
        for pod in r.json().get("items") or []:
            meta = pod.get("metadata") or {}
            try:
                created = datetime.fromisoformat(
                    meta["creationTimestamp"].replace("Z", "+00:00")
                ).timestamp()
            except (KeyError, ValueError, AttributeError):
                continue
            if created < cutoff:
                await client.delete(
                    self._ns("pods", meta["name"]), params={"gracePeriodSeconds": "0"}
                )
                removed += 1
        return removed

    async def run(
        self, script_dir: Path, mounts: list[StagedMount], files: FileChannel | None = None
    ) -> RunResult:
        if mounts:
            raise SandboxUnavailable("sandbox.mounts are not supported on Kubernetes")
        lim = self.config.limits
        name = f"saf-job-{uuid.uuid4().hex[:16]}"
        code = (script_dir / "main.py").read_text()
        started = time.monotonic()
        async with self._client(timeout=30) as client:
            r = await client.post(
                self._ns("pods"), json=sandbox_pod(self.config, name, self.runtime_class)
            )
            if r.status_code != 201:
                raise SandboxUnavailable(f"cannot create sandbox pod: {r.text[:500]}")
            uid = r.json()["metadata"]["uid"]
            try:
                cm = {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {
                        "name": name,
                        "labels": {SANDBOX_LABEL: "1"},
                        "ownerReferences": [
                            {"apiVersion": "v1", "kind": "Pod", "name": name, "uid": uid}
                        ],
                    },
                    "data": {"main.py": code},
                }
                r = await client.post(self._ns("configmaps"), json=cm)
                if r.status_code != 201:
                    raise SandboxUnavailable(f"cannot store the sandbox code: {r.text[:500]}")
                exit_code, timed_out = await self._wait(client, name)
                logs = await client.get(
                    self._ns("pods", name) + "/log",
                    params={"container": CONTAINER, "limitBytes": str(lim.output + 1)},
                )
                text = logs.text if logs.status_code == 200 else ""
            finally:
                await client.delete(self._ns("pods", name), params={"gracePeriodSeconds": "0"})
                if time.monotonic() - self._last_sweep > SWEEP_EVERY:
                    try:
                        await self.sweep(client)
                    except httpx.HTTPError:
                        pass
        raw = text.encode()
        cut = len(raw) > lim.output
        return RunResult(
            exit_code=exit_code,
            # Kubernetes keeps one log stream per container: stdout and stderr together.
            stdout=raw[: lim.output].decode("utf-8", "replace"),
            stderr="",
            stdout_truncated=cut,
            timed_out=timed_out or exit_code == 124,
            duration_ms=round((time.monotonic() - started) * 1000),
        )

    async def _wait(self, client: httpx.AsyncClient, name: str) -> tuple[int, bool]:
        deadline = time.monotonic() + deadline_seconds(self.config) + 10
        while time.monotonic() < deadline:
            r = await client.get(self._ns("pods", name))
            if r.status_code == 200:
                status = r.json().get("status") or {}
                if status.get("reason") == "DeadlineExceeded":
                    return -1, True
                for cs in status.get("containerStatuses") or []:
                    done = (cs.get("state") or {}).get("terminated")
                    if done is not None:
                        return int(done.get("exitCode", -1)), False
                if status.get("phase") == "Failed":
                    return -1, False
            await asyncio.sleep(0.5)
        return -1, True

    def describe(self) -> dict[str, object]:
        return {
            "backend": "kubernetes",
            "runtime": self.runtime_class,
            "namespace": self.namespace,
            "image": self.config.image,
            "network": "none",
            "memory": self.config.limits.memory,
            "timeout_s": self.config.limits.timeout,
        }
