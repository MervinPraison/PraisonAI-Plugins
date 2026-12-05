import asyncio
import importlib.util
import os
import shlex
import threading
import time
from contextlib import suppress
from pathlib import PurePosixPath
from uuid import uuid4

from praisonaiagents.sandbox import SandboxConfig, SandboxResult, SandboxStatus


# Keep large programs below Linux's per-argument size limit.
_MAX_INLINE_BYTES = 100_000
_UPLOADED_PYTHON = (
    'import sys; exec(compile(open(sys.argv.pop(), encoding="utf-8").read(), "<string>", "exec"))'
)


class BoxdSandbox:
    """Runs code in a boxd machine (an Ubuntu VM). start() creates it, stop() deletes it. Needs praisonai-plugins[boxd]."""

    def __init__(self, config: SandboxConfig | None = None, api_key: str | None = None):
        self.config = config or SandboxConfig(sandbox_type="boxd")
        self._api_key = api_key or os.environ.get("BOXD_API_KEY", "")
        self._region = os.environ.get("BOXD_REGION") or None
        self.machine_id: str | None = None
        self._active: tuple[str, bool] | None = None
        self._client = None
        self._lock = threading.Lock()
        self._callers_lock = threading.Lock()
        self._users = 0
        self._used = False

    @property
    def is_available(self) -> bool:
        return bool(self._api_key.strip()) and importlib.util.find_spec("boxd") is not None

    @property
    def sandbox_type(self) -> str:
        return "boxd"

    def _start(self) -> None:
        with self._lock:
            if self._active is not None:
                return
            if self.machine_id is not None:
                self._delete_locked()
            if not self.is_available:
                raise RuntimeError("boxd needs BOXD_API_KEY and: pip install praisonai-plugins[boxd]")
            if self._client is None:
                options = {"region": self._region} if self._region else {}
                self._client = importlib.import_module("boxd").Boxd(api_key=self._api_key, **options)
            network = self.config.resource_limits.network_enabled
            machine = self._client.machines.create(
                f"praisonai-{os.urandom(4).hex()}", org=os.environ.get("BOXD_ORG"),
                spec={"isolated": True, "egress": [] if network else ["none"]},
                delete_after=86400)  # boxd deletes the machine after a day if stop() never runs
            self.machine_id = machine.id
            with self._callers_lock:
                self._used = False
            try:
                self._client.machines.wait_until_ready(machine.id)
            except BaseException:
                # Keep the ID if the deletion fails so cleanup or start can retry it.
                with suppress(Exception):
                    self._delete_locked()
                raise
            self._active = (machine.id, network)

    def _delete_locked(self) -> None:
        self._active = None
        try:
            self._client.machines.delete(self.machine_id)
        except Exception as exc:
            not_found = getattr(importlib.import_module("boxd"), "NotFoundError", ())
            if not isinstance(exc, not_found):
                raise
        self.machine_id = None

    def _stop(self, leaving: bool = False) -> None:
        with self._lock:
            with self._callers_lock:
                shared = self._users or self._used
            if self.machine_id is not None and not (leaving and shared):
                self._delete_locked()

    async def start(self) -> None:
        with self._callers_lock:
            self._users += 1
        task = asyncio.create_task(asyncio.to_thread(self._start))
        try:
            await asyncio.shield(task)
        except BaseException:
            # A second cancellation must still allow the worker to clean up.
            await asyncio.shield(asyncio.create_task(self._leave(task)))
            raise
        with self._callers_lock:
            self._users -= 1
            self._used = True

    async def _leave(self, task) -> None:
        with suppress(Exception):
            await task
        with self._callers_lock:
            self._users -= 1
        # A failed deletion keeps its ID for a later retry.
        with suppress(Exception):
            await asyncio.to_thread(self._stop, True)

    async def stop(self) -> None:
        try:
            await asyncio.to_thread(self._stop)
        except RuntimeError as exc:  # no worker threads are left during interpreter shutdown
            if "interpreter shutdown" not in str(exc):
                raise
            self._stop()

    cleanup = stop  # SandboxManager calls stop() and then cleanup()

    async def execute(self, code, language="python", limits=None, env=None, working_dir=None) -> SandboxResult:
        python = language.lower() in ("python", "python3")
        if not python and language.lower() not in ("bash", "sh", "shell"):
            return SandboxResult(status=SandboxStatus.FAILED, error=f"boxd runs python or bash, not {language!r}")
        command = f"python3 -c {shlex.quote(code)}" if python else code
        return await self._run(command, limits, env, working_dir, source=code, python=python)

    async def run_command(self, command, limits=None, env=None, working_dir=None) -> SandboxResult:
        command = command if isinstance(command, str) else shlex.join(command)
        return await self._run(command, limits, env, working_dir, source=command)

    async def _run(self, command, limits, env, working_dir, *, source, python=False) -> SandboxResult:
        limits = limits or self.config.resource_limits
        if not limits.network_enabled and self.config.resource_limits.network_enabled:
            return SandboxResult(status=SandboxStatus.FAILED, error="this sandbox was created with network access")
        env = {**self.config.env, **(env or {})} or None
        await self.start()
        active = self._active
        if active is None:
            return SandboxResult(status=SandboxStatus.FAILED, error="boxd sandbox is not running")
        machine_id, network = active
        if not limits.network_enabled and network:
            return SandboxResult(status=SandboxStatus.FAILED, error="this sandbox was created with network access")
        started_at = time.monotonic()
        path = None
        try:
            if len(command.encode("utf-8")) > _MAX_INLINE_BYTES:
                path = f"/tmp/praisonai-{uuid4().hex}"
                await asyncio.to_thread(self._client.machines.files.upload, machine_id, path, source)
                argv = ["python3", "-c", _UPLOADED_PYTHON, path] if python else ["bash", path]
                command = shlex.join(argv)
            done = await asyncio.to_thread(
                self._client.machines.exec, machine_id, ["bash", "-c", command],
                env=env, cwd=working_dir, timeout=limits.timeout_seconds)
            result = SandboxResult(exit_code=done.exit_code, stdout=done.stdout or "", stderr=done.stderr or "")
            result.status = SandboxStatus.COMPLETED if done.exit_code == 0 else SandboxStatus.FAILED
        except Exception as exc:  # noqa: BLE001
            timed_out = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
            result = SandboxResult(status=SandboxStatus.TIMEOUT if timed_out else SandboxStatus.FAILED, error=str(exc))
        finally:
            if path is not None:
                with suppress(Exception):
                    await asyncio.to_thread(self._client.machines.files.delete, machine_id, path)
        result.duration_seconds = time.monotonic() - started_at
        return result

    async def execute_file(self, file_path, args=None, limits=None, env=None) -> SandboxResult:
        """Execute a file already present in the sandbox."""
        interpreter = "bash" if PurePosixPath(file_path).suffix in {".sh", ".bash"} else "python3"
        return await self.run_command([interpreter, "--", file_path, *(args or [])], limits=limits, env=env)

    async def write_file(self, path: str, content: str | bytes) -> bool:
        await self.start()
        try:
            await asyncio.to_thread(self._client.machines.files.upload, self.machine_id, path, content)
        except Exception:
            return False
        return True

    async def read_file(self, path: str) -> str | bytes | None:
        await self.start()
        try:
            data = await asyncio.to_thread(self._client.machines.files.download, self.machine_id, path)
        except Exception:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data

    async def list_files(self, path: str = "/") -> list[str]:
        await self.start()
        try:
            listing = await asyncio.to_thread(self._client.machines.files.list_dir, self.machine_id, path)
        except Exception:
            return []
        return [str(PurePosixPath(path) / item.name) for item in listing.entries if not item.is_dir]

    def get_status(self) -> dict:
        return {"available": self.is_available, "type": self.sandbox_type, "running": self._active is not None,
                "machine_id": self.machine_id}

    async def reset(self) -> None:
        await self.stop()
        await self.start()
