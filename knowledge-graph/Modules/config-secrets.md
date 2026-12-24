---
kind: module
summary: "Secret references, and the check for literal secrets."
tags:
  - "saf/config"
source:
  - "src/saf/config/secrets.py"
depends_on: []
tested_by:
  - "[[test_docs]]"
---

A secret in the config is `{env: NAME}` or `{file: PATH}`, never a value. `find_literal_secrets` refuses a string under any key that ends in a word such as `token` or `password`, wherever it is in the file. It goes by key name, so a secret under an innocent-looking key is not caught. References are resolved on use, which lets a process load the config without being able to read the secrets.
