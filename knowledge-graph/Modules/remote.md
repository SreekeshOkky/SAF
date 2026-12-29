---
kind: module
summary: "Client for a running stack, behind `saf run` and `saf chat`."
tags:
  - "saf/core"
source:
  - "src/saf/remote.py"
depends_on:
  - "[[approve]]"
  - "[[config-models]]"
  - "[[display]]"
  - "[[outputs]]"
  - "[[streaming]]"
tested_by:
  - "[[test_history]]"
  - "[[test_streaming]]"
---

Talks to the gateway's client API ([[gateway-client]] or [[cluster-client]]) and asks the person about pending approvals with [[approve]]. For a cluster without a configured client token it reads the one `saf up` generated in `.saf/secrets`, so it finds it only on the machine that started the stack. It always uses the first gateway's port.
