---
kind: concept
summary: "What is recorded, and by whom."
tags:
  - "saf/concept"
source:
  - "src/saf/audit.py"
---

The gateway, executor and Docker proxy each append JSON lines to their own file through [[audit]]: model calls, tool calls, denied requests, approvals, egress attempts, Docker calls and finished jobs. Keys are never written, and code and arguments appear as hashes. In a stack each service can write only its own folder, so a compromised executor cannot edit the gateway's record.
