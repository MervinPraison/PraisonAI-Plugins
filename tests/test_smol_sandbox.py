"""Unit tests for the smol sandbox plugin backend."""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.metadata
import sys
import threading
import time
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from praisonaiagents.sandbox import ResourceLimits, SandboxConfig, SandboxStatus

import praisonai_plugins.sandbox.smol as smol_backend
from praisonai_plugins.sandbox.smol import SmolSandbox


def _done(exit_code=0, stdout="ok\n", stderr=""):
    return SimpleNamespace(exit_code=exit_code, stdout=stdout, stderr=stderr)


@pytest.fixture
def sdk(monkeypatch):
    """A fake smol SDK: Machine.create records its config and returns ``sdk.handle``; AsyncMachine runs exec."""
    sdk = types.ModuleType("smol")
    sdk.__spec__ = importlib.machinery.ModuleSpec("smol", None)
    for name in ("MachineConfig", "ResourceSpec", "ExecOptions", "ConnectOptions"):
        setattr(sdk, name, lambda **kwargs: SimpleNamespace(**kwargs))
    sdk.local_availability = lambda: (True, None, None)
    sdk.handle = MagicMock()
    sdk.Machine = MagicMock()
    sdk.Machine.create.return_value = sdk.handle
    sdk.machine = MagicMock(exec=AsyncMock(return_value=_done()))
    sdk.AsyncMachine = MagicMock(return_value=sdk.machine)
    monkeypatch.setitem(sys.modules, "smol", sdk)
    version = importlib.metadata.version
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "1.41.3" if name == "smolmachines" else version(name))
    return sdk


def _slow_create(sdk):
    """Machine.create blocks until the returned event is set."""
    creating, release = threading.Event(), threading.Event()
    sdk.Machine.create.side_effect = lambda *args: creating.set() or release.wait(5) and sdk.handle
    return creating, release


def test_entry_point_registered():
    from importlib.metadata import entry_points

    found = [ep for ep in entry_points(group="praisonai.sandbox") if ep.name == "smol"]
    assert found and found[0].value == "praisonai_plugins.sandbox.smol:SmolSandbox"


def test_available_only_with_the_smolmachines_distribution(sdk, monkeypatch):
    assert SmolSandbox().is_available
    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)  # some other module named smol
    assert not SmolSandbox().is_available


async def test_unavailable_on_a_host_that_cannot_run_machines(sdk):
    sdk.local_availability = lambda: (False, "KVM_UNAVAILABLE", "/dev/kvm is missing")
    sandbox = SmolSandbox()
    assert not sandbox.is_available
    with pytest.raises(RuntimeError, match="/dev/kvm is missing"):
        await sandbox.start()
    sdk.Machine.create.assert_not_called()


async def test_stop_during_interpreter_shutdown_deletes_the_machine(sdk, monkeypatch):
    sandbox = SmolSandbox()
    await sandbox.start()
    refused = RuntimeError("cannot schedule new futures after interpreter shutdown")
    monkeypatch.setattr(asyncio, "to_thread", AsyncMock(side_effect=refused))
    await sandbox.stop()
    sdk.handle.delete.assert_called_once_with()


async def test_start_creates_one_local_machine_from_the_config(sdk):
    sdk.Machine.create.side_effect = lambda *args: time.sleep(0.05) or "machine"
    sandbox = SmolSandbox(SandboxConfig(sandbox_type="smol", image="python:3.12-alpine"))
    await asyncio.gather(sandbox.start(), sandbox.start(), sandbox.execute("print(1)"))

    assert sdk.Machine.create.call_count == 1
    config, conn = sdk.Machine.create.call_args.args
    assert (config.image, config.resources.memory_mb, config.resources.network) == ("python:3.12-alpine", 512, False)
    assert conn.target == "local"


async def test_stop_deletes_the_machine_and_retries_after_a_failed_delete(sdk):
    sandbox = SmolSandbox()
    await sandbox.start()
    sdk.handle.delete.side_effect = [ConnectionError("engine gone"), None]
    with pytest.raises(ConnectionError):
        await sandbox.stop()
    await sandbox.stop()
    await sandbox.cleanup()
    assert sdk.handle.delete.call_count == 2


