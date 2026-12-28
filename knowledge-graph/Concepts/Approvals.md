---
kind: concept
summary: "How a tool call waits for a person, and where that is enforced."
tags:
  - "saf/concept"
source:
  - "src/saf/agent/turns.py"
  - "src/saf/gateway/tools.py"
---

Tools that match `approvals.ask` pause the turn until a person answers. By default these are the GitHub writes and `registry_save`.

1. The run ends with the pending calls ([[agent-turns]]).
2. The gateway records exactly what the client was shown ([[gateway-client]], or [[cluster-client]] with [[cluster-store]]).
3. The person decides, at the terminal ([[approve]]) or over the client API.
4. When the agent then makes the call, the gateway lets it through once if the session, call id and arguments all match ([[Approvals Cover One Exact Call]]).

If nobody answers within `approvals.timeout`, the calls can no longer be approved, and the next prompt drops the paused turn. Sessions are kept an hour longer than that (`session_idle` in [[config-models]]); with equal times the session would be gone before the person could use it.

Where it is enforced depends on the profile. In `local`, only in the agent process. In `compose`, in the gateway for gateway tools, while `run_python` is still checked in the agent process. In `cluster`, in the gateway for both.
