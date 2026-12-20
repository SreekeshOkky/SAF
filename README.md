# SAF: Sandboxed Agent Framework

Run a [Pydantic AI](https://ai.pydantic.dev) agent behind real trust boundaries, from one `config.yaml`.

```yaml
agent:
  model: anthropic:claude-sonnet-5-5
```

That is a complete agent. Every harness feature is a block you add to the same file when you need it.

SAF turns the architecture from [Building a clustered, sandboxed AI agent](https://sreekeshokky.in/blog/clustered-sandboxed-ai-agent-architecture/) into a framework, hardened with the recommendations in Anthropic's [Securely deploying AI agents](https://code.claude.com/docs/en/agent-sdk/secure-deployment) guide. It works with any model Pydantic AI supports.

> **Status: alpha (Phase 0).** The `local` profile works today. The `compose` and `cluster` profiles, approvals, budgets and brokered tools are on the [roadmap](#roadmap).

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
| **Gateway** | Your API keys, the audit log | Docker access |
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

The [examples](examples/) folder has a minimal agent, a sales analyst that computes answers over a mounted CSV, and an agent on a local Ollama model.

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
- **Sandboxes** run with `--network none`, `--cap-drop ALL`, `no-new-privileges`, a read-only root, a `noexec` tmpfs, memory, CPU and PID limits, a private IPC namespace, and an unprivileged user. gVisor is used when Docker has it.
- **Inputs are scrubbed.** Mounted folders are copied without `.env`, keys, cloud credentials, or symlinks that could point outside.
- **Output is capped** and every run has a hard time limit.
- **Everything is audited.** Each model call and each sandbox job is written to an append-only JSONL log, without keys.

Read [SECURITY.md](SECURITY.md) for the threat model and what the `local` profile does and does not protect.

## Roadmap

| Phase | What ships |
| --- | --- |
| **0 (this release)** | Config schema, gateway with key injection and audit log, executor, Docker and bubblewrap sandboxes, `run_python`, CLI |
| 1 | `compose` profile: separate hardened containers, internal network, Docker secrets, filtered Docker socket proxy, egress allowlist, budgets |
| 2 | Approvals, brokered credentialed tools (GitHub first), MCP behind the gateway, lethal-trifecta check |
| 3 | `cluster` profile: Redis bus, stateless gateways, executor pool, Kubernetes with gVisor |
| 4 | Script registry (pgvector) and infrastructure knowledge graph (Neo4j) |

## Development

```bash
uv sync
uv run pytest -q        # sandbox tests skip if Docker or bubblewrap are missing
uvx ruff check src tests
```

## License

[MIT](LICENSE)
