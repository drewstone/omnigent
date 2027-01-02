# Tangle sandbox provider

Community Omnigent sandbox provider for [Tangle](https://tangle.tools).
Omnigent keeps third-party sandbox providers in separate packages that
register through the `omnigent.sandbox_providers` entry point and the
`omnigent.community.sandbox` namespace. This package follows that contract
instead of adding a built-in launcher under `omnigent/onboarding/sandboxes/`.

The launcher implements `ExecModelHostLauncher`: provision a machine, exec
commands, copy files, stop and resume, and start `omnigent host`. It pins
and targets the published Python SDK `tangle-sandbox` 0.2.1 (`Sandbox`,
`create`, `get`, `list`, `fs.upload_data`, `process.spawn`, `stop`,
`resume`, `delete`). Documented API base URL:
`https://sandbox.tangle.tools`.

In 0.2.1, `box.exec` waits at most 600 seconds, so captured commands use
`box.process.spawn`. Filesystem calls stay under `/home/agent`.
`CreateSandboxOptions` in 0.2.1 has no `privilege` field, and the launcher
does not pass one.

## Install

From an Omnigent checkout:

```bash
uv sync --group dev
uv pip install --python .venv/bin/python -e examples/tangle-sandbox-provider
export TANGLE_API_KEY=sk-tan-...   # https://id.tangle.tools/app/keys
```

Confirm discovery:

```bash
uv run --no-sync python -c \
  'from omnigent.onboarding.sandboxes.registry import available_providers; assert "tangle" in available_providers()'
```

CLI bootstrap:

```bash
uv run --no-sync omnigent sandbox create --provider tangle --server https://your-host
```

Server-managed sessions:

```yaml
sandbox:
  provider: tangle
  server_url: https://omnigent.example.com
  tangle:
    environment: ghcr.io/omnigent-ai/omnigent-host:latest
    runtime: docker
    disk_gb: 20
    max_lifetime_seconds: 86400
    idle_timeout_seconds: 3600
    env:
      - OPENAI_API_KEY
```

`environment` is a Tangle catalog id, `template:<id>`, or a container
image reference. The default is Omnigent's published host image. The
default runtime is `docker` because tagged images are accepted;
Firecracker requires `repository@sha256`.

Create a sandbox with `agent=False` so Tangle does not start its own
coding agent. Omnigent runs the host and harnesses.

## Persistence and resume

Tangle documents that only `/home/agent` is saved across stop and resume.
The Omnigent host image uses `/root` as `$HOME`, so this launcher creates
the workspace at `/home/agent/workspace`.

`stop()` keeps the disk. `resume()` starts the same sandbox and waits for
`RUNNING`. Memory and `/tmp` are not restored.

## Keep-alive and lifetime

`maxLifetimeSeconds` is a wall-clock ceiling. Docs say create and each
resume start a new interval, and activity does not extend it. There is no
documented call that extends a running sandbox.

`idleTimeoutSeconds` stops a sandbox after inactivity. The launcher sets
one hour by default. `keep_alive` runs `exec("true")`. Tangle does not
document which operations count as activity.

See the TODO in `keep_alive` and the gaps listed below.

## Capabilities

| Capability | Supported |
| --- | --- |
| CLI bootstrap | yes |
| Managed launch | yes |
| File copy | yes (`box.fs.upload_data` under `/home/agent`) |
| Streaming / foreground exec | yes (`box.process.spawn`) |
| Stop / resume | yes |
| Programmatic terminate | yes |
| Local port forward | no |

Tangle documents SSH (`ssh_enabled`, `box.ssh()`) and public preview
links (`box.preview_links`). Neither is a local-to-sandbox forward, so
`forward_local_port` stays unimplemented.

## Tests

```bash
uv pip install --python .venv/bin/python -e examples/tangle-sandbox-provider
uv run --no-sync pytest examples/tangle-sandbox-provider/tests -q --reruns 0
```

These tests mock the SDK. They do not create a real sandbox.

Optional live check, with a funded key:

```bash
export TANGLE_API_KEY=sk-tan-...
uv run --no-sync python - <<'PY'
from omnigent.community.sandbox.tangle import TangleSandboxLauncher

launcher = TangleSandboxLauncher()
launcher.prepare()
sandbox_id = launcher.provision("omnigent-tangle-smoke")
try:
    print(launcher.run(sandbox_id, "uname -s").stdout)
finally:
    launcher.terminate(sandbox_id)
PY
```

## Gaps and TODOs

- No documented API extends `maxLifetimeSeconds` on a running sandbox.
  After the lifetime elapses Tangle stops the sandbox; Omnigent's wake
  path can resume it if the disk is still present.
- Idle-timeout activity is not defined in the docs. `keep_alive` uses a
  no-op `exec`.
- Local port forwarding is not documented as a Python SDK helper.
- Firecracker custom images must be digest-pinned. The default host image
  tag is used with the `docker` runtime.
- Tangle durable sessions, fleets, and `process.jobs` are not mapped.
  Omnigent owns the agent loop and only needs a machine that can run
  `omnigent host`.
- Live provisioning against `sandbox.tangle.tools` is not covered by the
  unit tests.
