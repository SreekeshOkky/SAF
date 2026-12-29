# The cluster profile

The `cluster` profile runs several gateways, agents and executors that share one Redis. Any gateway can take any request for any session, agents keep no state, and a job taken by an executor that dies is run by another. You can run it on one host with `saf up`, or on Kubernetes with `saf k8s`.

```
 clients ──> gateway ×N ──(agents network)──> agent ×N        no keys, no Redis, no internet
              │    └──(state network)──> Redis <──(jobs network)── executor ×N
              └──> model providers                                │
                                                                  ▼
                                               docker-proxy (one host) or the Kubernetes API
                                                                  ▼
                                                     sandbox: gVisor, no network
```

| Node | Reaches | Holds |
| --- | --- | --- |
| **Gateway** | The internet, Redis, the agents | Your keys, the client token, a Redis user for `saf:*`, the node token |
| **Agent** | The gateways only, with the node token | The node token |
| **Executor** | Redis only (and the Kubernetes API on Kubernetes) | A Redis user that can touch only the job stream and result keys |
| **Sandbox** | Nothing | One script |

## What moves where

- **Sessions, history, pending approvals and budgets** live in Redis. The gateways update them with Lua scripts, so two gateways can't both approve the same call or both spend the last of a budget. One turn per session runs at a time, across all gateways; a second one gets `409`.
- **A turn**: the gateway that gets the request loads the session, sends the prompt or the approval decisions with the history to any agent (`POST /turn`), saves what comes back, and records the calls that now wait for approval.
- **Model calls and gateway tools**: the agent calls the gateways' internal API with the node token and the session id. The gateway refuses session ids that clients didn't create.
- **`run_python`**: the agent sends the code to a gateway, never to Redis. The gateway checks the session and, when `run_python` is in `approvals.ask`, that the client approved exactly this call and code, then puts the job on the Redis stream. Unlike the `compose` profile, `run_python` approvals are enforced outside the agent.
- **Jobs**: executors read the stream with a consumer group, so each job goes to one executor. While a job runs, its executor renews its claim every `cluster.job_grace / 3` seconds; a job whose executor stopped renewing for `cluster.job_grace` seconds is taken by another, and gateways wait long enough for that second run (at least once: a job can run twice if an executor dies after running it and before replying).

## On one host: `saf up`

```yaml
profile: cluster
agent:
  model: anthropic:claude-sonnet-5-5
sandbox: true
credentials:
  anthropic: {env: ANTHROPIC_API_KEY}
gateway:
  client_token: {env: SAF_CLIENT_TOKEN}
cluster: {gateways: 2, agents: 2, executors: 2}
```

```bash
uv run saf up config.yaml          # gateways on 127.0.0.1:8080 and :8081
uv run saf chat config.yaml
uv run saf down config.yaml        # also deletes the generated passwords
```

`saf up` starts Redis with generated ACL users (the default user is off), four Docker networks (only the egress network reaches the internet), gateway nodes `gateway-1..N` on `gateway.port`, `gateway.port + 1`, and so on, and replicated agents and executors. A single Docker proxy holds the Docker socket, as in the `compose` profile. Generated passwords, the node token and (if `gateway.client_token` is not set) the client token are written once to `.saf/secrets/` and reused by later `saf up` runs. Cluster gateways always require a client token, because agents share a network with the client API; `saf chat` finds the generated one.

Put a load balancer in front of the gateway ports, or point clients at any one of them.

## On Kubernetes: `saf k8s`

1. Build the SAF image and push it where your cluster can pull it:

   ```bash
   docker build --pull -t ghcr.io/you/saf-agent:0.1.0 .
   docker push ghcr.io/you/saf-agent:0.1.0
   ```

   `--pull` gets the newest `python:3.12-slim`, with its security fixes, instead of one from an earlier build.

