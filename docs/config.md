# config.yaml reference

Only `agent.model` is required. Unknown keys are errors, so a typo never silently turns a protection off.

## `agent` (required)

A [Pydantic AI agent spec](https://pydantic.dev/docs/ai/core-concepts/agent-spec/), passed to `Agent.from_spec`. Use any spec field: `instructions`, `model_settings`, `capabilities`, `output_schema`, `retries`, and so on.

`capabilities` takes Pydantic AI's own names, those of the [`pydantic-ai-harness`](https://pydantic.dev/docs/ai/harness/) package (`uv sync --extra harness`), and any an installed package publishes as a `pydantic_ai.capabilities` entry point. An unknown name is an error. A package missing on this machine is an error in the `local` profile and a warning in the others, where the agent runs in the SAF image.

`saf validate` checks the names of capabilities, not their options, so a wrong option shows up only when the agent starts. **`pydantic-ai-harness` 1.0 removed the options it had marked as deprecated**, and an agent whose config still has one no longer starts. The ones most likely to be in a config:

| Capability | Removed option | Use instead |
| --- | --- | --- |
| `Shell`, `FileSystem` | `cwd` | `working_dir`, but see below |
| `FileSystem` | `protected_patterns` | `read_only_patterns` |
| `SubAgents` | `tool_retries` | `max_retries` |
| `KeenableSearch` | `num_results` | `max_results` |
| `Planning` | `cache_ttl` | Nothing. Set caching in `model_settings`, such as `anthropic_cache_messages`. |
| `RepoContext` | `workspace_dir` | Nothing. The folder comes from the workspace, such as `LocalWorkspace`. |

`cwd` was already ignored before 1.0, while `working_dir` takes effect: in the `local` profile it lets the model work on your machine, outside the sandbox. `Freehand`, new in 1.1, gives the model a single `shell` tool and does the same when it has a `working_dir`. `saf validate` warns about both.

`model` must name its provider, for example `anthropic:claude-sonnet-5-5`, `openai:gpt-5`, `google:gemini-3-pro`, `zai:glm-4.6` or `ollama:llama3.2`. SAF points that provider at the gateway. The README's [Supported models](../README.md#supported-models) table lists the built-in providers and their key variables. A provider that Pydantic AI doesn't know is reached through its OpenAI-compatible API once you add it under `gateway.upstreams`. Bedrock and Vertex AI are not supported yet, because they use cloud signing instead of an API key.

## `name`

A label for logs. Default `saf-agent`.

## `profile`

`local` (default) runs the gateway, executor and agent as processes on your machine. `compose` runs them as hardened containers with `saf up` and needs `sandbox.backend: docker` (the default). `cluster` runs several of each around Redis, on one host with `saf up` or on Kubernetes with `saf k8s`; see [cluster.md](cluster.md).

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
| `image` | `python:3.12-slim` | Image for the docker backend. It needs `python` and coreutils `timeout`. With `packages`, also `pip`. |
| `packages` | `[]` | Python packages the code may import, such as `pandas` or `numpy==2.2.*`. See below. |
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
| `files` | off | `true`, or the settings below, to keep files the code writes. |
| `files.dir` | `./outputs` | Where they are kept, relative to the config file. It may not hold the config, overlap a mount, `.saf`, the audit log or a secret file, or be inside a folder for credentials such as `~/.ssh`. |
| `files.max_files` | `20` | Files per run. |
| `files.max_bytes` | `10MiB` | Bytes per run, all files together. At most `32MiB`, because the executor holds them in memory; `limits.tmp` applies as well. |
| `files.max_total` | `1GiB` | Bytes in `files.dir`, at least `1MiB`. Each file and folder counts as at least 4 KiB. When it is full, new files are refused until you clear it. |
| `allow_unsandboxed` | `false` | Let the subprocess backend run without bubblewrap. Tests only. |

### `sandbox.files`

```yaml
sandbox:
  files: true
```

The model is told to write files for you, such as charts and CSVs, to `/tmp/output`. After each run SAF copies them to `outputs/<session>/<run>/`, and `saf chat` and `saf run` print where each one is. The model gets only the names; later runs can't read the files.

With `saf up`, each reply of the client API also lists the files its runs made (an error reply too, if there are any), as `"files": [{"path": "<run>/<name>", "bytes": 123}]`. `GET /v1/sessions/<id>/files` lists all of a session's files (the newest 1,000), and `GET /v1/sessions/<id>/files/<path>` downloads one. Both work until the session ends. The copies in the folder stay until you delete them.

- Links, sockets and names that could leave the folder are refused, and the model is told what was left out.
- Files written before a time limit stopped the code are kept.
- Treat the files as untrusted, like anything the code produces. A spreadsheet or HTML file can carry its own code.
- `saf k8s` doesn't support it yet.

### `sandbox.packages`

```yaml
sandbox:
  packages: [pandas, matplotlib==3.10.*]
  limits: {memory: 512m}
```

Sandboxes have no network, so they can't install anything themselves. `saf up`, `saf run` and `saf chat` install the packages once, on top of `image`, into a local image named `saf-sandbox:<hash>`. A later start reuses it until `image` or `packages` changes. The model is told which packages it has.

- Entries are names with an optional version, from PyPI. URLs, paths, pip options and conditions (`; sys_platform == ...`) are refused.
- Only wheels are installed, so installing runs no code from a package. A package without a wheel for the image's Python fails the build.
- A package without a version gets the newest one at build time and stays there. Pin versions if you need the same ones everywhere. To get newer ones, delete the image with `docker rmi` and start again.
- Behind a TLS-inspecting proxy, set `compose.build_ca` or `SAF_BUILD_CA_CERT`; this build uses it too.
- It needs the docker backend. `saf k8s` refuses it; see [cluster.md](cluster.md#on-kubernetes-saf-k8s).

## `tools`

```yaml
tools:
  run_python: true                 # or {description: "extra words for the model"}
```

`run_python` is on whenever `sandbox` is set, unless you turn it off with `run_python: false` (or `{enabled: false}`); then no executor starts. It always runs in the sandbox.

### `tools.github`

A brokered GitHub tool. The gateway holds the token and makes every call.

| Key | Default | Meaning |
| --- | --- | --- |
| `repos` | required | `owner/name` or `owner/*`, matched case-insensitively. Calls to any other repository are refused. |
| `allow` | `[issues.read, pulls.read, contents.read]` | Scopes: `issues.read` (list, read, search issues), `pulls.read` (list and read pull requests with patches), `contents.read` (read a text file), `issues.write` (comment, open issues). |
| `credential` | `github` | The `credentials` entry with the token. Use a fine-grained token limited to the same repositories. |
| `api_url` | `https://api.github.com` | GitHub Enterprise Server: `https://HOST/api/v3`. |

### `tools.registry`

The script registry: scripts that worked, found again by what they were for (Postgres with pgvector). The gateway holds the database password and the embedding key. See [registry-and-graph.md](registry-and-graph.md).

| Key | Default | Meaning |
| --- | --- | --- |
| `url` | run by `saf up` | A secret reference to `postgresql://user:password@host:5432/db`. Required in the `local` profile and on Kubernetes. |
| `embedding` | `openai:text-embedding-3-small` | A Pydantic AI embedding model. Its provider's key comes from `credentials` (or the provider's usual environment variable). |
| `dimensions` | `1536` | Embedding size. Fixed once the table exists. Above 2000, searches run without an index. |
| `namespace` | the config's `name` | Scripts are kept per namespace. |
| `min_score` | `0.4` | Cosine similarity a script needs to be returned. Depends on the model: related texts often score only 0.4 to 0.6 with OpenAI's `text-embedding-3` models, and higher with many others. |
| `limit` | `3` | Most scripts a search returns. |
| `max_code` | `64000` | Largest script, in bytes. |

`registry_save` is in the default `approvals.ask`, so saving needs a person's approval.

### `tools.graph`

The infrastructure knowledge graph (Neo4j), read-only for the agent.

| Key | Default | Meaning |
| --- | --- | --- |
| `url` | run by `saf up` | `bolt://host:7687` or `neo4j+s://...`. Required with `auth` in the `local` profile and on Kubernetes. |
| `auth` | run by `saf up` | A secret reference to `user/password`. |
| `database` | `neo4j` | |
| `cypher` | `false` | Also give the agent `graph_query`, for read-only Cypher. |
| `max_depth` | `2` | Deepest `graph_lookup`. |
| `max_rows` | `200` | Rows returned at most. `graph_query` also stops at about 62,000 characters. |
| `timeout` | `10` | Seconds per query. |

## `mcp`

MCP servers the gateway connects to, keyed by a short name (lowercase letters, digits, `_`). The agent sees each tool as `<name>_<tool>`, with characters other than letters, digits, `_` and `-` replaced by `_`. A tool whose name would be longer than 64 characters or is already taken is skipped and reported in the gateway's audit log.

| Key | Default | Meaning |
| --- | --- | --- |
| `url` | | Streamable HTTP endpoint (a URL ending in `/sse` uses SSE). |
| `command` | | A stdio server, as a list. `local` profile only. It gets only `PATH` and `env`, not your environment. |
| `env` | `{}` | Environment for a stdio server. No secrets; use `credential`. |
| `credential` | none | A `credentials` entry, sent as `Authorization: Bearer` (HTTP) or as `credential_env` (stdio). |
| `credential_env` | `MCP_TOKEN` | Variable name for the credential of a stdio server. |
| `tools` | all | Only these tools (`fnmatch` patterns on the server's tool names). |
| `trust` | all `true` | `private_data`, `untrusted_content`, `can_send`: what the tools can do, for the trifecta check. Unknown means yes. |
| `timeout` | `60s` | Per-request timeout. |

A server that cannot be reached at start is logged as `mcp.error`, and the rest still work. The gateway keeps trying it, at most a minute apart; once it answers, `mcp.connected` is logged and the agent sees its tools within a few seconds.

## `approvals`

| Key | Default | Meaning |
| --- | --- | --- |
| `ask` | `[github_comment, github_create_issue, registry_save]` | Tool names or `fnmatch` patterns (`run_python`, `notes_*`) that need a person's yes before they run. Setting it replaces the default. |
| `timeout` | `1h` | Pending approvals expire after this long. The next prompt then drops the paused turn and starts a new one. In the stack profiles, a session unused for this long plus an hour is forgotten, and its next request gets a 404. |

In the `compose` profile, approvals for gateway tools (GitHub and MCP) are enforced by the gateway. For `run_python`, and in the `local` profile, the agent process asks; see SECURITY.md.

The client API's `POST /v1/sessions/{id}/approvals` needs one decision for each waiting call, or nothing is recorded. If the resumed run fails, the agent rolls the whole turn back and the approvals lapse: send the prompt again. Approved tools may already have run by then. `saf chat` and `saf run` show every call in full, with control and invisible characters escaped.

## Streamed replies

`saf chat` and `saf run` show the reply while the model writes it when the output is a terminal. `--no-stream` turns that off. When you pipe `saf run`, it prints only the final answer.

Over the client API, send `Accept: text/event-stream` with `POST /v1/sessions/<id>/messages` or `/approvals`:

```
event: start
data: {}

event: text
data: {"text": "The 50th prime"}

event: tool
data: {"tool": "run_python"}

event: done
data: {"status": "done", "output": "The 50th prime is 229.", "usage": {...}}
```

| Event | Meaning |
| --- | --- |
| `start` | A new block of text begins. The model often writes one before a tool call and one after. |
| `text` | More of that block. |
| `tool` | The agent calls a tool. If the tool needs approval, it has not run yet. |
| `retry` | The last block was rejected, for example by an output check. The model answers again. |
| `done` | The last event, with the same body as a reply without streaming, including `needs_approval`. |
| `error` | The last event instead of `done`: `{"error": "...", "status": 502}`, with `files` if the turn left any. |

An error in the first second, such as a session that waits for approvals, is a plain JSON reply with its own status code. Later ones are `error` events, because the reply has begun by then. A step that takes longer than 15 minutes ends with an error. Lines that start with `:` keep the connection open; ignore them. Closing the connection does not stop the turn: it runs to its end and stays in the session.

## `history`

Every model call carries the whole chat, so a long session would end with the model refusing it. On by default, SAF shortens the older half of the chat when a request would pass `max_tokens`, and also when the model refuses a request as too long. No model is asked, so it costs nothing.

- The recent messages, and the question the agent is working on, stay whole.
- Older messages become one line each: the first 300 characters of what you or the agent wrote, or the name of the tool it used. What tools returned is left out. When there are too many lines, the agent's go before yours.
- Where instructions, tool definitions and the question fill most of `max_tokens`, the other messages may still take up half of it, so the agent does not lose each result as soon as it has it. A request can then be larger than `max_tokens`.
- The agent can no longer see the rest, so tell it again about details from early in a long chat. The reply carries `"shortened": true` in the API, and `saf chat` prints a note.

| Key | Default | Meaning |
| --- | --- | --- |
| `max_tokens` | 80% of the model's context window, or 100,000 when it is not known | Shorten when a request would be larger than this. The instructions and tool definitions count too, so set it well above them: `saf validate` warns below 10,000. |

`history: false` always sends every message in full.

For summaries written by a model, add a capability from `pydantic-ai-harness` such as `SummarizingCompaction` under `agent.capabilities`. It is asked first, and SAF shortens only if it does nothing. A `CompactionThreshold` there replaces `max_tokens`.

## `tracing`

Sends [OpenTelemetry](https://opentelemetry.io) traces to a collector, so you can see what the agent did in each turn: every model call and tool call, how long it took, its tokens and its errors. Off by default. Outside the SAF image, install the packages with `uv sync --extra tracing`.

```yaml
tracing:
  endpoint: https://otel.example.com     # OTLP over HTTP; /v1/traces is added
  headers:
    authorization: {env: OTEL_AUTHORIZATION}   # the whole value, such as "Bearer ..."
```

| Key | Default | Meaning |
| --- | --- | --- |
| `endpoint` | | The collector's OTLP/HTTP address. A path is used as given; without one, `/v1/traces` is added. |
| `headers` | none | Headers for the collector, each a secret reference. Only the gateway reads them. |
| `content` | `false` | Also record prompts, answers, what tools were given and returned, and the text of errors. Without it a failed call shows only the kind of error; the audit log has the text. A value over 32,000 characters is shortened, the oldest messages first. They then leave your machine for the collector. |

One trace covers one step of a session (a message, or the answers to approvals), with spans from two services:

- `saf-gateway`: the turn, and what the gateway did itself, including model calls, tools, approvals and outbound connections, with the same fields as the audit log. The agent can't change or hide these.
- `saf-agent`: the agent's own view, sent through the gateway. A compromised agent could make these up.

Every span has `saf.session`, so you can find all the turns of a session. Outbound connections (`gateway egress.connect` and `egress.denied`) are the exception: they pass through the agent's proxy, which doesn't know the session, so each is a trace of its own. In the local profile there is no client API, so a trace starts with the agent's run. What happens inside a sandbox isn't traced; the span of the `run_python` call shows how long it took. A `traceparent` header on a client API request puts the turn in your own trace. When the collector is down, turns go on and the spans are lost; the audit log notes `trace.error` at most once a minute.

In the `compose` and `cluster` profiles, `localhost` is the gateway's container. For a collector on your machine, use `http://host.docker.internal:4318` and `compose.extra_hosts: ["host.docker.internal:host-gateway"]`.

## `gateway`

| Key | Default | Meaning |
| --- | --- | --- |
| `upstreams` | built in | Add or override a provider: `{url, auth_header, auth_scheme, default_env, requires_key, allowed_methods, allowed_paths}`. For a built-in provider, only the fields you give change. A new provider needs `url`. |
| `audit.sink` | `jsonl` | `jsonl`, `stdout` or `none`. |
| `audit.path` | `./var/audit` | Folder for `gateway.jsonl` and `executor.jsonl`. |
| `audit.max_bytes` | `50MiB` | Start a new file when the log would pass this size. At least 10,000 bytes. |
| `audit.keep` | `10` | Full files to keep, as `gateway.jsonl.1` (the newest), `gateway.jsonl.2` and so on. **Older ones are deleted**, so raise this or copy the files elsewhere if you must keep a longer record. |
| `timeout` | `600s` | Upstream request timeout. |
| `port` | `8080` | `compose`: the client API port on the host. |
| `bind` | `127.0.0.1` | `compose`: the host address the client API is published on. |
| `client_token` | none | `compose`: a secret reference (`{env: ...}` or `{file: ...}`). When set, the client API requires `Authorization: Bearer <token>`. Without it, the API answers only when addressed as `localhost` or an IP address, and refuses requests whose `Origin` is another site, so a web page in your browser cannot use it. Set a token to reach the API under a host name. |
| `egress.allow` | `[]` | `compose`: hosts agent-side tools may reach over HTTPS, such as `docs.python.org` or `*.wikipedia.org`. Empty means no egress. |
| `egress.ports` | `[443]` | Ports allowed for those hosts. |
| `egress.allow_private` | `false` | Allow hosts that resolve to private, loopback or link-local addresses. |
| `budgets.session_requests` | none | Model calls per session. Further calls get HTTP 429. |
| `budgets.session_tokens` | none | Input plus output tokens per session, counted from provider responses, or estimated (about 4 characters per token) when a reply has no count or was cut off. |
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
| `build` | `true` | Build `image` from this SAF checkout (or from PyPI when installed as a package). The packages SAF depends on have the exact versions and hashes from `uv.lock`. SAF itself comes from the checkout, or, when installed as a package, from PyPI by its version alone, without a hash. `saf up` first gets the newest `python:3.12-slim` base, with its security fixes; without a registry it warns and uses the one it has. Set `false` to use a published image. |
| `build_ca` | none | A CA certificate file to trust during the build, for networks behind a TLS-inspecting proxy. `SAF_BUILD_CA_CERT` does the same. |
| `memory` | `512m` | Memory limit for each SAF service container. |
| `pids` | `256` | Process limit for each SAF service container. |
| `extra_hosts` | `[]` | Extra `host:ip` entries for the gateway, such as `host.docker.internal:host-gateway` for a model server on your machine. |
| `logs.max_size`, `logs.max_files` | `10MiB`, `3` | How much Docker keeps of what each container prints (`saf logs`). `max_size` is at least 10,000 bytes. `logs: false` leaves it to your Docker daemon's settings, for example when it sends logs elsewhere. |

**Known issue: `additional privileges requested`.** With some Docker Compose versions, `saf up` can't build the image when the `build_ca` (or `SAF_BUILD_CA_CERT`) file is outside the folder you run it from. It stops with `additional privileges requested: pass "--allow=fs.read=..."`. Of the versions tried, 2.37.0 to 5.6.1 fail, while 2.36.2 and 5.7.0 and later work. Do one of these:

- Update Docker Compose to 5.7.0 or later.
- Run `saf up` from a folder that contains the certificate, directly or in a subfolder.
- Turn that check off for one command: `BUILDX_BAKE_ENTITLEMENTS_FS=0 uv run saf up config.yaml`. The check asks before a build reads files outside the current folder.
| `registry_image` | `pgvector/pgvector:pg17` | Image for the registry database when `tools.registry` has no `url`. |
| `graph_image` | `neo4j:5-community` | Image for the graph database when `tools.graph` has no `url`. |

`saf up` writes `compose.yaml`, a resolved `config.yaml`, the seccomp profile and folders for jobs, staging, audit logs, secrets and database data (`.saf/data`, kept by `saf down`) to `.saf/` next to your config. Don't edit them; edit your config and run `saf up` again. That replaces only the services whose config or keys changed; open chats in the `compose` profile end when the agent is replaced. Each service writes its audit log to its own folder, `.saf/audit/<service>/`, and sees only that folder, so a compromised executor cannot change the gateway's or the Docker proxy's records.

## `cluster`

Replica counts and settings for the `cluster` profile (see [cluster.md](cluster.md)).

| Key | Default | Meaning |
| --- | --- | --- |
| `gateways` | `2` | Gateway nodes. With `saf up`, node *n* publishes the client API on `gateway.port + n - 1`. |
| `agents` | `2` | Agent nodes. |
| `executors` | `2` | Executor nodes. |
| `node_token` | generated | A secret reference shared by gateways and agents. `saf up` and `saf k8s` generate one if you leave it out. |
| `job_grace` | `30` | Seconds without a renewal from a job's executor before another executor takes it over (executors renew every `job_grace / 3` seconds while a job runs). |

## `bus`

Redis for the `cluster` profile. Leave it out: `saf up` and `saf k8s` run Redis with generated ACL users.

| Key | Default | Meaning |
| --- | --- | --- |
| `url` | none | A secret reference to `redis://user:password@host:6379/0` for the gateways, for your own Redis (with `kubernetes.redis: false`). |
| `executor_url` | `url` | The executors' URL. Give them an ACL user that can reach only the job keys. |
| `prefix` | `saf` | Key prefix. |

## `kubernetes`

Settings for `saf k8s`.

| Key | Default | Meaning |
| --- | --- | --- |
| `image` | required | The SAF image your cluster pulls. Build it from the repo's `Dockerfile`. |
| `namespace` | `saf` | Namespace for the SAF pods. |
| `sandbox_namespace` | `saf-sandbox` | Namespace for sandbox pods. |
| `runtime_class` | `gvisor` | The RuntimeClass sandbox pods must use. |
| `create_runtime_class` | `true` | Write the RuntimeClass. Turn off where the platform has one (GKE Sandbox). |
| `runtime_handler` | `runsc` | The RuntimeClass handler. |
| `services_use_runtime_class` | `true` | Run the gateway, agent and executor pods under gVisor too. |
| `api_server_cidr` | none | The API server's address range, to limit the executors' egress to it. |
| `redis` | `true` | Run Redis in the namespace. |
| `memory` | `512Mi` | Memory limit for each SAF pod. |

## `runtime_dir`

Where the gateway and executor put their Unix sockets and logs. Default `./var/run`. If the path is too long for a Unix socket, SAF uses a private temporary folder.
