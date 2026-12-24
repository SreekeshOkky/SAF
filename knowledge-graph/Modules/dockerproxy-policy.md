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

Allows only the calls a sandbox run needs, and only containers that match the definition in [[sandbox-spec]] with limits no looser than the config's. Any key SAF does not use is refused, even with an empty value, for two reasons. Docker ignores the case of JSON keys and the last one wins, so `"user": ""` would undo the checked `User`. And an empty `MaskedPaths` or `ReadonlyPaths` removes Docker's own protection.

Containers can be used only if this proxy created them. That list is in memory, so after a restart the proxy no longer lets the executor touch older containers.
