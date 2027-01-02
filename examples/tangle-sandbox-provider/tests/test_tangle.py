"""Mocked launcher tests. No Tangle account or network is used."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
import pytest

from omnigent.community.sandbox.tangle.config import TangleSandboxConfig
from omnigent.community.sandbox.tangle.launcher import (
    PERSISTED_HOME,
    TangleSandboxLauncher,
)
from omnigent.onboarding.sandboxes.base import DEFAULT_HOST_IMAGE, SandboxGoneError
from omnigent.onboarding.sandboxes.registry import (
    instantiate,
    plugin_state,
    reset_plugin_state_for_tests,
)


class _SandboxError(Exception):
    def __init__(self, message: str, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class _NotFoundError(_SandboxError):
    pass


class _PartialFailureError(_SandboxError):
    def __init__(self, message: str, resource_id: str | None = None) -> None:
        super().__init__(message)
        self.resource_id = resource_id


class _Status:
    RUNNING = "running"

    def __init__(self, value: str) -> None:
        self.value = value


@dataclass
class _ExecResult:
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""


@dataclass
class _LogEntry:
    type: str
    data: str
    missed_bytes: int | None = None


class _FakeProcess:
    def __init__(self, output: str = "ok\n", exit_code: int = 0) -> None:
        self._output = output
        self._exit_code = exit_code
        self.killed = False

    def logs(self):
        yield _LogEntry("stdout", self._output)

    def wait(self) -> int:
        return self._exit_code

    def kill(self, signal: str = "SIGTERM", *, tree: bool = False) -> None:
        del signal, tree
        self.killed = True


class _FakeFs:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes]] = []

    def upload_data(self, remote_path: str, data: bytes) -> None:
        self.uploads.append((remote_path, data))


class _FakeProcessManager:
    def __init__(self) -> None:
        self.spawned: list[str] = []
        self.last = _FakeProcess()

    def spawn(self, command: str, **kwargs: Any) -> _FakeProcess:
        del kwargs
        self.spawned.append(command)
        if "mkdir -p" in command and PERSISTED_HOME in command and "workspace" in command:
            self.last = _FakeProcess(output=f"{PERSISTED_HOME}\n")
        elif command == "bash -lc true":
            self.last = _FakeProcess(output="")
        elif "echo hello" in command:
            self.last = _FakeProcess(output="hello\n")
        elif command == "bash -lc false":
            self.last = _FakeProcess(output="nope\n", exit_code=7)
        else:
            self.last = _FakeProcess()
        return self.last


@dataclass
class _FakeBox:
    id: str = "sbx_test"
    status: Any = field(default_factory=lambda: _Status("running"))
    exec_result: _ExecResult = field(default_factory=_ExecResult)
    commands: list[str] = field(default_factory=list)
    fs: _FakeFs = field(default_factory=_FakeFs)
    process: _FakeProcessManager = field(default_factory=_FakeProcessManager)
    deleted: bool = False
    stopped: bool = False
    resumed: bool = False

    def refresh(self) -> None:
        return None

    def exec(self, command: str, options: Any = None) -> _ExecResult:
        del options
        self.commands.append(command)
        if "mkdir -p" in command and PERSISTED_HOME in command:
            return _ExecResult(stdout=f"{PERSISTED_HOME}\n")
        return self.exec_result

    def stop(self) -> None:
        self.stopped = True
        self.status = _Status("stopped")

    def resume(self) -> None:
        self.resumed = True
        self.status = _Status("running")

    def wait_for(self, status: Any, options: Any = None) -> None:
        del options
        self.status = status if hasattr(status, "value") else _Status(str(status))

    def delete(self, until: str | None = None) -> None:
        del until
        self.deleted = True
        self.status = _Status("deleted")


class _FakeClient:
    def __init__(self) -> None:
        self.created: list[Any] = []
        self.boxes: dict[str, _FakeBox] = {}
        self.listed = 0
        self.create_error: Exception | None = None

    def list(self, limit: int | None = None) -> list[Any]:
        del limit
        self.listed += 1
        return []

    def create(self, options: Any) -> _FakeBox:
        if self.create_error is not None:
            raise self.create_error
        self.created.append(options)
        box = _FakeBox(id=f"sbx_{len(self.created)}")
        self.boxes[box.id] = box
        return box

    def get(self, sandbox_id: str) -> _FakeBox | None:
        return self.boxes.get(sandbox_id)


@pytest.fixture
def fake_sdk(monkeypatch: pytest.MonkeyPatch) -> _FakeClient:
    client = _FakeClient()

    sandbox_mod = types.ModuleType("tangle_sandbox")
    errors_mod = types.ModuleType("tangle_sandbox.errors")

    class _Sandbox:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def list(self, limit: int | None = None) -> list[Any]:
            return client.list(limit=limit)

        def create(self, options: Any) -> _FakeBox:
            return client.create(options)

        def get(self, sandbox_id: str) -> _FakeBox | None:
            return client.get(sandbox_id)

    @dataclass
    class _CreateSandboxOptions:
        name: str | None = None
        environment: str | None = None
        runtime: str | None = None
        agent: bool | None = None
        resources: Any = None
        env: dict[str, str] | None = None
        max_lifetime_seconds: int | None = None
        idle_timeout_seconds: int | None = None
        max_spend_usd: float | None = None
        metadata: dict[str, Any] | None = None

    @dataclass
    class _SandboxResources:
        cpu_cores: int | None = None
        memory_mb: int | None = None
        disk_gb: int | None = None

    @dataclass
    class _ExecOptions:
        timeout_ms: int | None = None

    sandbox_mod.Sandbox = _Sandbox
    sandbox_mod.CreateSandboxOptions = _CreateSandboxOptions
    sandbox_mod.SandboxResources = _SandboxResources
    sandbox_mod.ExecOptions = _ExecOptions
    sandbox_mod.SandboxStatus = _Status
    errors_mod.SandboxError = _SandboxError
    errors_mod.NotFoundError = _NotFoundError
    errors_mod.PartialFailureError = _PartialFailureError
    sandbox_mod.errors = errors_mod

    monkeypatch.setitem(sys.modules, "tangle_sandbox", sandbox_mod)
    monkeypatch.setitem(sys.modules, "tangle_sandbox.errors", errors_mod)
    monkeypatch.setenv("TANGLE_API_KEY", "sk-tan-test")
    return client


@pytest.fixture
def launcher(fake_sdk: _FakeClient) -> TangleSandboxLauncher:
    del fake_sdk
    return TangleSandboxLauncher()


def test_contribution_registers_tangle_provider() -> None:
    reset_plugin_state_for_tests()
    try:
        state = plugin_state()
        assert "tangle" in state
        meta = state.get("tangle")
        assert meta is not None
        assert meta.config_model is TangleSandboxConfig
        launcher = instantiate("tangle", config={"disk_gb": 30})
        assert isinstance(launcher, TangleSandboxLauncher)
        assert launcher._config.disk_gb == 30
    finally:
        reset_plugin_state_for_tests()


def test_prepare_requires_api_key(
    launcher: TangleSandboxLauncher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TANGLE_API_KEY", raising=False)
    with pytest.raises(click.ClickException, match="TANGLE_API_KEY"):
        launcher.prepare()


def test_prepare_lists_sandboxes(launcher: TangleSandboxLauncher, fake_sdk: _FakeClient) -> None:
    launcher.prepare()
    assert fake_sdk.listed == 1


def test_provision_uses_documented_create_fields(
    launcher: TangleSandboxLauncher, fake_sdk: _FakeClient
) -> None:
    sandbox_id = launcher.provision("managed-demo")
    assert sandbox_id == "sbx_1"
    options = fake_sdk.created[0]
    assert options.name == "managed-demo"
    assert options.environment == DEFAULT_HOST_IMAGE
    assert options.runtime == "docker"
    assert options.agent is False
    assert options.resources.disk_gb == 20
    assert options.max_lifetime_seconds == 86400
    assert options.idle_timeout_seconds == 3600
    assert options.metadata == {"omnigent-name": "managed-demo"}
    assert not hasattr(options, "privilege")


def test_provision_cleans_up_partial_failure(
    launcher: TangleSandboxLauncher, fake_sdk: _FakeClient
) -> None:
    leftover = _FakeBox(id="sbx_partial")
    fake_sdk.boxes[leftover.id] = leftover
    fake_sdk.create_error = _PartialFailureError("not ready", resource_id="sbx_partial")
    with pytest.raises(click.ClickException, match="did not become ready"):
        launcher.provision("managed-demo")
    assert leftover.deleted is True


def test_run_maps_exec_result(launcher: TangleSandboxLauncher, fake_sdk: _FakeClient) -> None:
    sandbox_id = launcher.provision("run-demo")
    fake_sdk.boxes[sandbox_id].exec_result = _ExecResult(exit_code=0, stdout="hello\n")
    result = launcher.run(sandbox_id, "echo hello")
    assert result.returncode == 0
    assert result.stdout == "hello\n"
    assert fake_sdk.boxes[sandbox_id].process.spawned[-1] == "bash -lc 'echo hello'"
    assert fake_sdk.boxes[sandbox_id].commands == []


def test_run_raises_on_nonzero_when_checked(launcher: TangleSandboxLauncher) -> None:
    sandbox_id = launcher.provision("run-demo")
    with pytest.raises(click.ClickException, match="exit 7"):
        launcher.run(sandbox_id, "false")


def test_put_uploads_bytes(
    launcher: TangleSandboxLauncher, fake_sdk: _FakeClient, tmp_path: Path
) -> None:
    sandbox_id = launcher.provision("put-demo")
    local = tmp_path / "wheels.tgz"
    local.write_bytes(b"\x00\x01wheel")
    launcher.put(sandbox_id, local, "/tmp/oa-wheels.tgz")
    uploads = fake_sdk.boxes[sandbox_id].fs.uploads
    assert len(uploads) == 1
    staged_path, payload = uploads[0]
    assert staged_path.startswith(f"{PERSISTED_HOME}/.omnigent-upload/")
    assert staged_path.endswith("-oa-wheels.tgz")
    assert payload == b"\x00\x01wheel"
    assert any(
        "/tmp/oa-wheels.tgz" in command for command in fake_sdk.boxes[sandbox_id].process.spawned
    )


def test_stop_resume_and_status(launcher: TangleSandboxLauncher, fake_sdk: _FakeClient) -> None:
    sandbox_id = launcher.provision("lifecycle")
    assert launcher.is_running(sandbox_id) is True
    launcher.stop(sandbox_id)
    assert fake_sdk.boxes[sandbox_id].stopped is True
    assert launcher.is_running(sandbox_id) is False
    launcher.stop(sandbox_id)  # already stopped is success
    launcher.resume(sandbox_id)
    assert fake_sdk.boxes[sandbox_id].resumed is True
    assert launcher.is_running(sandbox_id) is True


def test_resume_missing_sandbox_is_gone(launcher: TangleSandboxLauncher) -> None:
    with pytest.raises(SandboxGoneError):
        launcher.resume("missing")


def test_terminate_is_idempotent(launcher: TangleSandboxLauncher, fake_sdk: _FakeClient) -> None:
    sandbox_id = launcher.provision("term-demo")
    launcher.terminate(sandbox_id)
    assert fake_sdk.boxes[sandbox_id].deleted is True
    launcher.terminate(sandbox_id)
    launcher.terminate("missing")


def test_keep_alive_runs_documented_noop(
    launcher: TangleSandboxLauncher, fake_sdk: _FakeClient
) -> None:
    sandbox_id = launcher.provision("keep-demo")
    assert launcher.keep_alive(sandbox_id) is None
    assert fake_sdk.boxes[sandbox_id].process.spawned[-1] == "bash -lc true"


def test_prepare_workspace_uses_persisted_home(
    launcher: TangleSandboxLauncher, fake_sdk: _FakeClient
) -> None:
    sandbox_id = launcher.provision("workspace-demo")
    workspace = launcher.prepare_workspace(sandbox_id)
    assert workspace == f"{PERSISTED_HOME}/workspace"
    assert any(PERSISTED_HOME in command for command in fake_sdk.boxes[sandbox_id].process.spawned)


def test_stream_exec_yields_lines(launcher: TangleSandboxLauncher, fake_sdk: _FakeClient) -> None:
    sandbox_id = launcher.provision("stream-demo")
    process = launcher.stream_exec(sandbox_id, "echo hi")
    assert list(process.lines) == ["ok\n"]
    assert process.wait() == 0
    assert fake_sdk.boxes[sandbox_id].process.spawned[-1] == "bash -lc 'echo hi'"


def test_capabilities_declare_resume_without_port_forward(
    launcher: TangleSandboxLauncher,
) -> None:
    caps = launcher.capabilities
    assert caps.resume_stopped is True
    assert caps.local_port_forward is False
    assert caps.file_copy is True
    assert caps.streaming_exec is True
