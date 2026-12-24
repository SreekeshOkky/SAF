---
kind: module
summary: "The Neo4j infrastructure graph: read-only tools for the agent, and the loader."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/graph.py"
depends_on:
  - "[[config-models]]"
  - "[[gateway-github]]"
tested_by:
  - "[[test_registry_graph]]"
---

`graph_lookup` and `graph_search` use fixed queries. `graph_query` is off by default and passes a keyword filter, a check of Neo4j's own plan, and a read transaction; [[Graph Is Read-Only]] explains why there are several layers. The regular expressions handle strings, comments and property names in a particular order, so change them only together with the bypass cases in [[test_registry_graph]].

`graph_query` runs in a separate process, [[gateway-graph-worker]], started by module name, so the generated links show only the opposite direction. `load` is the operator's side: one transaction, with types checked as identifiers because they are written into the Cypher text.
