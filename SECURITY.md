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
| Docker | Only the executor talks to Docker. The agent cannot start containers. |
| Accountability | Every model call and every sandbox job is logged to JSONL, without keys. |

## What each profile guarantees

### `local` (Phase 0)

The gateway, executor and agent are separate processes started by `saf run` or `saf chat`.

- Keys are never in the agent's or executor's environment, and the agent never reads a secret reference. Those two processes get an allowlisted environment, and every variable named in `credentials` or used as a provider's key variable is removed from it.
- Each `runtime_dir` is locked while a session runs, so a second session on the same config is refused instead of taking over the first one's sockets.
- Model-written code runs in a real sandbox (Docker or bubblewrap), so it cannot read your keys, your home directory, or the network.
- **Limit:** all three processes run as your user. Code that compromised the *agent process itself* (not the sandbox) could read the gateway's memory or files your user can read. The agent process does not execute model-written code, so this needs a bug in SAF, Pydantic AI or a dependency. Use the `compose` profile (Phase 1) when that matters.
- **Limit:** the agent process has your machine's network. Pydantic AI capabilities that fetch URLs or start MCP servers run in the agent process with that access. Phase 1 puts the agent on a network with no internet route.

### `subprocess` sandbox backend

Uses bubblewrap namespaces and rlimits, and needs bubblewrap 0.9 or newer so `/tmp` can be size-capped. It shares the host kernel, has no PID-count limit, and its `/tmp` is not `noexec`. Prefer the Docker backend, ideally with gVisor, for anything beyond local development. `allow_unsandboxed: true` turns the sandbox off and exists only for tests.

### Without gVisor

Docker's default `runc` shares the host kernel with the sandbox, so a kernel exploit could escape it. SAF allows `runc` in the `local` profile and refuses it elsewhere unless you set `sandbox.allow_runc: true`. Install gVisor: <https://gvisor.dev/docs/user_guide/install/>.

## Known gaps (planned)

- Egress allowlists, budgets and approvals (Phases 1 and 2).
- A filtered Docker socket proxy for the executor (Phase 1). Today the executor uses the Docker CLI with your Docker access.
- A custom seccomp profile (Phase 1). Today sandboxes use Docker's default profile.
- TLS inspection for allowlisted egress (later). A hostname allowlist alone can be bypassed with domain fronting; SAF sandboxes have no network at all, so this applies only to agent-side web tools.

## References

- [Securely deploying AI agents](https://code.claude.com/docs/en/agent-sdk/secure-deployment), Anthropic
- [The lethal trifecta for AI agents](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/), Simon Willison
- [OWASP Top 10 for LLM applications](https://owasp.org/www-project-top-10-for-large-language-model-applications/)
