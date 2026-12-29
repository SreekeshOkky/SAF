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
tested_by:
  - "[[test_image_lock]]"
---

Runs Compose on the files that [[deploy-compose]] wrote to `.saf/`. The image is built once, on the service that carries the build section, without a build record (`BUILDX_NO_DEFAULT_ATTESTATIONS`): the record holds a time, so an unchanged image would get a new id and some Compose versions would replace every service. Before that, `up` pulls the base image, since a build alone would keep an old one for ever; without a registry it warns and goes on. `saf down`, `logs` and `status` need `.saf/compose.yaml` from an earlier `saf up`.

Known issue: Compose 2.37.0 to 5.6.1 refuse the build with "additional privileges requested" when the `build_ca` certificate is outside the folder `saf up` runs from. The ways around it are in `docs/config.md` under `compose`.
