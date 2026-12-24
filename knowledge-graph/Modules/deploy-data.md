---
kind: module
summary: "Adds Postgres and Neo4j to a stack when the config gives no URL."
tags:
  - "saf/deploy"
source:
  - "src/saf/deploy/data.py"
depends_on:
  - "[[config-models]]"
  - "[[deploy-compose]]"
tested_by: []
---

Runs the databases for the registry and the graph on an internal network that only the gateways join. Their passwords are kept with the data in `.saf/data` and not in `.saf/secrets`, because a database keeps the password it was created with and `saf down` deletes the secrets folder. They are hex, because Neo4j's image passes its password as a command argument and could not start with one that begins with `-`.

The Postgres password itself goes only to the database container (`DB_ONLY`); the gateway gets a full URL.
