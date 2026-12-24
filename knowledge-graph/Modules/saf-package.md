---
kind: module
summary: "The top-level package; holds only the version."
tags:
  - "saf/core"
source:
  - "src/saf/__init__.py"
depends_on: []
tested_by: []
---

Holds `__version__`. When SAF runs from an installed wheel instead of a checkout, [[deploy-compose]] pins the image it builds to this version on PyPI, so it must match the version in `pyproject.toml`.
