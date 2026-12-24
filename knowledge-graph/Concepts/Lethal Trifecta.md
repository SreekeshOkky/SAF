---
kind: concept
summary: "The risky combination of tools SAF warns about."
tags:
  - "saf/concept"
source:
  - "src/saf/config/trifecta.py"
  - "SECURITY.md"
---

An agent that can read private data, reads content others wrote, and can send data out can be steered by that content into leaking the data. [[config-trifecta]] looks for all three in the config, and the loader prints a warning each time the config is loaded.

It is a warning and not an error because SAF cannot know which data is private. MCP servers count as all three until `trust` says otherwise. Requiring approval for the outbound tools clears it.
