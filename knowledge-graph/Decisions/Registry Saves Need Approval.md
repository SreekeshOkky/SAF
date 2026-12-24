---
kind: decision
summary: "A person reviews each script before later sessions can find it."
tags:
  - "saf/decision"
source:
  - "docs/index.html"
  - "docs/registry-and-graph.md"
  - "src/saf/config/models.py"
---

**Choice:** the agent proposes a script and a person approves it, instead of saving every script that worked.

**Why:** later sessions read saved scripts and may trust them. Without a review, one poisoned page could plant code for all of them.

**Cost:** someone has to look at each save. Removing `registry_save` from `approvals.ask` makes the [[Lethal Trifecta]] check count the registry as content others wrote.

See [[gateway-registry]].