2. Install gVisor on the nodes ([guide](https://gvisor.dev/docs/user_guide/containerd/quick_start/)), or use a platform that has it, such as GKE Sandbox (then set `create_runtime_class: false`).

3. Add a `kubernetes:` block and write the manifests:

   ```yaml
   kubernetes:
     image: ghcr.io/you/saf-agent:0.1.0
     api_server_cidr: 10.0.0.1/32     # recommended: limits the executors' egress
   ```

   ```bash
   uv run saf k8s config.yaml        # writes .saf/k8s/saf.yaml and .saf/k8s/secrets.yaml
   kubectl apply -f .saf/k8s/saf.yaml
   kubectl apply -f .saf/k8s/secrets.yaml
   kubectl -n saf port-forward svc/saf-gateway 8080
   ```

`saf.yaml` holds no secret values. `secrets.yaml` (mode 0600) holds the generated Redis passwords, node token and client token (the `client-token` key, unless you set `gateway.client_token`) and, unless you pass `--no-keys`, your model keys read from the environment. Apply it and keep it out of version control; running `saf k8s` again reuses its generated values.

The manifests are tested against a real Kubernetes API server, not on real nodes: no test has started a sandbox pod under gVisor on a kubelet. Try them on a test cluster first.

What the manifests set up:

- **Namespaces** `saf` and `saf-sandbox`, both with the `restricted` Pod Security Standard.
- **RuntimeClass** `gvisor` (handler `runsc`). Sandbox pods must use it, and the SAF pods use it too unless you set `services_use_runtime_class: false`.
- **Network policies**: deny by default. Clients may reach the gateways on 8080. Agents reach only the gateways' internal port and egress proxy. Redis takes connections only from gateways and executors. Executors reach only Redis and the API server. The sandbox namespace allows no traffic at all, in or out. Gateways may reach the internet, except the cloud metadata range.
- **RBAC**: only the executor pods get a service account token. It may create, read and delete pods and create ConfigMaps in `saf-sandbox`, and read pod logs. It cannot exec into or attach to pods, read secrets, or touch the `saf` namespace.
- **A ValidatingAdmissionPolicy** that refuses any pod in `saf-sandbox` not shaped exactly like a SAF sandbox: the gVisor RuntimeClass, the `saf-sandbox` service account with no token, one container running `sandbox.image` as non-root with a read-only root, no capabilities and no privilege escalation, only an in-memory `/tmp` and its own code ConfigMap, no secrets in its environment, no ports, no host namespaces, no cluster DNS, a memory limit no larger than the config's and a deadline. It applies to every caller, cluster admins included, so a compromised executor cannot create a stronger pod.
- **Sandbox pods** get `activeDeadlineSeconds`, so Kubernetes stops them even if their executor dies. Their code is in a ConfigMap owned by the pod, deleted with it.
- **Deployments** for Redis, agents, gateways and executors, all read-only, non-root, without capabilities, with the `RuntimeDefault` seccomp profile.

Differences from the Docker sandbox: `sandbox.mounts`, `sandbox.packages` and `sandbox.files` are not supported; `/tmp` is an in-memory `emptyDir` (not `noexec`); there is no per-pod PID limit unless the kubelet sets one (`podPidsLimit`); and the sandbox's stdout and stderr come back as one stream.

To give sandboxes Python packages on Kubernetes, build an image with them, push it, and set `sandbox.image` to it:

```dockerfile
FROM python:3.12-slim
RUN pip install --no-cache-dir --only-binary :all: pandas matplotlib
```

To use your own Redis, set `kubernetes.redis: false` and `bus.url` (and `bus.executor_url`), with ACL users like the ones `saf up` makes:

```
user gateway on >PASSWORD resetchannels ~saf:* +@all -@dangerous
user executor on >PASSWORD resetchannels ~saf:jobs ~saf:result:* -@all +ping +hello +client|setinfo +xgroup|create +xreadgroup +xautoclaim +xclaim +xack +xdel +exists +lpush +expire +multi +exec
```

## Tests

- `tests/test_cluster.py`: shared state, the approval race, atomic budgets, job spreading and takeover, the internal API, and a turn moving between two gateways (needs `redis-server`).
- `tests/test_cluster_stack.py`: brings up a cluster with `saf up` and tries to get out of an agent and an executor container, then stops a gateway and kills executors mid-job (needs Docker with gVisor).
- `tests/test_kubernetes.py`: renders the manifests and, with `SAF_K8S_ASSETS` pointing at the [envtest](https://github.com/kubernetes-sigs/controller-runtime/tree/main/tools/setup-envtest) binaries, applies them to a real API server and checks the RBAC rules, more than twenty ways to weaken a sandbox pod, and the Kubernetes backend.
