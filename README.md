# agent-orchestrator

Background service that takes a development task from description to a pull request with Claude Code agents. Agents run in a bubblewrap sandbox under your own user. Design: `docs/design.md` and `docs/superpowers/specs/`. Setup: `deploy/README.md`.

    uv sync --extra app      # without the desktop app: uv sync
    uv run ao setup          # directories, config, a file for the tokens, a menu entry
    uv run ao doctor         # sandbox, network, claude, git, tokens
    uv run ao app            # the window; `ao` commands work too, the service starts by itself

Development: `uv run pytest -q`
