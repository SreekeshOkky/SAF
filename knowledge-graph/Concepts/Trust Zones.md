---
kind: concept
summary: "Which process holds what, and what it never holds."
tags:
  - "saf/concept"
source:
  - "README.md"
  - "SECURITY.md"
---

SAF assumes that the agent, and any code it writes, may act against you. The powers an agent process would normally hold are therefore split between processes.

| Zone | Holds | Never holds | Code |
| --- | --- | --- | --- |
| Gateway | API keys, the internet route, tool credentials | Docker access | [[gateway-app]] |
| Agent | Prompt, history, tool schemas | Keys, Docker access | [[agent-builder]] |
| Executor | The right to ask for sandboxes | Keys, model access | [[executor-app]] |
| Docker proxy (stacks only) | The Docker socket | A network | [[dockerproxy-app]] |
| Sandbox | One script and read-only inputs | Network, writable root, your environment | [[sandbox-spec]] |

How firmly the zones are separated depends on the profile; see [[Deployment Profiles]].
