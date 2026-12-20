# SAF: Sandboxed Agent Framework

Run a [Pydantic AI](https://ai.pydantic.dev) agent behind real trust boundaries, from one `config.yaml`.

```yaml
agent:
  model: anthropic:claude-sonnet-5-5
```

That is a complete agent. Every harness feature is a block you add to the same file when you need it.

SAF turns the architecture from [Building a clustered, sandboxed AI agent](https://sreekeshokky.in/blog/clustered-sandboxed-ai-agent-architecture/) into a framework, hardened with the recommendations in Anthropic's [Securely deploying AI agents](https://code.claude.com/docs/en/agent-sdk/secure-deployment) guide. It works with any model Pydantic AI supports.

> **Status: alpha (Phase 1).** The `local` and `compose` profiles work today. Approvals, brokered tools and the `cluster` profile are on the [roadmap](#roadmap).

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
- **Budgets.** `gateway.budgets` caps model calls and tokens per session and in total. The gateway counts tokens from the provider's own responses.
- **Client API.** The gateway listens on `127.0.0.1:8080` by default (`gateway.port`, `gateway.bind`). Set `gateway.client_token: {env: SAF_CLIENT_TOKEN}` to require a bearer token.

The stack needs Docker with Compose v2 and, unless you allow runc, [gVisor](https://gvisor.dev/docs/user_guide/install/). `saf up` writes the generated files to `.saf/` next to your config. Keys that come from environment variables are written to `.saf/secrets/` (mode 0600) for Docker to mount, and `saf down` deletes them.

The [examples](examples/) folder has a minimal agent, a sales analyst that computes answers over a mounted CSV, and an agent on a local Ollama model.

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
- **Everything is audited.** Each model call, client request, egress attempt, Docker proxy decision and sandbox job is written to an append-only JSONL log, without keys.

Read [SECURITY.md](SECURITY.md) for the threat model and what each profile does and does not protect.

## Roadmap

| Phase | What ships |
| --- | --- |
| 0 (done) | Config schema, gateway with key injection and audit log, executor, Docker and bubblewrap sandboxes, `run_python`, CLI |
| **1 (this release)** | `compose` profile: separate hardened containers, no-network services over Unix sockets, Docker secrets, filtered Docker socket proxy, seccomp profile, egress allowlist, budgets, client API |
| 2 | Approvals, brokered credentialed tools (GitHub first), MCP behind the gateway, lethal-trifecta check |
| 3 | `cluster` profile: Redis bus, stateless gateways, executor pool, Kubernetes with gVisor |
| 4 | Script registry (pgvector) and infrastructure knowledge graph (Neo4j) |

## Development

```bash
uv sync
uv run pytest -q        # sandbox tests skip if Docker or bubblewrap are missing
uvx ruff check src tests
```

`tests/test_stack.py` brings up a real stack with `saf up` and runs escape tests from inside it: code in a sandbox, a compromised agent container and a compromised executor container each try to get past the next boundary. It needs Docker with gVisor and is skipped otherwise. Behind a TLS-inspecting proxy, set `SAF_BUILD_CA_CERT` to its CA file so the image build can install packages.

```bash
uv run pytest tests/test_stack.py -q
```

## License

[MIT](LICENSE). The bundled Docker seccomp profile is from [moby/profiles](https://github.com/moby/profiles) under the Apache License 2.0; see [NOTICE](NOTICE).
