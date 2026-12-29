---
kind: module
summary: "Drives `docker compose` for up, down, logs and status."
tags:
  - "saf/deploy"
source:
  - "src/saf/deploy/runner.py"
depends_on:
  - "[[config-models]]"
  - "[[deploy-compose]]"
tested_by: []
---

Runs Compose on the files that [[deploy-compose]] wrote to `.saf/`. The image is built once, on the service that carries the build section, without a build record (`BUILDX_NO_DEFAULT_ATTESTATIONS`): the record holds a time, so an unchanged image would get a new id and some Compose versions would replace every service. `saf down`, `logs` and `status` need `.saf/compose.yaml` from an earlier `saf up`.
