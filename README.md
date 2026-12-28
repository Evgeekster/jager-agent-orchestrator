# agent-orchestrator

Background service that takes a development task from description to a pull request with Claude Code agents. Agents run in a bubblewrap sandbox under your own user. Design: `docs/design.md` and `docs/superpowers/specs/`. Setup: `deploy/README.md`.

    uv sync
    uv run pytest -q
