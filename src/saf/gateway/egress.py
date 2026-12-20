"""Egress for agent-side tools: an allowlisting HTTPS CONNECT proxy.

In the ``compose`` profile the agent container has no network. Its HTTP
clients use ``HTTPS_PROXY=http://127.0.0.1:3128``; a relay in the agent
process carries those bytes over a Unix socket to this proxy in the gateway.

The proxy accepts only ``CONNECT host:port`` to allowlisted hosts and ports,
resolves the name itself, refuses private and loopback addresses unless the
config allows them, connects to the address it checked (so DNS cannot change
between the check and the connection), and logs every attempt.

It does not inspect TLS. Within an allowed host, the agent can send whatever
that host accepts, so allow only what the agent needs.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import socket
import time
from pathlib import Path

from ..audit import AuditLog
from ..config.models import EgressConfig

_MAX_HEAD = 8192


def host_allowed(host: str, allow: list[str]) -> bool:
    host = host.lower().rstrip(".")
    for pattern in allow:
        if pattern.startswith("*."):
            if host.endswith(pattern[1:]) and host != pattern[2:]:
                return True
        elif host == pattern:
            return True
    return False


def address_is_public(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, counter: list[int]):
    try:
        while data := await reader.read(65536):
            counter[0] += len(data)
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


class EgressProxy:
    def __init__(self, config: EgressConfig, audit: AuditLog, token: str | None = None):
        """With ``token`` (cluster profile, TCP), clients must send
        ``Proxy-Authorization: Basic base64("saf:<token>")``."""
        self.config = config
        self.audit = audit
        self.token = token

    async def _resolve(self, host: str, port: int) -> tuple[str | None, str]:
        """An address to connect to, or ``None`` and why the host must not be reached."""
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except socket.gaierror:
            infos = []
        addrs = [info[4][0] for info in infos]
        if not addrs:
            return None, "host does not resolve"
        if not self.config.allow_private and not all(address_is_public(a) for a in addrs):
            return None, "host resolves to a private address"
        return addrs[0], ""

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        started = time.monotonic()
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            writer.close()
            return
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = line.split(" ")

        async def refuse(status: str, reason: str, host: str = "", port: int = 0) -> None:
            self.audit.write("egress.denied", host=host, port=port, reason=reason)
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
            )
            await writer.drain()
            writer.close()

        if self.token is not None:
            wanted = "Basic " + base64.b64encode(f"saf:{self.token}".encode()).decode()
            sent = ""
            for header in head.split(b"\r\n")[1:]:
                name, _, value = header.decode("latin-1").partition(":")
                if name.strip().lower() == "proxy-authorization":
                    sent = value.strip()
            if not hmac.compare_digest(sent.encode(), wanted.encode()):
                await refuse("407 Proxy Authentication Required", "missing or wrong node token")
                return
        if len(parts) != 3 or parts[0] != "CONNECT":
            await refuse("405 Method Not Allowed", "only CONNECT (HTTPS) is allowed")
            return
        host, _, port_text = parts[1].rpartition(":")
        host = host.strip("[]")
        try:
            port = int(port_text)
        except ValueError:
            await refuse("400 Bad Request", "bad target", parts[1])
            return
        if port not in self.config.ports:
            await refuse("403 Forbidden", "port not allowed", host, port)
            return
        if not host_allowed(host, self.config.allow):
            await refuse("403 Forbidden", "host not in egress.allow", host, port)
            return
        addr, why = await self._resolve(host, port)
        if addr is None:
            status = "502 Bad Gateway" if why == "host does not resolve" else "403 Forbidden"
            await refuse(status, why, host, port)
            return
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(addr, port), timeout=10
            )
        except (OSError, TimeoutError):
            await refuse("502 Bad Gateway", "connection failed", host, port)
            return

        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        sent, received = [0], [0]
        await asyncio.gather(_pipe(reader, up_writer, sent), _pipe(up_reader, writer, received))
        self.audit.write(
            "egress.connect",
            host=host,
            port=port,
            address=addr,
            bytes_out=sent[0],
            bytes_in=received[0],
            ms=round((time.monotonic() - started) * 1000),
        )

    async def serve(self, socket_path: str | Path) -> asyncio.AbstractServer:
        return await asyncio.start_unix_server(self.handle, path=str(socket_path), limit=_MAX_HEAD)

    async def serve_tcp(self, host: str, port: int) -> asyncio.AbstractServer:
        return await asyncio.start_server(self.handle, host, port, limit=_MAX_HEAD)


async def relay_tcp_to_unix(
    host: str, port: int, socket_path: str | Path
) -> asyncio.AbstractServer:
    """Run in the agent: carry local TCP proxy connections to the gateway's egress socket."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            up_reader, up_writer = await asyncio.open_unix_connection(str(socket_path))
        except OSError:
            writer.close()
            return
        await asyncio.gather(_pipe(reader, up_writer, [0]), _pipe(up_reader, writer, [0]))

    return await asyncio.start_server(handle, host, port)
