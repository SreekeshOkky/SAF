---
kind: test
summary: "The script registry and graph against real Postgres and Neo4j."
tags:
  - "saf/test"
source:
  - "tests/test_registry_graph.py"
tests:
  - "[[config-models]]"
  - "[[config-package]]"
  - "[[config-trifecta]]"
  - "[[conftest]]"
  - "[[deploy-compose]]"
  - "[[deploy-kubernetes]]"
  - "[[gateway-app]]"
  - "[[gateway-github]]"
  - "[[gateway-graph]]"
  - "[[gateway-registry]]"
  - "[[gateway-tools]]"
---

Starts throwaway database containers, or uses the ones named in `SAF_TEST_POSTGRES_URL` and `SAF_TEST_NEO4J_URL`. Its main value is the list of attempts to get a write or a procedure call past `graph_query`; add a case whenever the filter in [[gateway-graph]] changes. The checks on rendered files and on config errors need no database.
