---
kind: test
summary: "A stand-in for the Anthropic Messages API."
tags:
  - "saf/test"
source:
  - "tests/fake_anthropic.py"
tests: []
---

Plays the model in end-to-end and stack tests. A prompt that starts with `RUN:` makes it call `run_python` with the rest of the prompt, which is how the escape tests get their code into a real sandbox. It records request headers, so a test can check which key reached the provider.
