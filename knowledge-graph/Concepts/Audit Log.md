---
kind: concept
summary: "What is recorded, and by whom."
tags:
  - "saf/concept"
source:
  - "src/saf/audit.py"
---

The gateway, executor and Docker proxy each append JSON lines to their own file through [[audit]]: model calls, tool calls, denied requests, approvals, egress attempts, Docker calls and finished jobs. Keys are never written, and code and arguments appear as hashes. In a stack each service can write only its own folder, so a compromised executor cannot edit the gateway's record.

The files rotate, so the record is not kept for ever. When a log would pass `gateway.audit.max_bytes` (50 MiB) a new file starts, and only `gateway.audit.keep` (10) full files stay; the oldest is deleted. Raise these, or copy the files elsewhere, for a longer record. With `sink: stdout` SAF writes no files and rotates nothing.
