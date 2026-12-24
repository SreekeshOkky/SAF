---
kind: decision
summary: "The agent can read the infrastructure graph but not change it."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "docs/registry-and-graph.md"
  - "src/saf/gateway/graph.py"
---

**Choice:** the agent cannot write to the infrastructure graph, and raw Cypher is off by default. An operator loads the graph from a file in one transaction.

**Why:** answers rest on the graph, so a wrong or planted edge would spread. Neo4j Community has no read-only users, so SAF needs checks of its own: a keyword filter, Neo4j's plan for the statement, and a read transaction. Raw queries also run in a separate process with a memory limit, because one value can be of any size.

**Cost:** keeping the inventory current is the operator's job.

See [[gateway-graph]] and [[gateway-graph-worker]].
