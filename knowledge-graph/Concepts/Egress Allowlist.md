---
kind: concept
summary: "The only way agent-side tools reach the web."
tags:
  - "saf/concept"
source:
  - "src/saf/gateway/egress.py"
---

Agent-side tools such as a web fetch reach only the hosts in `gateway.egress.allow`, through a CONNECT proxy in the gateway ([[gateway-egress]]). In `compose` the traffic goes from a local relay in [[agent-server]] over a Unix socket; in `cluster` it goes over TCP with the node token. In `local` the list has no effect, and the config loader warns about that.

Private, loopback and metadata addresses are refused unless `allow_private` is set. TLS is not inspected, so domain fronting can get around the list, and an allowed host can receive anything the agent sends. Sandboxes never get a network at all.
