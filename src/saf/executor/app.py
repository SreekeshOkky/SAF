"""The executor: the only SAF process allowed to start sandboxes.

The agent sends a job (code plus a session id). The executor stages the code
and the configured inputs into a fresh temporary directory, runs one sandbox,
returns capped output, and deletes everything it staged.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..audit import AuditLog
from ..config.models import SAFConfig
from ..outputs import OutputStore
from ..sandbox import RunResult, SandboxBackend, StagedMount, make_backend, stage_mount
from ..sandbox.files import FileChannel, cap_notes

MAX_CODE_BYTES = 256 * 1024


class Job(BaseModel):
    code: str = Field(max_length=MAX_CODE_BYTES)
    session_id: str | None = None
    job_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])


def _make_readable(root: Path) -> None:
    """Sandboxes run as an unprivileged user; staged files must be world-readable."""
    for dirpath, _dirnames, filenames in os.walk(root):
        os.chmod(dirpath, 0o755)
        for name in filenames:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                os.chmod(path, 0o444)


class Executor:
    def __init__(
        self,
        config: SAFConfig,
        backend: SandboxBackend | None = None,
        concurrency: int = 4,
        docker_socket: str | None = None,
        jobs_dir: str | None = None,
    ):
        if config.sandbox is None:
            raise ValueError("the executor needs a `sandbox:` block in the config")
        self.config = config
        self.sandbox = config.sandbox
        self.backend = backend or make_backend(
            config.sandbox, profile=config.profile, docker_socket=docker_socket
        )
        # In the compose profile jobs must live in a host folder that Docker can bind.
        self.jobs_dir = jobs_dir
        self.audit = AuditLog(config.gateway.audit, "executor", base=config.base_dir)
        self.outputs = OutputStore.of(config)
        self._slots = asyncio.Semaphore(concurrency)
        self._keeping = asyncio.Lock()  # files are decoded for one run at a time, for memory

    async def prepare(self) -> None:
        await self.backend.prepare()
        self.audit.write("executor.start", **self.backend.describe())

    async def run(self, job: Job) -> dict[str, object]:
        async with self._slots:
            work = Path(tempfile.mkdtemp(prefix="saf-job-", dir=self.jobs_dir))
            try:
                script_dir = work / "sandbox"
                script_dir.mkdir()
                (script_dir / "main.py").write_text(job.code)
                channel = FileChannel(self.sandbox) if self.outputs else None
                if channel is not None:
                    channel.write_to(script_dir)
                staging = work / "inputs"
                staging.mkdir()
                mounts = [
                    StagedMount(
                        host_path=stage_mount(
                            self.config.resolve_path(m.src), staging, i, self.sandbox.scrub
                        ),
                        dst=m.dst,
                    )
                    for i, m in enumerate(self.sandbox.mounts)
                ]
                _make_readable(work)
                result = await self.backend.run(script_dir, mounts, channel)
                kept: dict[str, object] = {}
                if self.outputs is not None and channel is not None:
                    async with self._keeping:
                        kept = await asyncio.to_thread(
                            self._keep, channel, result, self.outputs, job.session_id
                        )
            except Exception as e:
                self.audit.write(
                    "job.failed",
                    job_id=job.job_id,
                    session_id=job.session_id,
                    code_sha256=hashlib.sha256(job.code.encode()).hexdigest(),
                    error=f"{type(e).__name__}: {e}"[:500],
                )
                raise
            finally:
                shutil.rmtree(work, ignore_errors=True)

        self.audit.write(
            "job.finished",
            job_id=job.job_id,
            session_id=job.session_id,
            code_sha256=hashlib.sha256(job.code.encode()).hexdigest(),
            code_bytes=len(job.code.encode()),
            exit_code=result.exit_code,
            timed_out=result.timed_out,
            stdout_bytes=len(result.stdout),
            stderr_bytes=len(result.stderr),
            ms=result.duration_ms,
            **({"files": kept["files"]} if kept else {}),
        )
        return {"job_id": job.job_id, **result.to_dict(), **kept}

    @staticmethod
    def _keep(
        channel: FileChannel, result: RunResult, outputs: OutputStore, session: str | None
    ) -> dict[str, object]:
        extra, result.extra = result.extra, b""
        found, notes = channel.read(extra)
        del extra
        saved, more = outputs.save(session, found)
        return {"files": saved, "file_notes": cap_notes(notes + more)}


def create_app(config: SAFConfig, executor: Executor | None = None) -> FastAPI:
    executor = executor or Executor(config)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await executor.prepare()
        yield

    app = FastAPI(
        title="SAF executor", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.executor = executor

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, **executor.backend.describe()}

    @app.post("/jobs")
    async def run_job(job: Job):
        try:
            return await executor.run(job)
        except ValueError as e:  # a missing mount, or one that looks like a credential file
            return JSONResponse({"error": str(e)}, 400)
        except OSError as e:  # staging a mount failed (permissions, disk full, ...)
            return JSONResponse({"error": f"could not stage the sandbox inputs: {e}"}, 400)
        except Exception as e:  # Docker refused, is down, or the sandbox can't start
            # The details can hold host names and paths, so they go to the audit log only.
            return JSONResponse(
                {
                    "error": f"the sandbox could not start ({type(e).__name__}); "
                    "the executor's audit log has the reason"
                },
                503,
            )

    return app
