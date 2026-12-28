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
  - "[[test_packages]]"
---

Allows only the calls a sandbox run needs, and only containers that match the definition in [[sandbox-spec]] with limits no looser than the config's. Any key SAF does not use is refused, even with an empty value, for two reasons. Docker ignores the case of JSON keys and the last one wins, so `"user": ""` would undo the checked `User`. And an empty `MaskedPaths` or `ReadonlyPaths` removes Docker's own protection.

The `/tmp` options must equal the spec's string, because Docker lets a later option win and `noexec,exec` means `exec`. Binds may land only on `/sandbox` and the configured mount paths, and never on a system folder however it is spelled.

With `sandbox.packages` the only allowed image is the local `saf-sandbox:<hash>`, and pulling is refused: a public registry could hold someone else's image under that name.

`attach` may only stream output, never open stdin.

Containers can be used only if this proxy created them. That list is in memory, so after a restart the proxy no longer lets the executor touch older containers.
