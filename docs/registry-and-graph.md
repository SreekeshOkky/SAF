# Script registry and knowledge graph

Two optional tools from blocks 7 and 8 of the [blog post](https://sreekeshokky.in/blog/clustered-sandboxed-ai-agent-architecture/). Both are brokered: the gateway holds the database credentials and runs every query, and the agent sees only the tools.

```yaml
profile: compose
agent:
  model: anthropic:claude-sonnet-5-5
  instructions: |
    Before writing a script, search the registry. Use the graph for questions
    about specific servers and databases.
sandbox: true
credentials:
  anthropic: {env: ANTHROPIC_API_KEY}
  openai: {env: OPENAI_API_KEY}        # for the embedding model
tools:
  registry: {}                         # saf up runs Postgres with pgvector
  graph: {}                            # saf up runs Neo4j
```

```bash
uv run saf up config.yaml
uv run saf graph load inventory.yaml config.yaml
uv run saf chat config.yaml
```

Install the extras when you run SAF outside its image: `pip install "saf-agent[registry,graph]"`.

## Script registry (pgvector)

The agent gets two tools:

| Tool | What it does | Approval |
| --- | --- | --- |
| `registry_search(intent)` | Embeds the intent and returns the closest saved scripts (cosine similarity, at least `min_score`), with their code, notes and how often they were used. Scripts are never cut: a match that doesn't fit in the answer is left out. | No |
| `registry_save(intent, code, notes)` | Embeds the intent and stores the script. The same code is stored once per namespace. | **Yes, by default** |

The flow from the post: before writing code, the model searches the registry. If a script matches, it reads the code and runs it with `run_python`; if not, it writes one, runs it, and may save it.

Why saving needs approval: a saved script is read by later sessions, which may trust it. Without review, a prompt injection in one session (a poisoned file, issue or web page) could plant code that a later session runs. With `registry_save` in `approvals.ask` (the default), a person sees the intent and the full code before anything is stored. If you remove it from `ask`, `saf validate` counts registry scripts as content others wrote in the [lethal-trifecta check](../SECURITY.md#the-lethal-trifecta).

What protects you either way:

- Found scripts are data. The tool result says so, and they run only through `run_python`, in the sandbox, like any other code.
- Each entry records the session that saved it and the SHA-256 of its code.
- `saf registry list`, `saf registry show ID` and `saf registry remove ID` let you review and remove entries. In the `compose` and `cluster` profiles they run inside the gateway container, the only one that can reach the database.
- Scripts are kept per `namespace` (default: the config's `name`), so two agents sharing a database don't see each other's scripts.

The embedding model is any Pydantic AI embedding model whose provider SAF has installed (`openai:...` and `google:...` out of the box, or an OpenAI-compatible server named under `gateway.upstreams`, as in `mylab:bge-m3`). The gateway calls it directly with the provider's key; the agent never sees it. `dimensions` must match the model and is fixed once the table exists.

`min_score` decides what counts as a match, and scores differ a lot between models. The default, 0.4, is a starting point for OpenAI's `text-embedding-3` models. Each result carries its `score`, so raise the value if unrelated scripts come back.

Searches only compare scripts embedded with the current model. After you change `embedding`, run `saf registry reindex` to embed the older scripts again.

## Knowledge graph (Neo4j)

The graph holds your infrastructure: nodes are servers, databases, services and collectors, and edges are the dependencies between them. You load it; the agent only reads it.

```yaml
# inventory.yaml
nodes:
  - {name: prod-vm-04, type: Server, props: {os: ubuntu, region: eu-west-1}}
  - {name: mongo-main, type: Database, props: {engine: mongodb}}
  - {name: zabbix-01, type: Collector}
edges:
  - {from: prod-vm-04, to: mongo-main, type: HOSTS}
  - {from: zabbix-01, to: prod-vm-04, type: MONITORS, props: {interval: 60}}
```

```bash
uv run saf graph load inventory.yaml config.yaml            # merge
uv run saf graph load inventory.yaml config.yaml --replace  # start over
```

A load is one transaction: if any part fails, the graph stays as it was. Names are unique, and a node has one type, so loading it with another type replaces the old one. Types become labels and relationship types, so they must be plain identifiers; property values are scalars or lists of scalars. Every node SAF loads also carries the `SAF` label. `graph_lookup` and `graph_search` see only those nodes; `graph_query` can read the whole database, so keep other data out of it or leave `cypher` off.

The agent gets:

| Tool | What it does |
| --- | --- |
| `graph_lookup(name, depth)` | The entity and everything within `depth` hops (up to `max_depth`), with the relationships. Closest first: `max_rows` relationships at most. |
| `graph_search(text, type)` | Entities whose name contains the text, optionally of one type. |
| `graph_query(cypher, params)` | Only with `cypher: true`. Read-only Cypher. |

`graph_query` has three layers. Statements with writes, procedure calls (`CALL`), `LOAD CSV` (which can fetch URLs), database switching or admin commands are refused by a keyword filter, and then by the plan Neo4j makes for the statement (`EXPLAIN`), before anything runs. `\u` escapes are refused too; pass such values in `params`. What is left runs in a read transaction, which Neo4j itself refuses to write in, with a timeout and a row cap. Each query runs in a process of its own with a 256 MB memory limit, one at a time, so a statement that returns a huge value fails without harming the gateway (macOS does not enforce the memory limit in the `local` profile). Neo4j Community has no read-only users, so these checks are what keep the agent from changing the graph; with Enterprise, give the gateway a reader role as well.

## When a database is down

The gateway starts without it and reports the error in its audit log. The tools stay listed, answer that the database is unavailable, and reconnect on a later call once it is back.

## Where the databases run

| Profile | Registry and graph |
| --- | --- |
| `local` | Your databases: set `tools.registry.url`, and `tools.graph.url` with `auth`. |
| `compose`, `cluster` | Without a URL, `saf up` runs `registry-db` and `graph-db` on a `data` network that is internal (no internet) and that only the gateways join. Agents, executors and sandboxes cannot reach them. They run as the SAF service user with no capabilities and no published ports. Passwords are generated on the first `saf up` and kept with the data in `.saf/data`, which `saf down` leaves alone; delete `.saf/data` to start afresh. With a URL, the gateway uses your database. |
| Kubernetes (`saf k8s`) | Your databases: set the URLs. They go into the `saf-gateway` Secret. |

## Tests

- `tests/test_registry_graph.py` runs the registry and the graph against real Postgres (pgvector) and Neo4j containers: search and save, namespaces, refusing unapproved saves through the gateway, lookups and searches, ways to write or call procedures through `graph_query`, queries with huge results, inventory validation, and the files `saf up` writes.
- `tests/test_data_stack.py` brings up a stack with both databases, loads the graph with `saf graph load`, calls the tools from the agent container, checks that only the gateway is on the data network, and checks that the data survives `saf down`.
