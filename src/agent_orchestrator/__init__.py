"""Agent Orchestrator."""

from importlib import metadata


def package_version() -> str:
    """Of the installed package; "" when run from an uninstalled tree."""
    try:
        return metadata.version("agent-orchestrator")
    except metadata.PackageNotFoundError:
        return ""
