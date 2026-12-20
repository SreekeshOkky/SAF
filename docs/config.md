# config.yaml reference

Only `agent.model` is required. Unknown keys are errors, so a typo never silently turns a protection off.

## `agent` (required)

A [Pydantic AI agent spec](https://pydantic.dev/docs/ai/core-concepts/agent-spec/), passed to `Agent.from_spec`. Use any spec field: `instructions`, `model_settings`, `capabilities`, `output_schema`, `retries`, and so on.

`model` must name its provider, for example `anthropic:claude-sonnet-5-5`, `openai:gpt-5`, `google:gemini-3-pro`, `zai:glm-4.6` or `ollama:llama3.2`. SAF points that provider at the gateway. The README's [Supported models](../README.md#supported-models) table lists the built-in providers and their key variables. A provider that Pydantic AI doesn't know is reached through its OpenAI-compatible API once you add it under `gateway.upstreams`. Bedrock and Vertex AI are not supported yet, because they use cloud signing instead of an API key.

## `name`

A label for logs. Default `saf-agent`.

## `profile`

`local` (default) runs the gateway, executor and agent as processes on your machine. `compose` runs them as hardened containers with `saf up` and needs `sandbox.backend: docker` (the default). `cluster` arrives in Phase 3.

## `credentials`

A map of provider name to a secret reference. Only the gateway reads these.

```yaml
credentials:
  anthropic: {env: ANTHROPIC_API_KEY}
  openai: {file: /run/secrets/openai_key}
```

A relative `file:` path is relative to the config file, like every other path in it.

Provider aliases such as `google-gla` or `openai-chat` are read as their provider (`google`, `openai`). If a provider has no entry, SAF uses its usual environment variable (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`, ...). Any literal string under a key ending in `api_key`, `token`, `password`, `secret` or `private_key`, anywhere in the file, is rejected.

## `sandbox`

`sandbox: true` turns on the defaults below and gives the agent `run_python`.

| Key | Default | Meaning |
| --- | --- | --- |
| `backend` | `docker` | `docker`: one hardened container per run. `subprocess`: bubblewrap on Linux. |
| `runtime` | `auto` | `auto` uses gVisor (`runsc`) when Docker has it, else `runc`. `runsc` fails if gVisor is missing. |
| `allow_runc` | `false` | Allow `runc` outside the `local` profile. |
| `image` | `python:3.12-slim` | Image for the docker backend. It needs `python` and coreutils `timeout`. |
| `network` | `none` | Always `none`. |
| `user` | `65534:65534` | User the code runs as inside the container. |
| `limits.memory` | `256m` | Memory, with swap disabled. |
| `limits.cpus` | `1` | CPUs (docker backend). |
| `limits.pids` | `128` | Processes and threads (docker backend). |
| `limits.timeout` | `30s` | Wall-clock limit for the code. |
| `limits.output` | `1MiB` | Bytes kept from stdout and from stderr. |
| `limits.tmp` | `64m` | Size of the writable `/tmp` (a tmpfs, so it counts against host memory). It is also `noexec` on the docker backend. The subprocess backend needs bubblewrap 0.9 or newer to cap it. |
| `mounts` | `[]` | `{src, dst}` pairs, always read-only. `src` is relative to the config file and must exist. |
| `scrub` | `true` | Copy mounts without credential files (`.env`, `.envrc`, `*.pem`, `credentials`, ...), credential folders (`.aws`, `.ssh`, `.config/gcloud`, `.config/gh`, ...) and symlinks, matching names case-insensitively. A mount that is itself inside a credential folder is refused. With `false`, `src` is bind-mounted as is and must be readable by `user`. |
| `allow_unsandboxed` | `false` | Let the subprocess backend run without bubblewrap. Tests only. |

## `tools`

```yaml
tools:
  run_python: true                 # or {description: "extra words for the model"}
```

`run_python` is on whenever `sandbox` is set, unless you turn it off with `run_python: false` (or `{enabled: false}`); then no executor starts. It always runs in the sandbox.

## `gateway`

| Key | Default | Meaning |
| --- | --- | --- |
| `upstreams` | built in | Add or override a provider: `{url, auth_header, auth_scheme, default_env, requires_key, allowed_methods, allowed_paths}`. For a built-in provider, only the fields you give change. A new provider needs `url`. |
| `audit.sink` | `jsonl` | `jsonl`, `stdout` or `none`. |
| `audit.path` | `./var/audit` | Folder for `gateway.jsonl` and `executor.jsonl`. |
| `timeout` | `600s` | Upstream request timeout. |
| `port` | `8080` | `compose`: the client API port on the host. |
| `bind` | `127.0.0.1` | `compose`: the host address the client API is published on. |
| `client_token` | none | `compose`: a secret reference (`{env: ...}` or `{file: ...}`). When set, the client API requires `Authorization: Bearer <token>`. |
| `egress.allow` | `[]` | `compose`: hosts agent-side tools may reach over HTTPS, such as `docs.python.org` or `*.wikipedia.org`. Empty means no egress. |
| `egress.ports` | `[443]` | Ports allowed for those hosts. |
| `egress.allow_private` | `false` | Allow hosts that resolve to private, loopback or link-local addresses. |
| `budgets.session_requests` | none | Model calls per session. Further calls get HTTP 429. |
| `budgets.session_tokens` | none | Input plus output tokens per session, counted from provider responses. |
| `budgets.total_tokens` | none | Tokens across all sessions since the gateway started. |

The gateway attaches a key only to inference requests: `POST` to paths such as `chat/completions`, `responses`, `embeddings`, `v1/messages` and Gemini's `models/*:generateContent`. Anything else (files, fine-tuning, batches, admin APIs) gets a 403. To allow more, set `allowed_paths` (glob patterns relative to `url`, `["*"]` for any) and `allowed_methods`.

With `requires_key: false`, a built-in provider no longer falls back to its usual environment variable, so a self-hosted server never receives your real provider key.

Example: a self-hosted OpenAI-compatible server.

```yaml
agent:
  model: openai-chat:my-model
gateway:
  upstreams:
    openai: {url: "http://llm.internal:8000/v1", default_env: INTERNAL_LLM_KEY}
```

## `compose`

Settings for `saf up`. All optional.

| Key | Default | Meaning |
| --- | --- | --- |
| `project` | `saf-<name>` | Docker Compose project name. |
| `image` | `saf-agent:local` | Image for the SAF services. |
| `build` | `true` | Build `image` from this SAF checkout (or from PyPI when installed as a package). Set `false` to use a published image. |
| `build_ca` | none | A CA certificate file to trust during the build, for networks behind a TLS-inspecting proxy. `SAF_BUILD_CA_CERT` does the same. |
| `memory` | `512m` | Memory limit for each SAF service container. |
| `pids` | `256` | Process limit for each SAF service container. |
| `extra_hosts` | `[]` | Extra `host:ip` entries for the gateway, such as `host.docker.internal:host-gateway` for a model server on your machine. |

`saf up` writes `compose.yaml`, a resolved `config.yaml`, the seccomp profile and folders for jobs, staging, audit logs and secrets to `.saf/` next to your config. Don't edit them; edit your config and run `saf up` again. Each service writes its audit log to its own folder, `.saf/audit/<service>/`, and sees only that folder, so a compromised executor cannot change the gateway's or the Docker proxy's records.

## `runtime_dir`

Where the gateway and executor put their Unix sockets and logs. Default `./var/run`. If the path is too long for a Unix socket, SAF uses a private temporary folder.
