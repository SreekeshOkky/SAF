---
kind: module
summary: "Builds the sandbox image for sandbox.packages."
tags:
  - "saf/sandbox"
source:
  - "src/saf/sandbox/image.py"
depends_on:
  - "[[config-models]]"
  - "[[sandbox-docker]]"
tested_by:
  - "[[test_packages]]"
---

Installs `sandbox.packages` on top of `sandbox.image` with `docker build`. It is called by `saf up` ([[cli]]) and by the local profile's start ([[runtime]]), so it runs with the person's Docker access. The executor never builds: in the stacks it could not, because [[dockerproxy-policy]] refuses it.

The image name is a hash of the image and packages (`run_image` in [[config-models]]), so the CLI, executor and Docker proxy agree on it without passing it around. It says nothing about versions: an unpinned package keeps the version it got when the image was built.

pip installs wheels only, because a source package runs its own code while it is built, on a network and outside a sandbox.
