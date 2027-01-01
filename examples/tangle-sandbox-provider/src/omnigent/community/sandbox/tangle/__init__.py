"""Tangle community sandbox provider."""

from __future__ import annotations

from omnigent.community.sandbox.tangle.config import TangleSandboxConfig
from omnigent.community.sandbox.tangle.launcher import TangleSandboxLauncher
from omnigent.onboarding.sandboxes.registry import (
    SandboxProviderContribution,
    SandboxProviderMetadata,
)

__all__ = [
    "TangleSandboxConfig",
    "TangleSandboxLauncher",
    "contribution",
]


def contribution() -> SandboxProviderContribution:
    """Register the ``tangle`` provider with Omnigent's sandbox registry."""
    return SandboxProviderContribution(
        name="omnigent-community-sandbox-tangle",
        providers={
            "tangle": SandboxProviderMetadata(
                name="tangle",
                launcher_class=("omnigent.community.sandbox.tangle:TangleSandboxLauncher"),
                config_model=TangleSandboxConfig,
                managed_token_ttl_s=25 * 3600,
            )
        },
    )
