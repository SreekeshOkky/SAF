---
kind: test
summary: "The image's package lists match uv.lock."
tags:
  - "saf/test"
source:
  - "tests/test_image_lock.py"
tests:
  - "[[config-package]]"
  - "[[deploy-compose]]"
  - "[[deploy-runner]]"
---

Fails after a change to `uv.lock` until `uv run scripts/image_lock.py` is run. `.github/workflows/update-packages.yml` updates both once a week, in one pull request. The stack tests check the versions inside the built image.
