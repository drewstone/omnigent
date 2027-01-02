"""Tangle sandbox launcher.

Maps Omnigent's exec-model host contract onto the published
``tangle-sandbox`` Python SDK (``Sandbox``, ``SandboxInstance``,
``box.exec``, ``box.fs``, ``box.process``). Only documented SDK methods
and documented REST routes those methods wrap are used.

Tangle persists ``/home/agent``. The launcher therefore materializes the
Omnigent workspace there so stop/resume keeps the checkout. Local port
forwarding is not implemented: Tangle documents SSH and public preview
links, not a local-to-sandbox forward.
"""

from __future__ import annotations

import logging
import os
import secrets
import shlex
import threading
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from pathlib import Path
from queue import Queue
from typing import Any, ClassVar

import click

from omnigent.community.sandbox.tangle.config import TangleSandboxConfig
from omnigent.onboarding.sandboxes.base import (
    DEFAULT_HOST_IMAGE,
    ExecModelHostLauncher,
    RemoteCommandResult,
    RemoteProcess,
    SandboxGoneError,
    host_image_wheel_install_command,
    supervise_host_command,
)
from omnigent.onboarding.sandboxes.types import (
    GitCloneOptions,
    RepoWorkspace,
    SandboxCapabilities,
    clone_dir_names,
)

_logger = logging.getLogger(__name__)

API_KEY_ENV_VAR = "TANGLE_API_KEY"
"""Tangle API key. Create one at https://id.tangle.tools/app/keys."""

BASE_URL_ENV_VARS = ("TANGLE_BASE_URL", "SANDBOX_BASE_URL")
"""Optional Sandbox API base URL. The SDK defaults to https://sandbox.tangle.tools."""

HOST_IMAGE_ENV_VAR = "OMNIGENT_TANGLE_HOST_IMAGE"
"""Override for the container image passed as Tangle ``environment``."""

SANDBOX_ENV_PASSTHROUGH_ENV_VAR = "OMNIGENT_TANGLE_SANDBOX_ENV"
"""Comma-separated server environment variable names to inject."""

# Tangle documents that only /home/agent is saved across stop/resume.
PERSISTED_HOME = "/home/agent"

# CLI default lifetime is 86400 seconds. Create and each resume start a new
# interval; activity does not extend maxLifetimeSeconds.
_DEFAULT_MAX_LIFETIME_S = 24 * 60 * 60
# Platform default idle stop is at most 30 minutes. One hour matches the
# managed runner idle timeout so a quiet session is not parked first.
_DEFAULT_IDLE_TIMEOUT_S = 60 * 60
# Create with no resources gets 2 GiB of disk, which is too small for the
# Omnigent host image. 20 GiB matches Tangle's published size example.
_DEFAULT_DISK_GB = 20
_DEFAULT_MEMORY_MB = 4096
_DEFAULT_CPU_CORES = 2
# tangle-sandbox 0.2.1 box.exec waits at most 600s. Omnigent run() has no
# timeout, so every captured command goes through process.spawn instead.
_TOKEN_TTL_SLACK_S = 3600
_FS_STAGING_DIR = f"{PERSISTED_HOME}/.omnigent-upload"


def managed_token_ttl_s(max_lifetime_seconds: int | None = None) -> int:
    """Launch-token TTL, kept above the sandbox lifetime."""
    lifetime = _DEFAULT_MAX_LIFETIME_S if max_lifetime_seconds is None else max_lifetime_seconds
    return lifetime + _TOKEN_TTL_SLACK_S


def _ensure_sdk() -> None:
    try:
        import tangle_sandbox  # noqa: F401
    except ImportError as exc:
        raise click.ClickException(
            "The Tangle SDK is required for the 'tangle' sandbox provider. "
            "Install omnigent-community-sandbox-tangle, then set TANGLE_API_KEY "
            "(create a key at https://id.tangle.tools/app/keys)."
        ) from exc


def _status_value(status: object) -> str:
    resolved = getattr(status, "value", status)
    return str(resolved or "").lower()


def _is_persisted_path(remote_path: str) -> bool:
    normalized = remote_path.rstrip("/") or "/"
    return normalized == PERSISTED_HOME or normalized.startswith(f"{PERSISTED_HOME}/")


