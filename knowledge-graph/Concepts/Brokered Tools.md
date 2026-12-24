---
kind: concept
summary: "Tools with credentials run in the gateway."
tags:
  - "saf/concept"
source:
  - "src/saf/gateway/tools.py"
---

Tools that need a credential run in the gateway. The agent sees a name, a description and a result, never the token. [[gateway-tools]] collects them, [[gateway-app]] exposes them, and [[agent-gateway-tools]] presents them to the model.

- GitHub: [[gateway-github]]
- MCP servers: connected by [[gateway-tools]]
- Script registry: [[gateway-registry]]
- Infrastructure graph: [[gateway-graph]]

Adding one means giving it a definition in [[gateway-tools]] and a place in [[config-models]], deciding whether it needs approval by default, and telling [[config-trifecta]] what it can read or send.