async def test_status_and_reset(sdk):
    sandbox = SmolSandbox()
    assert (sandbox.sandbox_type, sandbox.get_status()["running"]) == ("smol", False)
    await sandbox.reset()
    assert sandbox.get_status() == {"available": True, "type": "smol", "running": True}
    await sandbox.reset()
    assert (sdk.Machine.create.call_count, sdk.handle.delete.call_count) == (2, 1)


async def test_stop_during_start_waits_and_then_deletes(sdk):
    creating, release = _slow_create(sdk)
    sandbox = SmolSandbox()
    start = asyncio.create_task(sandbox.start())
    await asyncio.to_thread(creating.wait, 5)
    stop = asyncio.create_task(sandbox.stop())
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.gather(start, stop)
    sdk.handle.delete.assert_called_once_with()


@pytest.mark.parametrize("waiting, deletes", [(False, 1), (True, 0)])
async def test_cancelled_start_deletes_its_machine_unless_another_caller_waits(sdk, waiting, deletes):
    creating, release = _slow_create(sdk)
    sandbox = SmolSandbox()
    first = asyncio.create_task(sandbox.start())
    await asyncio.to_thread(creating.wait, 5)
    second = asyncio.create_task(sandbox.start()) if waiting else None
    await asyncio.sleep(0.05)
    first.cancel()
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    if second:
        await second
    assert sdk.handle.delete.call_count == deletes


async def test_cancelled_start_keeps_a_machine_already_in_use(sdk):
    sandbox = SmolSandbox()
    await sandbox.start()
    start = asyncio.create_task(sandbox.start())
    await asyncio.sleep(0)
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start
    sdk.handle.delete.assert_not_called()


@pytest.mark.parametrize("language, argv, stdin", [
    ("python", ["python3", "-"], "print(1)"),
    ("bash", ["bash", "-c", "print(1)"], None),
    ("sh", ["sh", "-c", "print(1)"], None),
])
async def test_execute_runs_the_language(sdk, language, argv, stdin):
    result = await SmolSandbox().execute("print(1)", language=language, env={"A": "1"}, working_dir="/srv")
    args, options = sdk.machine.exec.call_args.args
    assert (result.status, result.stdout, args, options.stdin) == (SandboxStatus.COMPLETED, "ok\n", argv, stdin)
    assert (options.env, options.workdir, options.timeout) == ({"A": "1"}, "/srv", 60)


async def test_execute_refuses_another_language_without_a_machine(sdk):
    result = await SmolSandbox().execute("puts 1", language="ruby")
    assert result.status == SandboxStatus.FAILED and "ruby" in result.error
    sdk.Machine.create.assert_not_called()


@pytest.mark.parametrize("done, boot, elapsed, status", [
    (_done(3, "out\n", "err\n"), 0, 0.1, SandboxStatus.FAILED),
    (_done(124, "", "command timed out after 2000ms"), 0, 2.0, SandboxStatus.TIMEOUT),
    (_done(124), 0, 0.1, SandboxStatus.FAILED),  # the command's own exit 124, before the timeout
    (_done(124), 5.0, 0.1, SandboxStatus.FAILED),  # a slow boot does not make it a timeout
])
async def test_exit_codes_and_timeouts(sdk, monkeypatch, done, boot, elapsed, status):
    now = [0.0]
    sdk.Machine.create.side_effect = lambda *args: now.__setitem__(0, boot) or sdk.handle
    sdk.machine.exec.side_effect = lambda *args: now.__setitem__(0, now[0] + elapsed) or done
    monkeypatch.setattr(smol_backend, "time", SimpleNamespace(monotonic=lambda: now[0]))
    result = await SmolSandbox().run_command(["sh", "-c", "x"], limits=ResourceLimits(timeout_seconds=2))
    assert (result.status, result.exit_code, result.stdout, result.stderr) == (
        status, done.exit_code, done.stdout, done.stderr)


@pytest.mark.parametrize("replace_config", [False, True])
async def test_a_call_cannot_turn_off_the_network_of_a_networked_machine(sdk, replace_config):
    sandbox = SmolSandbox(SandboxConfig(sandbox_type="smol", resource_limits=ResourceLimits(network_enabled=True)))
    await sandbox.start()
    off = ResourceLimits(network_enabled=False)
    if replace_config:  # the config's limits changed after the machine was created
        sandbox.config.resource_limits = off
    result = await sandbox.run_command("curl example.com", limits=None if replace_config else off)
    assert result.status == SandboxStatus.FAILED and "network" in result.error
    sdk.machine.exec.assert_not_called()

