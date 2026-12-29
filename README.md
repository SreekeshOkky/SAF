# SAF: Sandboxed Agent Framework

Run a [Pydantic AI](https://ai.pydantic.dev) agent behind real trust boundaries, from one `config.yaml`.

```yaml
agent:
  model: anthropic:claude-sonnet-5-5
```

That is a complete agent. Every harness feature is a block you add to the same file when you need it.

SAF turns the architecture from [Building a clustered, sandboxed AI agent](https://sreekeshokky.in/blog/clustered-sandboxed-ai-agent-architecture/) into a framework, hardened with the recommendations in Anthropic's [Securely deploying AI agents](https://code.claude.com/docs/en/agent-sdk/secure-deployment) guide. It works with any model Pydantic AI supports.

> **Status: alpha (Phase 4).** The `local`, `compose` and `cluster` profiles, approvals, the brokered GitHub tool, MCP servers behind the gateway, Kubernetes manifests, the script registry and the knowledge graph work today. See the [roadmap](#roadmap). Not tested yet: SAF against a live model provider (the tests use a fake one), and the Kubernetes manifests on real nodes (they are tested against a real API server).

**New here?** Open [docs/index.html](docs/index.html) in a browser for the interactive docs: why SAF exists, what each part does, the design decisions, and a builder that writes your `config.yaml`.

## The one rule

**The agent never holds an API key, an internet route, or the Docker socket.**

```
 client ──> gateway ──(key injected)──> model provider
               ▲
               │ Unix socket
               ▼
             agent  (Pydantic AI; no keys, no Docker)
               │
               │ job in, result out
               ▼
           executor ──starts──> sandbox (gVisor or hardened runc; no network, read-only root)
```

| Process | Holds | Never holds |
| --- | --- | --- |
| **Gateway** | Your API keys, the audit log, the only network | Docker access |
| **Agent** | The prompt, history and tool schemas | Keys, Docker access |
| **Executor** | Docker access | Keys, model access |
| **Sandbox** | One script and read-only inputs | Network, writable root, capabilities, your env |

The agent's model client points at the gateway with a placeholder key. The gateway strips whatever auth the agent sent, adds the real key, forwards the call and logs it. When the model calls `run_python`, the agent sends a job to the executor, which runs it in a fresh sandbox and deletes it afterwards.

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). For sandboxed code you also need Docker (or bubblewrap on Linux).

```bash
git clone https://github.com/SreekeshOkky/SAF.git && cd SAF
uv sync
export ANTHROPIC_API_KEY=sk-ant-...

uv run saf init --sandbox          # writes config.yaml with a sandboxed run_python tool
uv run saf doctor config.yaml      # checks Docker, gVisor and your key
uv run saf chat config.yaml        # talk to the agent
uv run saf run "What is the 50th prime?" -c config.yaml
```

## Run it as a stack

The `compose` profile runs each trust zone in its own hardened container. Add one line to the config and use `saf up`:

```yaml
profile: compose
agent:
  model: anthropic:claude-sonnet-5-5
sandbox: true
```

```bash
uv run saf up config.yaml          # builds the image and starts the stack
uv run saf run "What is the 50th prime?" -c config.yaml
uv run saf status config.yaml      # services and health; `saf logs` for logs
uv run saf down config.yaml
```

```
 client ──HTTP──> gateway ─────(key injected)─────> model provider
                  │  ▲  egress allowlist (agent tools only)
      Unix socket │  │
                  ▼  │
                 agent          network: none, no keys, no Docker
                  │
                  ▼
               executor         network: none, no keys
                  │
                  ▼
             docker-proxy       the only container with the Docker socket;
                  │             forwards only hardened sandbox creates
                  ▼
               sandbox          gVisor, network: none, read-only root, seccomp
```

- Only the gateway has a network and your keys (as Docker secrets). The agent, executor and Docker proxy have `network_mode: none` and talk over Unix sockets in private volumes.
- Every service runs read-only, as a non-root user (except the proxy, which is root with no capabilities), with `cap_drop: ALL`, `no-new-privileges`, a seccomp profile, and memory and PID limits.
- The executor never sees the Docker socket. The **Docker proxy** checks each Engine API call and forwards only what one sandbox run needs, with exactly SAF's hardened settings. Privileged containers, host mounts, other runtimes, other images and other containers are refused. It copies each job's files itself before Docker mounts them, so links in the jobs folder cannot expose the host.
- Sandboxes must use gVisor unless you set `sandbox.allow_runc: true`. They use Docker's default seccomp profile with process tracing, namespace creation, `bpf`, `io_uring` and keyring calls removed.
- **Egress allowlist.** `gateway.egress.allow` lets agent-side tools (such as a web fetch capability) reach the listed hosts through a CONNECT proxy in the gateway; private and metadata addresses are refused. Sandboxes never get a network.
- **Budgets.** `gateway.budgets` caps model calls and tokens per session and in total. The gateway counts tokens from the provider's own responses, and estimates them when a reply has no count.
- **Client API.** The gateway listens on `127.0.0.1:8080` by default (`gateway.port`, `gateway.bind`). Set `gateway.client_token: {env: SAF_CLIENT_TOKEN}` to require a bearer token. Without one, the API answers only on `localhost` or an IP address and refuses requests from web pages on other sites. Send `Accept: text/event-stream` to get a reply [while it is written](docs/config.md#streamed-replies).
- **Long chats.** When a chat nears the model's context window, its older messages are shortened so the session keeps working. See [`history`](docs/config.md#history).

The stack needs Docker with Compose v2 and, unless you allow runc, [gVisor](https://gvisor.dev/docs/user_guide/install/). `saf up` writes the generated files to `.saf/` next to your config. Keys that come from environment variables are written to `.saf/secrets/` (mode 0600) for Docker to mount, and `saf down` deletes them.

## Tools that need credentials

Some tools need a key the agent must not hold. SAF runs them **in the gateway**: the agent sees each tool's name, description and result, never the credential.

```yaml
credentials:
  anthropic: {env: ANTHROPIC_API_KEY}
  github: {env: GITHUB_TOKEN}
  notes: {env: NOTES_MCP_TOKEN}

tools:
  github:                                  # brokered GitHub tool
    repos: [acme/app, acme-labs/*]         # every call is checked against these
    allow: [issues.read, pulls.read, contents.read, issues.write]

mcp:                                       # MCP servers, connected by the gateway
  notes:
    url: https://notes.example.com/mcp     # gets `Authorization: Bearer <notes>`
    tools: [search, read, send]            # optional allowlist
    trust: {private_data: true, untrusted_content: false, can_send: true}

approvals:
  ask: [github_comment, github_create_issue, notes_send]
```

- **GitHub** gives the agent `github_list_issues`, `github_get_issue`, `github_search_issues`, `github_list_pulls`, `github_get_pull`, `github_get_file`, `github_comment` and `github_create_issue`, filtered by `allow`. The gateway refuses other repositories, search qualifiers that name other repositories, and paths with `..`, and trims results.
- **MCP servers** appear as `<server>_<tool>`. The gateway holds the connection and the token; the agent never connects to the server. Stdio servers (`command:`) are allowed only in the `local` profile, because in a stack they would run next to the gateway's keys.
- **Approvals.** Calls to tools in `approvals.ask` (names or patterns such as `notes_*`) pause the turn until a person answers. Without an `ask` list, SAF asks before `github_comment`, `github_create_issue` and `registry_save`. `saf chat` and `saf run` show each call with its full arguments and ask y/N. Over the client API, a turn answers `{"status": "needs_approval", "approvals": [{"id", "tool", "args"}]}`, and `POST /v1/sessions/<id>/approvals` with `{"decisions": {"<id>": true}}` resumes it. In the `compose` profile the gateway records each decision and runs an approved gateway tool once, with exactly the arguments the person saw, so a compromised agent cannot approve itself.
- **Lethal-trifecta check.** `saf validate` warns when one agent can read private data, reads content others wrote, and can send data out without approval. See [SECURITY.md](SECURITY.md#the-lethal-trifecta).

[Pydantic AI capabilities](https://ai.pydantic.dev) and the [`pydantic-ai-harness`](https://pypi.org/project/pydantic-ai-harness/) collection (`uv sync --extra harness`) go in `agent.capabilities` by name, such as `Planning`, and `saf validate` checks the names but not their options (see [docs/config.md](docs/config.md#agent-required)). The image `saf up` builds has the package; a capability with an extra of its own, such as `CodeMode`, needs your own `compose.image`. Capabilities run in the agent process, outside the sandbox and `approvals.ask`, so in the `compose` profile they have no keys and no network except `gateway.egress.allow`. In the `local` profile, `LocalWorkspace`, or `Shell`, `FileSystem`, `Coder` or `Freehand` with a `working_dir`, runs commands and changes files on your machine as you, so `saf validate` warns about it. Tools that need a credential belong in the gateway instead.

The [examples](examples/) folder has a minimal agent, a sales analyst that computes answers over a mounted CSV, an agent on a local Ollama model, a compose stack, and a GitHub triage agent.

## Supported models

Use your own account with any of these providers. Put the provider's prefix in front of the model name (for example `anthropic:claude-sonnet-5-5`) and set its key in your environment. Only the gateway reads the key.

| Provider | Model prefix | Key variable | Notes |
| --- | --- | --- | --- |
| Anthropic | `anthropic:` | `ANTHROPIC_API_KEY` | |
| OpenAI | `openai:` or `openai-chat:` | `OPENAI_API_KEY` | `openai:` uses the Responses API, `openai-chat:` uses Chat Completions |
| Google Gemini | `google:` | `GOOGLE_API_KEY` | Gemini API keys from Google AI Studio |
| Z.ai (GLM) | `zai:` | `ZAI_API_KEY` | |
| xAI (Grok) | `xai:` | `XAI_API_KEY` | Through xAI's OpenAI-compatible API |
| Moonshot (Kimi) | `moonshotai:` | `MOONSHOTAI_API_KEY` | |
| Groq | `groq:` | `GROQ_API_KEY` | Install the extra: `uv sync --extra groq` |
| Mistral | `mistral:` | `MISTRAL_API_KEY` | Install the extra: `uv sync --extra mistral` |
| OpenRouter | `openrouter:` | `OPENROUTER_API_KEY` | |
| DeepSeek | `deepseek:` | `DEEPSEEK_API_KEY` | |
| Together | `together:` | `TOGETHER_API_KEY` | |
| Fireworks | `fireworks:` | `FIREWORKS_API_KEY` | |
| Cerebras | `cerebras:` | `CEREBRAS_API_KEY` | |
| Ollama | `ollama:` | none | Local models on `http://localhost:11434` |

Not supported yet: AWS Bedrock and Google Vertex AI, which sign requests with your cloud account instead of an API key.

### Use a different key source

By default SAF reads the variable in the table. To use another variable, or a file such as a Docker or Kubernetes secret, add a `credentials` entry. Literal keys in the file are rejected.

```yaml
credentials:
  anthropic: {env: MY_TEAM_ANTHROPIC_KEY}
  openai: {file: /run/secrets/openai_key}
```

### Add a provider

Any provider with an OpenAI-compatible API works without code changes. Give it a name, point the gateway at its URL, and say which variable holds the key:

```yaml
agent:
  model: acme:acme-large            # <name>:<model>

gateway:
  upstreams:
    acme:
      url: https://api.acme.dev/v1  # the base URL its docs give for OpenAI clients
      default_env: ACME_API_KEY     # or add credentials.acme: {file: ...}
```

The same block changes a built-in provider. Only the fields you give are replaced. For example, to use Z.ai's GLM Coding Plan endpoint:

```yaml
agent:
  model: zai:glm-4.6
gateway:
  upstreams:
    zai: {url: https://api.z.ai/api/coding/paas/v4}
```

A self-hosted server that needs no key (vLLM, LM Studio, LiteLLM) takes `requires_key: false`. The gateway forwards only inference calls (`chat/completions`, `responses`, `embeddings`, `v1/messages`, Gemini `generateContent`) and refuses account endpoints such as files or fine-tuning. Set `allowed_paths` on the upstream if a provider uses other paths. See [docs/config.md](docs/config.md#gateway) for every field.

## Run it as a cluster

The `cluster` profile runs several gateways, agents and executors around one Redis, so any gateway can serve any session and a dead executor's job moves to another. Run it on one host with `saf up`, or write Kubernetes manifests with `saf k8s`:

```yaml
profile: cluster
agent:
  model: anthropic:claude-sonnet-5-5
sandbox: true
cluster: {gateways: 2, agents: 2, executors: 2}
kubernetes: {image: ghcr.io/you/saf-agent:0.1.0}   # only for `saf k8s`
```

```bash
uv run saf up config.yaml          # one host: gateways on :8080 and :8081
uv run saf k8s config.yaml         # Kubernetes: writes .saf/k8s/saf.yaml and secrets.yaml
```

- Agents reach only the gateways, with a node token, and never Redis. Executors reach only Redis, as a Redis user that can touch nothing but the job stream.
- Sessions, approvals and budgets are shared through Redis with atomic scripts, so approving a call or spending a budget on one gateway counts on all of them. `run_python` approvals are checked by the gateway before a job is queued.
- On Kubernetes, sandboxes are pods under the gVisor RuntimeClass in their own namespace, which allows no network traffic. An admission policy refuses any pod there that is weaker than a SAF sandbox, and only the executors' service account may create them.

See [docs/cluster.md](docs/cluster.md) for the layout, the manifests and how to use your own Redis.

## Script registry and knowledge graph

Two more brokered tools, from blocks 7 and 8 of the blog post. The gateway holds the database passwords; the agent sees only the tools.

```yaml
tools:
  registry: {}      # scripts that worked, found again by intent (Postgres + pgvector)
  graph: {}         # servers, databases and what depends on what (Neo4j), read-only
```

- **`registry_search` / `registry_save`**: before writing code the model looks for a script that solved the same task. Saving needs a person's approval by default, so a prompt injection cannot plant code for later sessions, and found scripts still run only in the sandbox. Review and remove entries with `saf registry list | show | remove | reindex`.
- **`graph_lookup` / `graph_search`** (and read-only `graph_query` if you turn on `cypher`): pull the subgraph around `prod-vm-04` into context. You load the graph with `saf graph load inventory.yaml`.
- With `saf up` both databases run on an internal network that only the gateway joins, with generated passwords. Their data stays in `.saf/data` across `saf down`.

See [docs/registry-and-graph.md](docs/registry-and-graph.md).

## config.yaml

The `agent:` block is a native [Pydantic AI agent spec](https://pydantic.dev/docs/ai/core-concepts/agent-spec/) (instructions, model settings, capabilities, output schema...), so anything Pydantic AI supports works there. Every other key is SAF's.

```yaml
name: sales-analyst

agent:                             # a Pydantic AI agent spec
  model: openai:gpt-5
  instructions: Answer questions about /data/sales.csv using run_python.

credentials:                       # read by the gateway only; never literals
  openai: {env: OPENAI_API_KEY}    # or {file: /run/secrets/openai}

sandbox:                           # `sandbox: true` uses every default below
  backend: docker                  # docker | subprocess (bubblewrap)
  runtime: auto                    # auto | runsc (gVisor) | runc
  image: python:3.12-slim
  packages: [pandas]               # installed once, before any sandbox starts
  files: true                      # keep what the code writes to /tmp/output in ./outputs
  limits: {memory: 256m, cpus: 1, pids: 128, timeout: 30s, output: 1MiB}
  mounts:
    - {src: ./data, dst: /data}    # read-only; credential files are scrubbed out

gateway:
  audit: {sink: jsonl, path: ./var/audit}
```

See [docs/config.md](docs/config.md) for every option.

## What SAF hardens by default

- **Keys live only in the gateway.** The agent and executor run with an allowlisted environment, and literal secrets in the config are rejected.
- **Sandboxes** run with `--network none`, `--cap-drop ALL`, `no-new-privileges`, a read-only root, a `noexec` tmpfs, memory, CPU and PID limits, a private IPC namespace, an unprivileged user, and a seccomp profile stricter than Docker's default. gVisor is used when Docker has it.
- **Inputs are scrubbed.** Mounted folders are copied without `.env`, keys, cloud credentials, or symlinks that could point outside.
- **Output is capped** and every run has a hard time limit.
- **Everything is audited.** Each model call, client request, egress attempt, Docker proxy decision and sandbox job is written to an append-only JSONL log, without keys. Full files are renamed, and the oldest are deleted after ten (`gateway.audit`).
- **Traces.** Set [`tracing.endpoint`](docs/config.md#tracing) to see each turn, with its model and tool calls, in any OpenTelemetry tool. Prompts and answers stay out unless you ask for them.

Read [SECURITY.md](SECURITY.md) for the threat model and what each profile does and does not protect.

## Roadmap

| Phase | What ships |
| --- | --- |
| 0 (done) | Config schema, gateway with key injection and audit log, executor, Docker and bubblewrap sandboxes, `run_python`, CLI |
| 1 (done) | `compose` profile: separate hardened containers, no-network services over Unix sockets, Docker secrets, filtered Docker socket proxy, seccomp profile, egress allowlist, budgets, client API |
| 2 (done) | Approvals over the CLI and API, enforced in the gateway; brokered GitHub tool; MCP servers behind the gateway; lethal-trifecta check |
| 3 (done) | `cluster` profile: Redis bus with shared sessions, approvals and budgets; stateless gateways and agents; executor pool with job takeover; `saf k8s` manifests with gVisor, network policies and an admission policy for sandbox pods |
| **4 (this release)** | Script registry (pgvector) with approved saves, read-only infrastructure knowledge graph (Neo4j), both brokered in the gateway and run by `saf up` on a gateway-only network |

## Development

```bash
uv sync
uv run pytest -q        # sandbox tests skip if Docker or bubblewrap are missing
uvx ruff check src tests
```

After a change to `uv.lock`, run `uv run scripts/image_lock.py`: the SAF image is built from the lists it writes. The image gets a newer package, security fixes included, only when `uv.lock` changes. A weekly workflow ([update-packages.yml](.github/workflows/update-packages.yml)) opens a pull request with the newest versions. For that, turn on "Allow GitHub Actions to create and approve pull requests" under Settings > Actions > General.

`tests/test_stack.py` brings up a real stack with `saf up` and runs escape tests from inside it: code in a sandbox, a compromised agent container and a compromised executor container each try to get past the next boundary. It needs Docker with gVisor and is skipped otherwise. Behind a TLS-inspecting proxy, set `SAF_BUILD_CA_CERT` to its CA file so the image build can install packages.

`tests/test_cluster_stack.py` does the same for the cluster profile and also stops gateways and kills executors mid-job. `tests/test_cluster.py` needs `redis-server`. `tests/test_kubernetes.py` applies the manifests to a real Kubernetes API server when `SAF_K8S_ASSETS` points at the [envtest](https://github.com/kubernetes-sigs/controller-runtime/tree/main/tools/setup-envtest) binaries.

`tests/test_registry_graph.py` starts Postgres (pgvector) and Neo4j containers when the images are present, and `tests/test_data_stack.py` runs both inside a `saf up` stack.

```bash
uv run pytest tests/test_stack.py tests/test_cluster_stack.py tests/test_data_stack.py -q
```

Every CI run also builds the Python package. Download `saf-agent-dist` from the Artifacts section of a run's page (kept for 14 days, needs a GitHub sign-in), unzip it, and install the wheel with `uv pip install saf_agent-*.whl`. `saf up` needs a clone of the repo until SAF is on PyPI, because it builds its image from the source tree.

## License

[MIT](LICENSE). The bundled Docker seccomp profile is from [moby/profiles](https://github.com/moby/profiles) under the Apache License 2.0; see [NOTICE](NOTICE).
