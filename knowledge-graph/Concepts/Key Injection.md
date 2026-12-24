---
kind: concept
summary: "How model calls get a real key the agent never sees."
tags:
  - "saf/concept"
source:
  - "src/saf/gateway/app.py"
  - "src/saf/providers.py"
---

The agent calls model providers through the gateway with a placeholder key. [[gateway-app]] removes whatever auth headers the agent sent, adds the real key and forwards the call. [[providers]] says which header each provider wants and which paths may use the key; only inference and token counting are allowed by default, because the same key often opens files, fine-tuning and account settings.

The agent's side is in [[agent-builder]]. The reasons are in [[Gateway Holds All Keys]].
