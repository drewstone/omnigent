"""Validated ``sandbox.tangle`` configuration."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TangleSandboxConfig(BaseModel):
    """Operator settings for the Tangle launcher.

    Field names match the provider's ``sandbox.tangle`` block. Unset values
    fall through to environment variables and then to the launcher defaults.
    """

    model_config = ConfigDict(extra="forbid")

    environment: str | None = Field(
        default=None,
        description=(
            "Tangle environment: a catalog id, template:<id>, or a container "
            "image reference. Defaults to the Omnigent host image."
        ),
    )
    runtime: Literal["docker", "firecracker"] | None = Field(
        default=None,
        description=(
            "Tangle isolation runtime. Docker is the default because tagged "
            "images are accepted; Firecracker requires repository@sha256."
        ),
    )
    cpu_cores: int | None = Field(default=None, ge=1)
    memory_mb: int | None = Field(default=None, ge=1)
    disk_gb: int | None = Field(default=None, ge=1)
    max_lifetime_seconds: int | None = Field(default=None, ge=1)
    idle_timeout_seconds: int | None = Field(default=None, ge=1)
    max_spend_usd: float | None = Field(default=None, gt=0)
    env: list[str] | None = Field(
        default=None,
        description=(
            "Server environment variable names to copy into each sandbox. "
            "Values are read at provision time."
        ),
    )
