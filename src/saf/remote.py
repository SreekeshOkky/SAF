"""Talk to a running ``compose`` stack through the gateway's client API."""

from __future__ import annotations

import sys
from typing import Any
from urllib.parse import quote

import httpx

from .approve import ask
from .config.models import SAFConfig
from .outputs import OutputStore


class StackClient:
    def __init__(self, config: SAFConfig, timeout: float = 900.0):
        host = config.gateway.bind
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        token = config.gateway.client_token.resolve() if config.gateway.client_token else None
        if token is None and config.profile == "cluster":
            # `saf up` generates the cluster's client token when the config has none.
            generated = config.base_dir / ".saf" / "secrets" / "saf_client_token"
            if generated.exists():
                token = generated.read_text().strip()
        headers = {"authorization": f"Bearer {token}"} if token else {}
        self.outputs = OutputStore.of(config)
        self.url = f"http://{host}:{config.gateway.port}"
        self.http = httpx.Client(base_url=self.url, headers=headers, timeout=timeout)

    def _json(self, response: httpx.Response, session: str = "") -> Any:
        try:
            data = response.json()
        except ValueError:
            data = {"error": response.text}
        if response.status_code >= 400:
            if session and isinstance(data, dict):
                self.show_files(session, data)
            raise RuntimeError(data.get("error", data) if isinstance(data, dict) else data)
        return data

    def new_session(self) -> str:
        return self._json(self.http.post("/v1/sessions"))["session_id"]

    def send(self, session: str, prompt: str) -> Any:
        return self._json(
            self.http.post(f"/v1/sessions/{session}/messages", json={"prompt": prompt}),
            session,
        )

    def approve(self, session: str, decisions: dict[str, bool]) -> Any:
        return self._json(
            self.http.post(f"/v1/sessions/{session}/approvals", json={"decisions": decisions}),
            session,
        )

    def turn(self, session: str, prompt: str) -> Any:
        """Send a prompt; ask the person about any tool calls that wait for approval."""
        reply = self.send(session, prompt)
        self.show_files(session, reply)
        while reply.get("status") == "needs_approval":
            reply = self.approve(session, ask(reply["approvals"]))
            self.show_files(session, reply)
        return reply

    def show_files(self, session: str, reply: Any) -> None:
        """Say where each new file is: on this machine if the stack runs here, else its URL."""
        for f in reply.get("files") or []:
            local = self.outputs.root / session / f["path"] if self.outputs else None
            url = f"{self.url}/v1/sessions/{session}/files/{quote(f['path'])}"
            print(f"file: {local if local and local.exists() else url}", file=sys.stderr)

    def end(self, session: str) -> None:
        try:
            self.http.delete(f"/v1/sessions/{session}")
        except httpx.HTTPError:
            pass


def run_once(config: SAFConfig, prompt: str) -> int:
    client = StackClient(config)
    try:
        session = client.new_session()
    except (httpx.HTTPError, RuntimeError) as e:
        print(f"error: {e} (is the stack up? run `saf up`)", file=sys.stderr)
        return 1
    try:
        reply = client.turn(session, prompt)
    except (httpx.HTTPError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        client.end(session)
    print(reply["output"])
    return 0


def chat(config: SAFConfig) -> int:
    client = StackClient(config)
    try:
        session = client.new_session()
    except (httpx.HTTPError, RuntimeError) as e:
        print(
            f"error: cannot reach {client.url}: {e} (is the stack up? run `saf up`)",
            file=sys.stderr,
        )
        return 1
    print(
        f"SAF chat with {config.model_name} via {client.url}. Type /exit to leave.", file=sys.stderr
    )
    try:
        while True:
            try:
                prompt = input("you> ").strip()
            except (EOFError, KeyboardInterrupt):
                print(file=sys.stderr)
                return 0
            if not prompt:
                continue
            if prompt in ("/exit", "/quit"):
                return 0
            try:
                print(f"agent> {client.turn(session, prompt)['output']}")
            except (httpx.HTTPError, RuntimeError) as e:
                print(f"error: {e}", file=sys.stderr)
    finally:
        client.end(session)
