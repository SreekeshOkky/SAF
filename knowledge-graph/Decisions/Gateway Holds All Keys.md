---
kind: decision
summary: "Only the gateway holds keys."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "src/saf/gateway/app.py"
---

**Choice:** only the gateway holds keys, instead of putting them in the agent's environment or using a hosted gateway service.

**Why:** a prompt cannot leak a key the agent never has. A single holder also gives one place for budgets, logs and revocation, and keys go straight to the provider with no third party in between.

**Cost:** each model call takes one more hop, and the gateway becomes the part to protect most.

See [[Key Injection]] and [[gateway-app]].