class _TangleRemoteProcess(RemoteProcess):
    """Stream a Tangle background process as combined output lines."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self._lines: Queue[str | None] = Queue()
        self._returncode: int | None = None
        self._error: BaseException | None = None
        self._line_iter: Iterator[str] = self._iter_lines()
        self._thread = threading.Thread(
            target=self._run, name="tangle-remote-process", daemon=True
        )
        self._thread.start()

    @property
    def lines(self) -> Iterator[str]:
        return self._line_iter

    def wait(self) -> int:
        self._thread.join()
        if self._error is not None:
            raise click.ClickException(str(self._error)) from self._error
        return self._returncode if self._returncode is not None else 1

    def close(self) -> None:
        try:
            self._handle.kill("SIGTERM", tree=True)
        except Exception:
            _logger.debug("tangle process kill failed", exc_info=True)

    def _run(self) -> None:
        pending = ""
        try:
            for entry in self._handle.logs():
                if entry.type == "gap":
                    missed = entry.missed_bytes
                    self._lines.put(f"[tangle log gap: missed {missed} bytes]\n")
                    continue
                pending += entry.data
                while True:
                    newline = pending.find("\n")
                    if newline < 0:
                        break
                    self._lines.put(pending[: newline + 1])
                    pending = pending[newline + 1 :]
            if pending:
                self._lines.put(pending if pending.endswith("\n") else pending + "\n")
            self._returncode = self._handle.wait()
        except OSError as exc:
            self._error = exc
        except Exception as exc:
            from tangle_sandbox.errors import SandboxError

            if not isinstance(exc, SandboxError):
                raise
            self._error = exc
        finally:
            self._lines.put(None)

    def _iter_lines(self) -> Iterator[str]:
        while True:
            item = self._lines.get()
            if item is None:
                return
            yield item


class TangleSandboxLauncher(ExecModelHostLauncher):
    """Exec-model launcher for Tangle Sandbox."""

    provider: ClassVar[str] = "tangle"

    def __init__(self, *, config: TangleSandboxConfig | None = None) -> None:
        self._config = config or TangleSandboxConfig()
        self._client: Any | None = None
        self._boxes: dict[str, Any] = {}

    @property
    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            cli_bootstrap=True,
            managed_launch=True,
            local_port_forward=False,
            resume_stopped=True,
            programmatic_terminate=True,
            file_copy=True,
            streaming_exec=True,
            foreground_exec=True,
            git_clone_options=True,
        )

    def prepare(self) -> None:
        _ensure_sdk()
        if not os.environ.get(API_KEY_ENV_VAR, "").strip():
            raise click.ClickException(
                "No Tangle credentials found. Create an API key at "
                "https://id.tangle.tools/app/keys and set TANGLE_API_KEY."
            )
        # health() succeeds without a key, so list() is the documented check.
        try:
            self._sdk().list(limit=1)
        except Exception as exc:
            raise click.ClickException(f"Tangle credential check failed: {exc}") from exc

    def provision(self, name: str) -> str:
        _ensure_sdk()
        from tangle_sandbox import CreateSandboxOptions, SandboxResources
        from tangle_sandbox.errors import PartialFailureError, SandboxError

        environment = self._resolved_environment()
        click.echo(f"▸ Creating Tangle sandbox '{name}' from '{environment}'")
        options = CreateSandboxOptions(
            name=name,
            environment=environment,
            runtime=self._resolved_runtime(),
            agent=False,
            resources=SandboxResources(
                cpu_cores=self._config.cpu_cores or _DEFAULT_CPU_CORES,
                memory_mb=self._config.memory_mb or _DEFAULT_MEMORY_MB,
                disk_gb=self._config.disk_gb or _DEFAULT_DISK_GB,
            ),
            env=self._resolve_sandbox_env() or None,
            max_lifetime_seconds=self._resolved_lifetime_s(),
            idle_timeout_seconds=self._resolved_idle_timeout_s(),
            max_spend_usd=self._config.max_spend_usd,
            metadata={"omnigent-name": name},
        )
        try:
            box = self._sdk().create(options)
        except PartialFailureError as exc:
            resource_id = getattr(exc, "resource_id", None)
            if resource_id:
                self._safe_delete(str(resource_id))
            raise click.ClickException(
                f"Tangle sandbox creation did not become ready: {exc}"
            ) from exc
        except SandboxError as exc:
            raise click.ClickException(f"Tangle sandbox creation failed: {exc}") from exc
        sandbox_id = str(box.id)
        self._boxes[sandbox_id] = box
        click.echo(f"  → created {sandbox_id}")
        return sandbox_id

    def attach(self, sandbox_id: str) -> None:
        box = self._resolve(sandbox_id)
        status = _status_value(box.status)
        if status == "stopped":
            self.resume(sandbox_id)
            return
        if status != "running":
            raise click.ClickException(
                f"Tangle sandbox '{sandbox_id}' is {status or 'unknown'}, not running."
            )

    def prepare_connect(self, sandbox_id: str) -> None:
        box = self._resolve(sandbox_id)
        if _status_value(box.status) == "stopped":
            self.resume(sandbox_id)

    def keep_alive(self, sandbox_id: str) -> bool | None:
        """Refresh idle activity with a documented no-op command.

        Tangle documents that ``maxLifetimeSeconds`` is not extended by
        activity, and that ``idleTimeoutSeconds`` stops a sandbox after
        inactivity. The docs do not name which operations count as
        activity. A successful ``exec`` updates work on the sandbox; if
        that does not renew the idle timer, the sandbox still stops at
        the configured idle timeout.

        TODO: Tangle does not document an API that extends a running
        sandbox's lifetime or idle deadline. Keep-alive cannot push
        ``maxLifetimeSeconds`` forward.
        """
        try:
            result = self.run(sandbox_id, "true", check=False)
        except click.ClickException as exc:
            _logger.warning("could not keep Tangle sandbox '%s' alive: %s", sandbox_id, exc)
            return False
        if result.returncode != 0:
            _logger.warning(
                "Tangle keep-alive command failed on '%s' (exit %s)",
                sandbox_id,
                result.returncode,
            )
            return False
        return None

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        from tangle_sandbox.errors import SandboxError

        box = self._resolve_running(sandbox_id)
        wrapped = f"bash -lc {shlex.quote(command)}"
        try:
            # Untimed: 0.2.1 exec cannot wait past 600s, and clone/install can.
            handle = box.process.spawn(wrapped)
            stdout_parts: list[str] = []
            stderr_parts: list[str] = []
            for entry in handle.logs():
                if entry.type == "stderr":
                    stderr_parts.append(entry.data)
                elif entry.type == "gap":
                    stdout_parts.append(f"[tangle log gap: missed {entry.missed_bytes} bytes]\n")
                else:
                    stdout_parts.append(entry.data)
            returncode = handle.wait()
        except SandboxError as exc:
            raise click.ClickException(
                f"Remote command failed to execute on sandbox '{sandbox_id}': {exc}"
            ) from exc
        stdout = "".join(stdout_parts)
        stderr = "".join(stderr_parts)
        for line in stdout.splitlines():
            if line.strip():
                click.echo(line)
        for line in stderr.splitlines():
            if line.strip():
                click.echo(line, err=True)
        if check and returncode != 0:
            raise click.ClickException(
                f"Remote command failed on sandbox '{sandbox_id}' (exit {returncode}): {command}"
            )
        return RemoteCommandResult(returncode=returncode, stdout=stdout, stderr=stderr)

    def run_background(
        self, sandbox_id: str, command: str, *, log_path: str = "/tmp/omnigent-host.log"
    ) -> RemoteCommandResult:
        # Docs: a process started inside exec, even with nohup, can stop when
        # that command ends. process.spawn returns immediately and keeps going.
        box = self._resolve_running(sandbox_id)
        script = f"{supervise_host_command(command)} >> {shlex.quote(log_path)} 2>&1"
        try:
            box.process.spawn(script)
        except Exception as exc:
            raise click.ClickException(
                f"Could not start a background command on sandbox '{sandbox_id}': {exc}"
            ) from exc
        return RemoteCommandResult(returncode=0, stdout="launched\n", stderr="")

    def put(self, sandbox_id: str, local_path: Path, remote_path: str) -> None:
        box = self._resolve_running(sandbox_id)
        # 0.2.1 fs calls are limited to /home/agent. Bootstrap still asks for
        # /tmp/oa-wheels.tgz, so stage the bytes under the persisted home and
        # copy them to the requested path with a shell command.
        upload_path = remote_path
        if not _is_persisted_path(remote_path):
            upload_path = f"{_FS_STAGING_DIR}/{secrets.token_hex(8)}-{Path(remote_path).name}"
        try:
            box.fs.upload_data(upload_path, local_path.read_bytes())
        except Exception as exc:
            raise click.ClickException(
                f"File upload to sandbox '{sandbox_id}' failed: {exc}"
            ) from exc
        if upload_path != remote_path:
            destination_dir = str(Path(remote_path).parent)
            self.run(
                sandbox_id,
                "mkdir -p "
                f"{shlex.quote(destination_dir)} && "
                f"cp {shlex.quote(upload_path)} {shlex.quote(remote_path)} && "
                f"rm -f {shlex.quote(upload_path)}",
            )

    def stream_exec(self, sandbox_id: str, command: str, *, pty: bool = False) -> RemoteProcess:
        del pty  # Tangle process logs are already combined stdout/stderr.
        box = self._resolve_running(sandbox_id)
        try:
            handle = box.process.spawn(f"bash -lc {shlex.quote(command)}")
        except Exception as exc:
            raise click.ClickException(
                f"Could not start a streaming command on sandbox '{sandbox_id}': {exc}"
            ) from exc
        return _TangleRemoteProcess(handle)

    def exec_foreground(self, sandbox_id: str, command: str) -> int:
        process = self.stream_exec(sandbox_id, f"TERM=xterm-256color exec {command}", pty=True)
        try:
            for line in process.lines:
                click.echo(line, nl=False)
            return process.wait()
        except KeyboardInterrupt:
            click.echo("\n  → detaching; stopping the remote process")
            process.close()
            raise

    def wheel_install_command(self, remote_tgz_path: str) -> str:
        return host_image_wheel_install_command(remote_tgz_path)

    def terminate(self, sandbox_id: str) -> None:
        _ensure_sdk()
        from tangle_sandbox.errors import NotFoundError, SandboxError

        try:
            box = self._lookup(sandbox_id)
            if box is None or _status_value(box.status) == "deleted":
                return
            box.delete(until="deleted")
        except NotFoundError:
            return
        except SandboxError as exc:
            if getattr(exc, "code", "") == "NOT_FOUND" or getattr(exc, "status", None) == 404:
                return
            raise click.ClickException(
                f"Could not terminate Tangle sandbox '{sandbox_id}': {exc}"
            ) from exc
        finally:
            self._boxes.pop(sandbox_id, None)

    def stop(self, sandbox_id: str) -> None:
        from tangle_sandbox.errors import NotFoundError, SandboxError

        try:
            box = self._lookup(sandbox_id)
        except SandboxError as exc:
            raise self._lifecycle_error(exc, sandbox_id, "stop") from exc
        if box is None or _status_value(box.status) in {"deleted", "expired"}:
            raise SandboxGoneError(f"Tangle sandbox '{sandbox_id}' no longer exists.")
        if _status_value(box.status) == "stopped":
            return
        try:
            box.stop()
        except NotFoundError as exc:
            raise SandboxGoneError(f"Tangle sandbox '{sandbox_id}' no longer exists.") from exc
        except SandboxError as exc:
            raise click.ClickException(
                f"Could not stop Tangle sandbox '{sandbox_id}': {exc}"
            ) from exc

    def resume(self, sandbox_id: str) -> None:
        from tangle_sandbox import SandboxStatus
        from tangle_sandbox.errors import NotFoundError, SandboxError

        try:
            box = self._lookup(sandbox_id)
        except SandboxError as exc:
            raise self._lifecycle_error(exc, sandbox_id, "resume") from exc
        if box is None or _status_value(box.status) in {"deleted", "expired"}:
            raise SandboxGoneError(f"Tangle sandbox '{sandbox_id}' no longer exists.")
        if _status_value(box.status) == "running":
            return
        try:
            box.resume()
            box.wait_for(SandboxStatus.RUNNING)
        except NotFoundError as exc:
            raise SandboxGoneError(f"Tangle sandbox '{sandbox_id}' no longer exists.") from exc
        except SandboxError as exc:
            raise click.ClickException(
                f"Could not resume Tangle sandbox '{sandbox_id}': {exc}"
            ) from exc
        self._boxes[sandbox_id] = box

    def is_running(self, sandbox_id: str) -> bool | None:
        try:
            box = self._lookup(sandbox_id)
        except click.ClickException:
            return None
        except Exception as exc:
            from tangle_sandbox.errors import SandboxError

            if isinstance(exc, SandboxError):
                return None
            raise
        if box is None:
            return False
        status = _status_value(box.status)
        if status == "running":
            return True
        if status in {"stopped", "deleted", "expired", "failed"}:
            return False
        return None

    def prepare_workspace(
        self,
        sandbox_id: str,
        *,
        repos: Sequence[RepoWorkspace] = (),
        on_stage: Callable[[str], None] | None = None,
    ) -> str:
        if any(repo.git_clone != GitCloneOptions() for repo in repos):
            if not self.capabilities.git_clone_options:
                raise click.ClickException(
                    f"sandbox provider '{self.provider}' does not support "
                    "sandbox.git_clone options"
                )
        # Tangle saves /home/agent across stop/resume. $HOME on the Omnigent
        # host image is /root, which is outside that persisted directory.
        quoted_home = shlex.quote(PERSISTED_HOME)
        home = self.run(
            sandbox_id,
            f"mkdir -p {quoted_home}/workspace && printf %s {quoted_home}",
        ).stdout.strip()
        if not home:
            raise click.ClickException(
                f"could not create {PERSISTED_HOME}/workspace inside sandbox '{sandbox_id}'"
            )
        workspace = f"{home}/workspace"
        if repos:
            if on_stage is not None:
                on_stage("cloning")
            clone_dirs = []
            for repo, dirname in zip(repos, clone_dir_names(repos), strict=True):
                materialize = self.materialize_workspace
                if repo.git_clone != GitCloneOptions():
                    materialize = partial(materialize, git_clone=repo.git_clone)
                clone_dirs.append(
                    materialize(
                        sandbox_id,
                        workspace=workspace,
                        repo_url=repo.url,
                        repo_branch=repo.branch,
                        repo_name=dirname,
                    )
                )
            workspace = clone_dirs[0] if len(clone_dirs) == 1 else workspace
        return workspace

    def _sdk(self) -> Any:
        if self._client is None:
            from tangle_sandbox import Sandbox

            kwargs: dict[str, Any] = {}
            api_key = os.environ.get(API_KEY_ENV_VAR)
            if api_key:
                kwargs["api_key"] = api_key
            for name in BASE_URL_ENV_VARS:
                base_url = os.environ.get(name, "").strip()
                if base_url:
                    kwargs["base_url"] = base_url
                    break
            self._client = Sandbox(**kwargs)
        return self._client

    def _lookup(self, sandbox_id: str) -> Any | None:
        _ensure_sdk()
        cached = self._boxes.get(sandbox_id)
        if cached is not None:
            try:
                cached.refresh()
                return cached
            except Exception as exc:
                from tangle_sandbox.errors import NotFoundError

                if isinstance(exc, NotFoundError):
                    self._boxes.pop(sandbox_id, None)
                    return None
                raise
        box = self._sdk().get(sandbox_id)
        if box is not None:
            self._boxes[sandbox_id] = box
        return box

    def _resolve(self, sandbox_id: str) -> Any:
        box = self._lookup(sandbox_id)
        if box is None or _status_value(box.status) == "deleted":
            raise click.ClickException(
                f"Tangle sandbox '{sandbox_id}' not found. Create a fresh one "
                "with `omnigent sandbox create --provider tangle`."
            )
        return box

    def _resolve_running(self, sandbox_id: str) -> Any:
        box = self._resolve(sandbox_id)
        status = _status_value(box.status)
        if status == "stopped":
            raise click.ClickException(
                f"Tangle sandbox '{sandbox_id}' is stopped. Resume it before running commands."
            )
        if status != "running":
            from tangle_sandbox import SandboxStatus

            box.wait_for(SandboxStatus.RUNNING)
        return box

    def _resolved_environment(self) -> str:
        return self._config.environment or os.environ.get(HOST_IMAGE_ENV_VAR) or DEFAULT_HOST_IMAGE

    def _resolved_runtime(self) -> str:
        return self._config.runtime or "docker"

    def _resolved_lifetime_s(self) -> int:
        return self._config.max_lifetime_seconds or _DEFAULT_MAX_LIFETIME_S

    def _resolved_idle_timeout_s(self) -> int:
        return self._config.idle_timeout_seconds or _DEFAULT_IDLE_TIMEOUT_S

    def _resolve_sandbox_env(self) -> dict[str, str]:
        if self._config.env is not None:
            names: Sequence[str] = self._config.env
        else:
            names = [
                name.strip()
                for name in os.environ.get(SANDBOX_ENV_PASSTHROUGH_ENV_VAR, "").split(",")
                if name.strip()
            ]
        resolved: dict[str, str] = {}
        for name in names:
            value = os.environ.get(name)
            if value is None:
                raise click.ClickException(
                    f"sandbox env passthrough names '{name}' but it is not set "
                    f"in the server's environment — set it (or remove it from "
                    f"sandbox.tangle.env / {SANDBOX_ENV_PASSTHROUGH_ENV_VAR})."
                )
            resolved[name] = value
        return resolved

    def _safe_delete(self, sandbox_id: str) -> None:
        try:
            self.terminate(sandbox_id)
        except click.ClickException:
            _logger.warning("could not delete partial Tangle sandbox '%s'", sandbox_id)

    def _lifecycle_error(
        self, exc: Exception, sandbox_id: str, action: str
    ) -> click.ClickException:
        from tangle_sandbox.errors import NotFoundError

        if isinstance(exc, NotFoundError):
            return SandboxGoneError(f"Tangle sandbox '{sandbox_id}' no longer exists.")
        return click.ClickException(f"Could not {action} Tangle sandbox '{sandbox_id}': {exc}")
