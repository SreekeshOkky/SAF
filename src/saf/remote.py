"""Talk to a running ``compose`` stack through the gateway's client API."""

from __future__ import annotations

import sys
from typing import Any
from urllib.parse import quote

import httpx

from .approve import ask, visible
from .config.models import SAFConfig
from .display import Printer, live
from .outputs import OutputStore
from .streaming import EVENT_STREAM, EventParser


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

    def _step(
        self, session: str, action: str, body: dict[str, Any], printer: Printer | None
    ) -> Any:
        path = f"/v1/sessions/{session}/{action}"
        if printer is None:
            return self._json(self.http.post(path, json=body), session)
        with self.http.stream(
            "POST", path, json=body, headers={"accept": EVENT_STREAM}
        ) as response:
            if not response.headers.get("content-type", "").startswith(EVENT_STREAM):
                response.read()
                return self._json(response, session)
            parser = EventParser()
            try:
                for line in response.iter_lines():
                    event = parser.feed(line)
                    if event is None:
                        continue
                    kind, data = event
                    if kind == "done":
                        return data
                    if kind == "error":
                        printer.end_line()
                        self.show_files(session, data)
                        raise RuntimeError(data.get("error"))
                    printer.event(kind, data)
            finally:
                printer.end_line()
        raise RuntimeError("the connection closed in the middle of the reply")

    def send(self, session: str, prompt: str, printer: Printer | None = None) -> Any:
        return self._step(session, "messages", {"prompt": prompt}, printer)

    def approve(
        self, session: str, decisions: dict[str, bool], printer: Printer | None = None
    ) -> Any:
        return self._step(session, "approvals", {"decisions": decisions}, printer)

    def turn(self, session: str, prompt: str, printer: Printer | None = None) -> Any:
        """Send a prompt; ask the person about any tool calls that wait for approval."""
        reply = self.send(session, prompt, printer)
        self.show_files(session, reply)
        shortened = reply.get("shortened", False)
        while reply.get("status") == "needs_approval":
            reply = self.approve(session, ask(reply["approvals"]), printer)
            self.show_files(session, reply)
            shortened = shortened or reply.get("shortened", False)
        reply["shortened"] = shortened  # in any step of the turn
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


def run_once(config: SAFConfig, prompt: str, stream: bool = True) -> int:
    client = StackClient(config)
    try:
        session = client.new_session()
    except (httpx.HTTPError, RuntimeError) as e:
        print(f"error: {e} (is the stack up? run `saf up`)", file=sys.stderr)
        return 1
    try:
        printer = Printer()
        reply = client.turn(session, prompt, printer if live(stream) else None)
        printer.finish(reply)
    except (httpx.HTTPError, RuntimeError) as e:
        print(f"error: {visible(str(e))}", file=sys.stderr)
        return 1
    finally:
        client.end(session)
    return 0


def chat(config: SAFConfig, stream: bool = True) -> int:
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
                printer = Printer("agent> ")
                reply = client.turn(session, prompt, printer if live(stream) else None)
                printer.finish(reply)
            except (httpx.HTTPError, RuntimeError) as e:
                print(f"error: {visible(str(e))}", file=sys.stderr)
    finally:
        client.end(session)
