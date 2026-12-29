"""Kubernetes manifests (``saf k8s``) and the Kubernetes sandbox backend.

The first tests only render. The rest run against a real API server (etcd and
kube-apiserver from the Kubernetes envtest binaries) to check that the
manifests apply, that the executor's service account can do only what it
needs, and that the admission policy refuses every weaker sandbox pod. No
kubelet runs there, so the tests play its part by setting pod status.

Point SAF_K8S_ASSETS at a folder holding ``etcd``, ``kube-apiserver`` and
``kubectl`` (``setup-envtest`` downloads them) to run the API server tests.
"""

from __future__ import annotations

import asyncio
import copy
import os
import stat
import subprocess
import textwrap
import time
from pathlib import Path

import httpx
import pytest
import yaml

from saf.config.loader import load_config
from saf.deploy.kubernetes import render_kubernetes
from saf.sandbox.kubernetes import KubernetesBackend, sandbox_pod

from .conftest import free_port

KEY = "sk-k8s-test-key"
CONFIG = """\
name: k8s-test
profile: cluster
agent:
  model: anthropic:claude-sonnet-5-5
sandbox:
  limits: {memory: 128m, timeout: 8}
gateway:
  client_token: {env: SAF_K8S_CLIENT}
  egress: {allow: [example.com]}
credentials:
  anthropic: {env: SAF_K8S_KEY}
kubernetes:
  image: saf-agent:test
"""


def _render(tmp_path, monkeypatch, text: str = CONFIG, keys: bool = True):
    monkeypatch.setenv("SAF_K8S_KEY", KEY)
    monkeypatch.setenv("SAF_K8S_CLIENT", "client-token-value")
    path = tmp_path / "config.yaml"
    path.write_text(text)
    config = load_config(path, check_credentials=False).config
    return config, render_kubernetes(config, yaml.safe_load(text), keys=keys)


def _kinds(docs, kind):
    return {d["metadata"]["name"]: d for d in docs if d["kind"] == kind}


# ---- rendering ------------------------------------------------------------------


def test_manifests_hold_no_secret_values(tmp_path, monkeypatch):
    _, r = _render(tmp_path, monkeypatch)
    text = r.manifests.read_text()
    assert KEY not in text and "client-token-value" not in text
    assert "redis://" not in text
    secrets = r.secrets.read_text()
    assert KEY in secrets and "client-token-value" in secrets
    assert stat.S_IMODE(r.secrets.stat().st_mode) == 0o600


def test_keys_can_be_left_out(tmp_path, monkeypatch):
    _, r = _render(tmp_path, monkeypatch, keys=False)
    assert KEY not in r.secrets.read_text()
    assert any(line.startswith("key-anthropic=") for line in r.key_commands)


def test_collector_headers_go_to_the_gateway_only(tmp_path, monkeypatch):
    monkeypatch.setenv("SAF_OTEL", "otel-secret-value")
    tracing = "tracing: {endpoint: 'https://otel.example.com', headers: {x-key: {env: SAF_OTEL}}}\n"
    _, r = _render(tmp_path, monkeypatch, CONFIG + tracing)
    assert "otel-secret-value" not in r.manifests.read_text()
    docs = r.secret_documents
    holders = [d["metadata"]["name"] for d in docs if "trace-x-key" in d["stringData"]]
    assert holders == ["saf-gateway"]
    config = next(d for d in r.documents if d["kind"] == "ConfigMap")["data"]["config.yaml"]
    assert yaml.safe_load(config)["tracing"]["headers"] == {
        "x-key": {"file": "/run/saf/gateway/trace-x-key"}
    }


def test_generated_secrets_are_reused(tmp_path, monkeypatch):
    _, first = _render(tmp_path, monkeypatch)
    before = first.secrets.read_text()
    _, second = _render(tmp_path, monkeypatch)
    assert second.secrets.read_text() == before


