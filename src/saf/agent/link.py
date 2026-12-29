"""How the agent reaches the gateway (and, outside the cluster profile, the executor).

``local`` and ``compose`` use Unix sockets. In the ``cluster`` profile nodes talk
over an internal network, and every request carries the node token.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import httpx
import httpx2

NODE_TOKEN_HEADER = "x-saf-node-token"


@dataclass(frozen=True)
class Link:
    socket: Path | None = None
    url: str = "http://saf-gateway"
    token: str | None = field(default=None, repr=False)

    @property
    def headers(self) -> dict[str, str]:
        return {NODE_TOKEN_HEADER: self.token} if self.token else {}

    def sync_transport(self) -> httpx.HTTPTransport:
        return httpx.HTTPTransport(uds=str(self.socket) if self.socket is not None else None)

    def httpx_transport(self) -> httpx.AsyncHTTPTransport:
        if self.socket is not None:
            return httpx.AsyncHTTPTransport(uds=str(self.socket))
        return httpx.AsyncHTTPTransport()

    def httpx2_transport(self) -> httpx2.AsyncHTTPTransport:
        if self.socket is not None:
            return httpx2.AsyncHTTPTransport(uds=str(self.socket))
        return httpx2.AsyncHTTPTransport()

    def client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.httpx_transport(),
            base_url=self.url,
            headers=self.headers,
            timeout=httpx.Timeout(timeout, connect=10.0),
        )


def as_link(target: Path | Link | None, host: str = "http://saf-gateway") -> Link | None:
    if target is None or isinstance(target, Link):
        return target
    return Link(socket=Path(target), url=host)
