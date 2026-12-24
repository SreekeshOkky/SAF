---
kind: module
summary: "Decides which Docker calls and container settings are allowed."
tags:
  - "saf/dockerproxy"
source:
  - "src/saf/dockerproxy/policy.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-engine]]"
  - "[[sandbox-spec]]"
tested_by:
  - "[[test_compose]]"
---

Allows only the calls a sandbox run needs, and only containers that match the definition in [[sandbox-spec]] with limits no looser than the config's. Unknown settings are refused unless empty, so a Docker option SAF has not heard of is not let through. `MaskedPaths` and `ReadonlyPaths` must be absent altogether, because an empty list there removes Docker's protection.

Containers can be used only if this proxy created them. That list is in memory, so after a restart the proxy no longer lets the executor touch older containers.