def test_only_the_executor_gets_a_service_account_token(tmp_path, monkeypatch):
    _, r = _render(tmp_path, monkeypatch)
    deployments = _kinds(r.documents, "Deployment")
    assert set(deployments) == {"saf-redis", "saf-agent", "saf-gateway", "saf-executor"}
    for name, d in deployments.items():
        spec = d["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is (name == "saf-executor"), name
        c = spec["containers"][0]["securityContext"]
        assert c["readOnlyRootFilesystem"] and not c["allowPrivilegeEscalation"]
        assert c["capabilities"] == {"drop": ["ALL"]}
        if name != "saf-redis":
            assert spec["runtimeClassName"] == "gvisor"
    for ns in _kinds(r.documents, "Namespace").values():
        assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"


def test_sandbox_namespace_denies_all_traffic(tmp_path, monkeypatch):
    _, r = _render(tmp_path, monkeypatch)
    pol = _kinds(r.documents, "NetworkPolicy")["saf-sandbox-deny-all"]
    assert pol["metadata"]["namespace"] == "saf-sandbox"
    assert pol["spec"]["podSelector"] == {}
    assert pol["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert "ingress" not in pol["spec"] and "egress" not in pol["spec"]
    agent = _kinds(r.documents, "NetworkPolicy")["saf-agent"]["spec"]["egress"]
    # DNS, then the gateway only: never Redis, executors or the internet.
    assert [list(e["to"][0]) for e in agent] == [
        ["namespaceSelector", "podSelector"],
        ["podSelector"],
    ]
    assert agent[1]["to"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == (
        "gateway"
    )


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("", "set kubernetes.image"),
        ("kubernetes: {image: x, redis: false}\n", "set bus.url"),
    ],
)
def test_render_refuses_incomplete_configs(tmp_path, monkeypatch, extra, message):
    text = CONFIG.split("kubernetes:")[0] + extra
    with pytest.raises(ValueError, match=message):
        _render(tmp_path, monkeypatch, text)


def test_render_refuses_sandbox_mounts(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    text = CONFIG.replace(
        "  limits: {memory: 128m, timeout: 8}",
        "  limits: {memory: 128m, timeout: 8}\n  mounts: [{src: ./data, dst: /data}]",
    )
    with pytest.raises(ValueError, match="mounts"):
        _render(tmp_path, monkeypatch, text)


# ---- against a real API server ------------------------------------------------------

ASSETS = os.environ.get("SAF_K8S_ASSETS")
needs_api = pytest.mark.skipif(
    not (ASSETS and Path(ASSETS, "kube-apiserver").exists()),
    reason="set SAF_K8S_ASSETS to the envtest binaries (etcd, kube-apiserver, kubectl)",
)
ADMIN = "saf-test-admin-token"


class Api:
    def __init__(self, url: str, kubectl: str):
        self.url = url
        self.kubectl_bin = kubectl
        self.admin = self.client(ADMIN)

    def client(self, token: str) -> httpx.Client:
        return httpx.Client(
            base_url=self.url,
            headers={"authorization": f"Bearer {token}"},
            verify=False,
            timeout=30,
            trust_env=False,
        )

    def kubectl(self, *args: str, input: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                self.kubectl_bin,
                "--server",
                self.url,
                "--token",
                ADMIN,
                "--insecure-skip-tls-verify",
                *args,
            ],
            input=input,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def token(self, sa: str, ns: str = "saf") -> str:
        r = self.admin.post(
            f"/api/v1/namespaces/{ns}/serviceaccounts/{sa}/token",
            json={
                "apiVersion": "authentication.k8s.io/v1",
                "kind": "TokenRequest",
                "spec": {"expirationSeconds": 3600},
            },
        )
        assert r.status_code == 201, r.text
        return r.json()["status"]["token"]


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    if not (ASSETS and Path(ASSETS, "kube-apiserver").exists()):
        pytest.skip("no envtest binaries")
    root = tmp_path_factory.mktemp("apiserver")
    subprocess.run(
        ["openssl", "genrsa", "-out", root / "sa.key", "2048"], check=True, capture_output=True
    )
    subprocess.run(
        ["openssl", "rsa", "-in", root / "sa.key", "-pubout", "-out", root / "sa.pub"],
        check=True,
        capture_output=True,
    )
    (root / "tokens.csv").write_text(f'{ADMIN},admin,admin,"system:masters"\n')
    etcd_port, peer, port = free_port(), free_port(), free_port()
    etcd = subprocess.Popen(
        [
            f"{ASSETS}/etcd",
            "--data-dir",
            root / "etcd",
            "--listen-client-urls",
            f"http://127.0.0.1:{etcd_port}",
            "--advertise-client-urls",
            f"http://127.0.0.1:{etcd_port}",
            "--listen-peer-urls",
            f"http://127.0.0.1:{peer}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    server = subprocess.Popen(
        [
            f"{ASSETS}/kube-apiserver",
            "--etcd-servers",
            f"http://127.0.0.1:{etcd_port}",
            "--service-account-issuer",
            "https://kubernetes.default.svc",
            "--service-account-key-file",
            root / "sa.pub",
            "--service-account-signing-key-file",
            root / "sa.key",
            "--token-auth-file",
            root / "tokens.csv",
            "--authorization-mode",
            "RBAC",
            "--secure-port",
            str(port),
            "--bind-address",
            "127.0.0.1",
            "--cert-dir",
            root / "certs",
            "--service-cluster-ip-range",
            "10.0.0.0/24",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        a = Api(f"https://127.0.0.1:{port}", f"{ASSETS}/kubectl")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if a.admin.get("/readyz").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        else:
            pytest.fail("kube-apiserver did not start")
        yield a
    finally:
        for proc in (server, etcd):
            proc.kill()
        for proc in (server, etcd):
            try:
                proc.wait(60)
            except subprocess.TimeoutExpired:
                pass


@pytest.fixture(scope="module")
def applied(api, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("render")
    mp = pytest.MonkeyPatch()
    try:
        config, r = _render(tmp, mp)
    finally:
        mp.undo()
    for f in (r.manifests, r.secrets):
        out = api.kubectl("apply", "-f", str(f))
        assert out.returncode == 0, out.stderr
    # The policy is enforced once the API server has loaded it.
    good = sandbox_pod(config.sandbox, "saf-job-warmup", "gvisor")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        bad = copy.deepcopy(good)
        bad["spec"].pop("runtimeClassName")
        bad["metadata"]["name"] = "saf-job-probe"
        r2 = api.admin.post("/api/v1/namespaces/saf-sandbox/pods", json=bad)
        if r2.status_code != 201:
            break
        api.admin.delete("/api/v1/namespaces/saf-sandbox/pods/saf-job-probe")
        time.sleep(1)
    return config


@needs_api
def test_every_manifest_applies(applied, api):
    pods = api.admin.get("/apis/apps/v1/namespaces/saf/deployments").json()["items"]
    assert len(pods) == 4


def _weaken(pod: dict, how: str) -> dict:
    pod = copy.deepcopy(pod)
    spec, c = pod["spec"], pod["spec"]["containers"][0]
    match how:
        case "no-runtime-class":
            spec.pop("runtimeClassName")
        case "other-runtime-class":
            spec["runtimeClassName"] = "runc"
        case "token":
            spec["automountServiceAccountToken"] = True
        case "host-network":
            spec["hostNetwork"] = True
        case "host-path":
            spec["volumes"].append({"name": "h", "hostPath": {"path": "/"}})
        case "secret-volume":
            spec["volumes"].append({"name": "s", "secret": {"secretName": "saf-gateway"}})
        case "other-configmap":
            spec["volumes"][0]["configMap"]["name"] = "saf-config"
        case "env-from-secret":
            c["envFrom"] = [{"secretRef": {"name": "saf-gateway"}}]
        case "env-value-from":
            c["env"].append(
                {
                    "name": "K",
                    "valueFrom": {"secretKeyRef": {"name": "saf-gateway", "key": "key-anthropic"}},
                }
            )
        case "other-image":
            c["image"] = "evil:latest"
        case "second-container":
            spec["containers"].append({**copy.deepcopy(c), "name": "two"})
        case "init-container":
            spec["initContainers"] = [{**copy.deepcopy(c), "name": "init"}]
        case "writable-root":
            c["securityContext"]["readOnlyRootFilesystem"] = False
        case "capability":
            c["securityContext"]["capabilities"]["add"] = ["NET_RAW"]
        case "no-deadline":
            spec.pop("activeDeadlineSeconds")
        case "long-deadline":
            spec["activeDeadlineSeconds"] = 100000
        case "more-memory":
            c["resources"]["limits"]["memory"] = "4Gi"
            c["resources"]["requests"]["memory"] = "4Gi"
        case "cluster-dns":
            spec["dnsPolicy"] = "ClusterFirst"
            spec.pop("dnsConfig")
        case "port":
            c["ports"] = [{"containerPort": 80}]
        case "other-service-account":
            spec["serviceAccountName"] = "saf-executor"
        case "no-label":
            pod["metadata"]["labels"] = {}
    return pod


WEAKER = [
    "no-runtime-class",
    "other-runtime-class",
    "token",
    "host-network",
    "host-path",
    "secret-volume",
    "other-configmap",
    "env-from-secret",
    "env-value-from",
    "other-image",
    "second-container",
    "init-container",
    "writable-root",
    "capability",
    "no-deadline",
    "long-deadline",
    "more-memory",
    "cluster-dns",
    "port",
    "no-label",
    "other-service-account",
]


@needs_api
def test_executor_can_create_the_sandbox_pod(applied, api):
    ex = api.client(api.token("saf-executor"))
    pod = sandbox_pod(applied.sandbox, "saf-job-good", "gvisor")
    r = ex.post("/api/v1/namespaces/saf-sandbox/pods", json=pod)
    assert r.status_code == 201, r.text
    assert ex.delete("/api/v1/namespaces/saf-sandbox/pods/saf-job-good").status_code == 200


@needs_api
@pytest.mark.parametrize("how", WEAKER)
def test_admission_policy_refuses_weaker_sandbox_pods(applied, api, how):
    ex = api.client(api.token("saf-executor"))
    pod = _weaken(sandbox_pod(applied.sandbox, f"saf-job-{how}", "gvisor"), how)
    r = ex.post("/api/v1/namespaces/saf-sandbox/pods", json=pod)
    assert r.status_code in (403, 422), (how, r.status_code, r.text[:300])
    # Even a cluster admin cannot: the policy binds to the namespace, not the caller.
    r = api.admin.post("/api/v1/namespaces/saf-sandbox/pods", json=pod)
    assert r.status_code in (403, 422), (how, r.status_code, r.text[:300])


@needs_api
@pytest.mark.parametrize(
    ("sa", "method", "path"),
    [
        ("saf-executor", "GET", "/api/v1/namespaces/saf/secrets"),
        ("saf-executor", "GET", "/api/v1/namespaces/saf-sandbox/secrets"),
        ("saf-executor", "POST", "/api/v1/namespaces/saf/pods"),
        ("saf-executor", "GET", "/api/v1/namespaces/saf/configmaps/saf-config"),
        ("saf-executor", "POST", "/api/v1/namespaces/saf-sandbox/pods/x/exec"),
        ("saf-executor", "POST", "/api/v1/namespaces/saf-sandbox/pods/x/attach"),
        ("saf-executor", "PATCH", "/api/v1/namespaces/saf-sandbox/pods/x"),
        ("saf-executor", "POST", "/api/v1/namespaces/saf-sandbox/serviceaccounts"),
        (
            "saf-executor",
            "DELETE",
            "/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicies/saf-sandbox-pods",
        ),
        (
            "saf-executor",
            "DELETE",
            "/apis/networking.k8s.io/v1/namespaces/saf-sandbox/"
            "networkpolicies/saf-sandbox-deny-all",
        ),
        ("saf-agent", "GET", "/api/v1/namespaces/saf/secrets"),
        ("saf-agent", "POST", "/api/v1/namespaces/saf-sandbox/pods"),
        ("saf-gateway", "POST", "/api/v1/namespaces/saf-sandbox/pods"),
    ],
)
def test_service_accounts_can_do_nothing_else(applied, api, sa, method, path):
    c = api.client(api.token(sa))
    r = c.request(
        method,
        path,
        json={} if method in ("POST", "PATCH") else None,
        headers={"content-type": "application/merge-patch+json"} if method == "PATCH" else None,
    )
    assert r.status_code == 403, (sa, method, path, r.status_code, r.text[:200])


@needs_api
def test_backend_runs_a_pod_and_cleans_up(applied, api, tmp_path):
    token = api.token("saf-executor")
    backend = KubernetesBackend(applied.sandbox, "saf-sandbox", api=api.url, token=token, ca=False)
    script = tmp_path / "sandbox"
    script.mkdir()
    (script / "main.py").write_text("print('hi')")

    async def kubelet():
        """Play the kubelet: mark the pod's container as finished with exit code 3."""
        async with httpx.AsyncClient(
            base_url=api.url,
            verify=False,
            trust_env=False,
            headers={"authorization": f"Bearer {ADMIN}"},
        ) as c:
            for _ in range(100):
                pods = (
                    await c.get(
                        "/api/v1/namespaces/saf-sandbox/pods",
                        params={"labelSelector": "saf.dev/sandbox=1"},
                    )
                ).json()
                for pod in pods["items"]:
                    name = pod["metadata"]["name"]
                    cm = await c.get(f"/api/v1/namespaces/saf-sandbox/configmaps/{name}")
                    if cm.status_code != 200:
                        continue
                    data = cm.json()
                    assert data["data"]["main.py"] == "print('hi')"
                    owner = data["metadata"]["ownerReferences"][0]
                    assert owner["uid"] == pod["metadata"]["uid"]
                    status = {
                        "phase": "Failed",
                        "containerStatuses": [
                            {
                                "name": "sandbox",
                                "ready": False,
                                "restartCount": 0,
                                "image": pod["spec"]["containers"][0]["image"],
                                "imageID": "",
                                "state": {"terminated": {"exitCode": 3, "reason": "Error"}},
                            }
                        ],
                    }
                    r = await c.patch(
                        f"/api/v1/namespaces/saf-sandbox/pods/{name}/status",
                        json={"status": status},
                        headers={"content-type": "application/merge-patch+json"},
                    )
                    assert r.status_code == 200, r.text
                    return name
                await asyncio.sleep(0.1)
        raise AssertionError("no sandbox pod appeared")

    async def both():
        await backend.prepare()
        return await asyncio.gather(backend.run(script, []), kubelet())

    result, name = asyncio.run(both())
    assert result.exit_code == 3 and not result.timed_out
    gone = api.admin.get(f"/api/v1/namespaces/saf-sandbox/pods/{name}")
    # Deleted at once, or terminating (no kubelet here to finish the job).
    assert gone.status_code == 404 or gone.json()["metadata"].get("deletionTimestamp")


def test_backend_refuses_mounts(tmp_path, monkeypatch):
    from saf.config.models import SandboxConfig
    from saf.sandbox.docker import SandboxUnavailable

    sb = SandboxConfig.model_validate({"mounts": [{"src": str(tmp_path), "dst": "/data"}]})
    with pytest.raises(SandboxUnavailable, match="mounts"):
        KubernetesBackend(sb, "saf-sandbox", api="https://x", token="t")


def test_sandbox_pod_is_textbook_restricted():
    from saf.config.models import SandboxConfig

    pod = sandbox_pod(SandboxConfig(), "saf-job-x", "gvisor")
    text = textwrap.dedent(yaml.safe_dump(pod))
    assert "hostPath" not in text and "secret" not in text
    spec = pod["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["containers"][0]["resources"]["limits"]["memory"] == str(256 * 1024**2)


def test_root_dockerfile_matches_the_one_saf_up_builds():
    from saf.deploy.compose import DOCKERFILE_FROM_SOURCE

    root = Path(__file__).resolve().parents[1] / "Dockerfile"
    assert root.read_text().endswith(DOCKERFILE_FROM_SOURCE)


def test_client_token_is_generated_when_not_configured(tmp_path, monkeypatch):
    text = CONFIG.replace("  client_token: {env: SAF_K8S_CLIENT}\n", "")
    config, r = _render(tmp_path, monkeypatch, text)
    gateway = next(
        d
        for d in yaml.safe_load_all(r.secrets.read_text())
        if d["metadata"]["name"] == "saf-gateway"
    )
    token = gateway["stringData"]["client-token"]
    assert len(token) > 30
    _, again = _render(tmp_path, monkeypatch, text)
    assert token in again.secrets.read_text()  # reused


async def test_sweep_removes_only_pods_older_than_any_live_run():
    from datetime import UTC, datetime, timedelta

    from saf.config.models import SandboxConfig

    now = datetime.now(UTC)
    pods = {
        "old": now - timedelta(hours=1),
        "young": now - timedelta(seconds=30),
    }
    deleted = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            assert req.url.params["labelSelector"] == "saf.dev/sandbox=1"
            items = [
                {"metadata": {"name": n, "creationTimestamp": t.strftime("%Y-%m-%dT%H:%M:%SZ")}}
                for n, t in pods.items()
            ]
            return httpx.Response(200, json={"items": items})
        deleted.append(req.url.path.rsplit("/", 1)[1])
        return httpx.Response(200, json={})

    backend = KubernetesBackend(SandboxConfig(), "saf-sandbox", api="https://k", token="t")
    async with httpx.AsyncClient(
        base_url="https://k", transport=httpx.MockTransport(handler)
    ) as client:
        assert await backend.sweep(client) == 1
    assert deleted == ["old"]
