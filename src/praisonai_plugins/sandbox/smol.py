import asyncio
import importlib.util
import threading
import time
from contextlib import suppress

from praisonaiagents.sandbox import SandboxConfig, SandboxResult, SandboxStatus

_TIMEOUT_EXIT = 124  # smol's exit code for a command killed at its timeout
_SHELLS = {"bash": "bash", "sh": "sh", "shell": "sh"}


class SmolSandbox:
    """Runs code in a smol machine, a microVM on this computer. start() creates it, stop() deletes it.

    Memory and network are set from config.resource_limits when the machine is created; the limits
    passed to a call set only its timeout. Needs praisonai-plugins[smol].
    """

    def __init__(self, config: SandboxConfig | None = None):
        self.config = config or SandboxConfig(sandbox_type="smol")
        self._machine = None
        self._network = False  # the network setting the machine was created with
        self._lock = threading.Lock()
        self._starts = 0  # start() calls still waiting for the machine
        self._used = False  # a start() has returned the current machine

    def _unavailable(self) -> str | None:
        """Why no machine can run here, or None when one can."""
        from importlib.metadata import PackageNotFoundError, version

        try:  # the distribution too, since any module can be named smol
            installed = bool(version("smolmachines")) and importlib.util.find_spec("smol") is not None
        except PackageNotFoundError:
            installed = False
        if not installed:
            return "smol needs: pip install praisonai-plugins[smol]"
        from smol import local_availability

        available, _, reason = local_availability()  # e.g. Linux without /dev/kvm; boots nothing
        return None if available else f"smol cannot run on this computer: {reason}"

    @property
    def is_available(self) -> bool:
        return self._unavailable() is None

    @property
    def sandbox_type(self) -> str:
        return "smol"

    def _create(self) -> None:
        # A thread lock, so concurrent first calls create one machine even from separate event loops.
        with self._lock:
            if self._machine is not None:
                return
            if reason := self._unavailable():
                raise RuntimeError(reason)
            from smol import ConnectOptions, Machine, MachineConfig, ResourceSpec

            limits = self.config.resource_limits
            spec = ResourceSpec(memory_mb=limits.memory_mb or None, network=limits.network_enabled)
            config = MachineConfig(image=self.config.image, resources=spec)
            # Local even when SMOL_CLOUD_TOKEN is set, which would otherwise select smol cloud.
            self._machine = Machine.create(config, ConnectOptions(target="local"))
            self._network, self._used = limits.network_enabled, False

    def _delete(self, leaving: bool = False) -> None:
        with self._lock:  # so a stop() during a create deletes the machine it makes
            if self._machine is not None and not (leaving and (self._starts or self._used)):
                self._machine.delete()  # the handle is kept if this raises, so stop() can retry
                self._machine = None

    async def start(self) -> None:
        self._starts += 1
        task = asyncio.ensure_future(asyncio.to_thread(self._create))
        try:
            await asyncio.shield(task)
        except BaseException:
            # The create thread outlives a cancel: in a task a second cancel cannot stop, wait for it and
            # delete its machine unless another start() is waiting for it or has returned it.
            await asyncio.shield(asyncio.ensure_future(self._leave(task)))
            raise
        self._starts -= 1
        self._used = True

    async def _leave(self, task) -> None:
        with suppress(Exception):
            await task
        self._starts -= 1
        with suppress(Exception):
            await asyncio.to_thread(self._delete, True)

    async def stop(self) -> None:
        try:
            await asyncio.to_thread(self._delete)
        except RuntimeError as exc:  # no worker threads are left during interpreter shutdown
            if "interpreter shutdown" not in str(exc):
                raise
            self._delete()

    cleanup = stop  # SandboxManager calls stop() and then cleanup()

    async def reset(self) -> None:
        await self.stop()
        await self.start()

    def get_status(self) -> dict:
        return {"available": self.is_available, "type": self.sandbox_type, "running": self._machine is not None}

    async def execute(self, code, language="python", limits=None, env=None, working_dir=None) -> SandboxResult:
        if language.lower() in ("python", "python3"):
            # On stdin, so the program's size is not bound by the argument limit.
            return await self._run(["python3", "-"], limits, env, working_dir, stdin=code)
        shell = _SHELLS.get(language.lower())
        if shell is None:
            return SandboxResult(status=SandboxStatus.FAILED, error=f"smol runs python, bash or sh, not {language!r}")
        return await self._run([shell, "-c", code], limits, env, working_dir)

    async def run_command(self, command, limits=None, env=None, working_dir=None) -> SandboxResult:
        argv = ["sh", "-c", command] if isinstance(command, str) else list(command)
        return await self._run(argv, limits, env, working_dir)

    async def _run(self, argv, limits, env, working_dir, stdin=None) -> SandboxResult:
        limits = limits or self.config.resource_limits
        try:
            await self.start()
            if self._network and not limits.network_enabled:
                return SandboxResult(status=SandboxStatus.FAILED, error="this smol machine was created with network access")
            from smol import AsyncMachine, ExecOptions

            timeout = limits.timeout_seconds or None
            options = ExecOptions(env={**self.config.env, **(env or {})} or None,
                                  workdir=working_dir or self.config.working_dir, timeout=timeout, stdin=stdin)
            started = time.monotonic()  # after start(), so boot time does not count toward the timeout
            done = await AsyncMachine(self._machine).exec(argv, options)
        except Exception as exc:
            return SandboxResult(status=SandboxStatus.FAILED, error=str(exc))
        duration = time.monotonic() - started
        if timeout and done.exit_code == _TIMEOUT_EXIT and duration >= timeout:
            status = SandboxStatus.TIMEOUT
        else:
            status = SandboxStatus.COMPLETED if done.exit_code == 0 else SandboxStatus.FAILED
        return SandboxResult(status=status, exit_code=done.exit_code, stdout=done.stdout, stderr=done.stderr,
                             duration_seconds=duration)
