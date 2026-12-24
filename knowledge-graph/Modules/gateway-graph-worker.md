---
kind: module
summary: "Runs one graph_query in a process with a memory limit."
tags:
  - "saf/gateway"
source:
  - "src/saf/gateway/graph_worker.py"
depends_on:
  - "[[config-models]]"
  - "[[gateway-github]]"
  - "[[gateway-graph]]"
tested_by: []
---

The Neo4j driver reads a whole value into memory before a row cap can apply, so a query returning one huge value could take the gateway down. Here it only fails the query. [[gateway-graph]] starts it and sends the credentials over stdin, because arguments and environment are visible in `/proc`. macOS does not enforce the memory limit.
