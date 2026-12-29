---
kind: module
summary: "Resolves the names in `agent.capabilities`, including the harness package's."
tags:
  - "saf/agent"
source:
  - "src/saf/agent/capabilities.py"
depends_on: []
tested_by:
  - "[[test_capabilities]]"
---

Pydantic AI knows only its own capabilities by name. This module offers it the ones in `pydantic-ai-harness` and any that installed packages publish as entry points. Harness names point at their targets as text, because importing every one would fail on extras that are not installed. Only names are checked: a wrong option, such as one that harness 1.0 removed, passes `saf validate` and fails when the agent is built. `docs/config.md` lists the removed ones.

`check` tells an unknown name from a missing package, which [[config-loader]] reports differently. A name Pydantic AI already uses keeps its meaning.

Pydantic AI accepts a capability as a name, `{Name: arguments}` or `{name, arguments}`, and `PrefixTools` holds another one inside. `specs_in` reads all of these with Pydantic AI's own parser.

Capabilities run in the agent process, not in the sandbox, and `approvals.ask` does not cover them. `on_host` lists those that give the model the machine itself: a local workspace, or `Shell`, `FileSystem`, `Coder` or `Freehand` with a `working_dir`. A new capability that makes its own local workspace must be added there.
