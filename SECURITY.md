# Security

## Reporting a vulnerability

Please report security issues privately through [GitHub security advisories](https://github.com/SreekeshOkky/SAF/security/advisories/new), not in public issues.

## Threat model

An agent's actions come from the model, and the model reads content you don't control: user prompts, files, web pages, tool output. Any of it can carry instructions (prompt injection), and the model can also simply be wrong. SAF assumes that **the agent process and any code it writes may act against you**, and limits what they can reach.

| Asset | How SAF protects it |
| --- | --- |
| Model and service API keys | Held only by the gateway. The agent uses a placeholder key; the gateway strips agent auth headers and adds the real key, and only to inference endpoints, so a compromised agent cannot use it for files, fine-tuning or account APIs. |
| Your machine | Model-written code runs only in a sandbox with no network, a read-only root, dropped capabilities, and memory, CPU, PID and time limits. gVisor is used when available. |
| Your files | Sandboxes see only the mounts you list, read-only. Mounted folders are copied without credential files and symlinks. |
| Docker | Only the executor asks for sandboxes. In the `compose` and `cluster` profiles it goes through a proxy that allows nothing but SAF's hardened sandbox; only the proxy holds the Docker socket. On Kubernetes an admission policy plays that part. The agent cannot start containers. |
| Databases | The registry and graph credentials stay in the gateway, which runs every query; the agent sees only the tools. Saving a script needs approval; the graph is read-only for the agent. |
| Accountability | Every model call and every sandbox job is logged to JSONL, without keys. |

## What each profile guarantees

### `local` (Phase 0)

The gateway, executor and agent are separate processes started by `saf run` or `saf chat`.

- Keys are never in the agent's or executor's environment, and the agent never reads a secret reference. Those two processes get an allowlisted environment, and every variable named in `credentials` or used as a provider's key variable is removed from it.
- Each `runtime_dir` is locked while a session runs, so a second session on the same config is refused instead of taking over the first one's sockets.
- Model-written code runs in a real sandbox (Docker or bubblewrap), so it cannot read your keys, your home directory, or the network.
- **Limit:** all three processes run as your user. Code that compromised the *agent process itself* (not the sandbox) could read the gateway's memory or files your user can read. The agent process does not execute model-written code, so this needs a bug in SAF, Pydantic AI or a dependency. Use the `compose` profile when that matters.
- **Limit:** capabilities run in the agent process, outside the sandbox. `LocalWorkspace`, or `Shell`, `FileSystem` or `Coder` with a `working_dir`, lets the model run commands and change files as you; `saf validate` warns about it. In the `compose` profile they are confined to the agent's container.
- **Limit:** the agent process has your machine's network. Pydantic AI capabilities that fetch URLs or start MCP servers run in the agent process with that access. The `compose` profile gives the agent no network.
- **Limit:** the executor uses the Docker CLI with your Docker access, and `gateway.egress` and `gateway.client_token` have no effect. Budgets apply.

### `compose` (Phase 1)

`saf up` runs the gateway, agent, executor and a Docker proxy as separate containers.

- **Keys:** only the gateway container mounts them, as Docker secrets. Keys from environment variables are written to `.saf/secrets/` (mode 0600, owned by the service user) because Compose cannot pass environment secrets to read-only services; `saf down` deletes them. The resolved config in `.saf/config.yaml` holds only file paths.
- **Network:** only the gateway has a network. The agent, executor and Docker proxy have `network_mode: none` and reach each other through Unix sockets in private volumes (mode 0700). The client API is published on `127.0.0.1` by default; set `gateway.client_token` before binding it anywhere else. Without a token, the API refuses host names other than `localhost` (so a web page cannot reach it through DNS rebinding) and requests from other web sites. Any program on your machine can still use it.
- **Egress:** the agent's HTTP clients go through a CONNECT proxy in the gateway that allows only `gateway.egress.allow` hosts and ports, refuses private, loopback, link-local and metadata addresses (unless `allow_private`), connects to the address it checked, and logs every attempt. Sandboxes never get a network.
- **Docker:** the executor talks only to the Docker proxy. The proxy allows `_ping`, `version`, `info`, inspecting and pulling the sandbox image, creating containers that match SAF's sandbox spec exactly (image, command, non-root user, no network, `CapDrop: ALL`, read-only root, SAF seccomp profile, gVisor unless runc is allowed, limits no looser than the config's, read-only binds from the jobs folder onto `/sandbox` and the configured mount paths only, exactly SAF's `/tmp` options, and no field SAF does not use, even an empty one), and starting, waiting on, killing, reading the output of (never writing to) and deleting the containers it created. Everything else is refused and logged. Before Docker sees a create, the proxy copies the job's files into a staging folder only it can write, opening each path with `O_NOFOLLOW`, so a compromised executor cannot use links or swapped folders to mount host paths.
- **Files from sandboxes** (`sandbox.files`, off by default) leave as text on the sandbox's stdout, so the sandbox gets no writable host folder and the proxy allows no new call. The executor checks names, counts and sizes, and writes plain files, not links. The gateway mounts that folder read-only, never follows a link in it (a compromised executor could plant one), and serves files only as downloads. What is inside a file is up to the code that wrote it, so open it with the same care as a file from a stranger.
- **Sandbox packages:** `sandbox.packages` are installed when you run `saf up`, with your Docker access, never by the executor: the proxy refuses builds, and refuses to pull an image with that name. Only wheels are installed, so no package code runs outside a sandbox. SAF does not check what the packages contain; they run with the sandbox's limits and can read what you mount there.
- **Services** run with a read-only root, `cap_drop: ALL`, `no-new-privileges`, the SAF seccomp profile, a private IPC namespace and memory and PID limits, as UID 10001 (the proxy runs as root with no capabilities so it can open the Docker socket). A one-shot `init` container with only `CHOWN` and `FOWNER` sets folder ownership and exits.
- **Budgets** are counted in the gateway from the provider's own usage fields, per session. When a reply has none, or the agent hangs up before its end, the gateway estimates the tokens from the size of the request and the text received, so skipping the count does not make a call free. Sessions are created through the gateway's client API, and the gateway refuses model and tool calls for any other session id, so a compromised agent cannot invent sessions to dodge a budget.
- **Gateway tools and approvals:** the brokered GitHub tool and MCP servers run in the gateway with their credentials. When a turn pauses for approval, the gateway records the calls the agent showed the client; when the client approves one, the gateway runs that tool once, for that session, call id and exactly those arguments (compared by SHA-256), and refuses it otherwise. A compromised agent cannot approve its own calls or change their arguments after approval. Approval for `run_python` is checked in the agent process; the code still runs only in the sandbox.
- **Tested:** `tests/test_stack.py` runs escape attempts from inside a sandbox, the agent container and the executor container against a real stack.
- **Limit:** the SAF service containers use runc, not gVisor, because gVisor does not, by default, let Unix sockets on shared volumes connect across containers. They run no model-written code.
- **Limit:** the Docker proxy is the most trusted SAF component: a bug in it could expose the Docker daemon. It is small, has no network and is covered by its own tests.

### `cluster` (Phase 3)

Several gateways, agents and executors share one Redis; see [docs/cluster.md](docs/cluster.md).

- **Keys** stay in the gateways, as with `compose`. Agents and executors never get them.
- **Networks:** agents share a network only with the gateways, and executors only with Redis. With `saf up` these are internal Docker networks; on Kubernetes, NetworkPolicies that deny by default. Only gateways reach the internet. Sandboxes have no network.
- **Node token:** every call from an agent to a gateway's internal API, and every use of the egress proxy, needs the node token. Gateways refuse session ids that clients didn't create.
- **Client token:** the client API (which records approvals) shares a network with the agents, so cluster gateways refuse to start without `gateway.client_token`, and it must differ from the node token. `saf up` and `saf k8s` generate one when the config has none (`.saf/secrets/saf_client_token`, or the `client-token` key in `secrets.yaml`); agents never get it.
- **Redis** has its default user off. The gateways' user is limited to `saf:*` keys without dangerous commands. The executors' user can only read jobs from the stream and push results: it cannot read sessions, history, approvals or budgets, or run admin commands. Agents have no Redis credentials and no route to Redis.
- **Approvals** are stored in Redis and checked with atomic scripts, so a call approved once runs once, on whichever gateway. Approvals for `run_python` are checked by the gateway against the exact code before the job is queued, so a compromised agent cannot run unapproved code.
- **Jobs** are delivered at least once. A job can run twice if its executor dies after running it and before replying, so don't rely on `run_python` side effects being exactly once.
- **On Kubernetes**, only the executors' service account has a token, and it may only create, read and delete pods and create ConfigMaps in the sandbox namespace. A ValidatingAdmissionPolicy bound to that namespace refuses any pod that isn't exactly a SAF sandbox (gVisor, no token, non-root, read-only root, no capabilities, no host namespaces, no secrets, no ports, a memory limit and a deadline), whoever creates it. Both namespaces enforce the `restricted` Pod Security Standard.
- **Tested:** `tests/test_cluster_stack.py` runs escape and failover tests against a cluster started with `saf up`, and `tests/test_kubernetes.py` checks the RBAC rules and the admission policy against a real API server.
- **Limit:** with `saf up` all nodes run on one Docker host behind one Docker proxy, so it spreads load and survives node crashes but not host failure.
- **Limit:** on Kubernetes the executors may reach any address on ports 443 and 6443 unless you set `kubernetes.api_server_cidr`.
- **Limit:** network policies need a CNI that enforces them.
- **Limit:** the Kubernetes manifests have not been tested on real nodes, only against a real API server.

### Script registry and knowledge graph (Phase 4)

See [docs/registry-and-graph.md](docs/registry-and-graph.md).

- **Credentials:** the database passwords and the embedding model's key are read only by the gateway, which runs every query. With `saf up`, the databases sit on an internal network that only the gateways join; agents, executors and sandboxes have no route to them, and they publish no ports.
- **Registry poisoning:** `registry_save` needs a person's approval by default, checked by the gateway like any other approval, so injected content in one session cannot plant code for later sessions. Found scripts are returned as data and run only through `run_python`, in the sandbox. Entries record the saving session and the code's SHA-256, and `saf registry remove` deletes them.
- **Graph writes:** the agent's graph tools are read-only. `graph_lookup` and `graph_search` use fixed, parameterized queries. `graph_query` (off by default) refuses writes, procedure calls, `LOAD CSV`, database switching and admin commands, checks Neo4j's own plan for the same, then runs what is left in a read transaction with a timeout and row cap, in a separate process with a memory limit. Inventory types become labels only after they pass an identifier check.
- **Limit:** Neo4j Community has no read-only users, so the gateway's Neo4j user can write; the checks above are what stop the agent. `graph_query` can read every node in the database, not just SAF's.
- **Limit:** the embedding calls the registry makes are not counted against `gateway.budgets`.

### `subprocess` sandbox backend

Uses bubblewrap namespaces and rlimits, and needs bubblewrap 0.9 or newer so `/tmp` can be size-capped. It shares the host kernel, has no PID-count limit, and its `/tmp` is not `noexec`. Prefer the Docker backend, ideally with gVisor, for anything beyond local development. `allow_unsandboxed: true` turns the sandbox off and exists only for tests.

### Without gVisor

Docker's default `runc` shares the host kernel with the sandbox, so a kernel exploit could escape it. SAF allows `runc` in the `local` profile and refuses it elsewhere unless you set `sandbox.allow_runc: true`. Install gVisor: <https://gvisor.dev/docs/user_guide/install/>.

### Approvals in the `local` profile

The terminal prompt in `saf chat` and `saf run` runs in the agent process, which runs as you. It protects against the model, not against a compromised agent process. Use the `compose` profile when that matters.

## Traces

With [`tracing`](docs/config.md#tracing), the collector gets each session's model calls, tool names, tokens and timings, and with `content: true` the prompts, answers and tool data as well. Spans named `saf-agent` come from the agent and are only as reliable as it is; `saf-gateway` spans and the audit log are the gateway's own.

## The lethal trifecta

An agent that can read private data, reads content someone else wrote, and can send data out can be steered by that content into leaking the data ([Simon Willison](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/)). `saf validate` (and every other command that loads the config) warns when a config gives one agent all three:

- **Private data:** sandbox mounts, GitHub read scopes, the infrastructure graph, MCP servers with `trust.private_data`.
- **Content others wrote:** GitHub issues and pull requests, registry scripts when saving them needs no approval, web capabilities such as `WebFetch`, `gateway.egress.allow`, MCP servers with `trust.untrusted_content`.
- **A way out:** web capabilities, `gateway.egress.allow`, `github_comment` or `github_create_issue` without approval, MCP servers with `trust.can_send` whose tools don't all need approval.

A tool that needs approval does not count as a way out. To clear the warning, require approval for the outbound tools or remove one of the three.

## Known gaps (planned)

- Approvals for `run_python` enforced outside the agent process in the `compose` profile (the `cluster` profile does this already).
- Stdio MCP servers in their own container, so they can run in the `compose` profile (later).
- TLS inspection for allowlisted egress (later). A hostname allowlist alone can be bypassed with domain fronting; SAF sandboxes have no network at all, so this applies only to agent-side web tools.

## References

- [Securely deploying AI agents](https://code.claude.com/docs/en/agent-sdk/secure-deployment), Anthropic
- [The lethal trifecta for AI agents](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/), Simon Willison
- [OWASP Top 10 for LLM applications](https://owasp.org/www-project-top-10-for-large-language-model-applications/)
