---
kind: module
summary: "The config.yaml schema and the values derived from it."
tags:
  - "saf/config"
source:
  - "src/saf/config/models.py"
depends_on:
  - "[[config-secrets]]"
  - "[[providers]]"
tested_by:
  - "[[test_audit]]"
  - "[[test_cluster]]"
  - "[[test_compose]]"
  - "[[test_config]]"
  - "[[test_docs]]"
  - "[[test_files]]"
  - "[[test_harness]]"
  - "[[test_history]]"
  - "[[test_kubernetes]]"
  - "[[test_packages]]"
  - "[[test_registry_graph]]"
  - "[[test_sandbox]]"
  - "[[test_streaming]]"
  - "[[test_tracing]]"
---

Every block of `config.yaml` as a Pydantic model. Unknown keys are errors, so a typo cannot silently switch a protection off. The `agent:` block is the exception: it is a native Pydantic AI spec and is kept as a plain dictionary.

Many other modules depend on the derived values here, notably `needs_approval`, `key_providers`, `needs_executor`, `upstreams` and `job_wait`. `job_wait` has to stay longer than two full sandbox runs plus the takeover delay, or cluster gateways give up on jobs that would still finish ([[Job Bus]]).

Sizes are read in two ways: `parse_size` treats `256m` as 256 million bytes, while `docker_bytes` in [[sandbox-spec]] follows Docker and reads 256 MiB. Adding or renaming a key also means updating the reference in `docs/index.html`, which [[test_docs]] enforces.
