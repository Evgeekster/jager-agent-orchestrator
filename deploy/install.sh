#!/usr/bin/env bash
# Installs the Agent Orchestrator deployment files. Run by a human, as root, once.
# usage: sudo deploy/install.sh /path/to/claude
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
    echo "run as root: sudo $0 /path/to/claude" >&2
    exit 1
fi

CLAUDE_BIN="${1:-/usr/local/bin/claude}"
if [ ! -x "$CLAUDE_BIN" ]; then
    echo "claude binary not found or not executable: $CLAUDE_BIN" >&2
    exit 1
fi
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# users and groups
getent group orchestrator-ui >/dev/null || groupadd --system orchestrator-ui
id orchestrator >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/agent-orchestrator \
    --shell /usr/sbin/nologin orchestrator
id agent >/dev/null 2>&1 || useradd --create-home --home-dir /home/agent --shell /bin/bash agent

# the service user must be in the UI group: it chgrps the socket to it
usermod -aG orchestrator-ui orchestrator

# sudoers: orchestrator may run only these programs, as agent, without a password.
# !use_pty keeps agent processes out of a pty so the service can signal their process group.
SUDOERS=/etc/sudoers.d/agent-orchestrator
TMP="$(mktemp)"
cat >"$TMP" <<RULES
Defaults:orchestrator !use_pty
orchestrator ALL=(agent) NOPASSWD: $CLAUDE_BIN, /usr/bin/git, /bin/sh, /usr/bin/env, /bin/kill, /bin/mkdir, /bin/rm, /bin/chmod
RULES
visudo -cf "$TMP"
install -m 0440 -o root -g root "$TMP" "$SUDOERS"
rm -f "$TMP"

# directories: the agent user must traverse the state dir to reach the bundles (state.db itself stays private)
install -d -m 0711 -o orchestrator -g orchestrator /var/lib/agent-orchestrator
install -d -m 0711 -o orchestrator -g orchestrator /var/lib/agent-orchestrator/mirrors
install -d -m 0755 -o orchestrator -g orchestrator /var/lib/agent-orchestrator/mirrors/bundles
install -d -m 0755 -o root -g root /etc/agent-orchestrator
chmod 0711 /home/agent  # the service must traverse it to reach the clones, nothing more
install -d -m 0755 -o agent -g agent /home/agent/clones

# config and secrets (never overwritten)
[ -e /etc/agent-orchestrator/config.toml ] || install -m 0644 "$SRC_DIR/config.example.toml" /etc/agent-orchestrator/config.toml
if [ ! -e /etc/agent-orchestrator/env ]; then
    install -m 0600 -o orchestrator -g orchestrator /dev/null /etc/agent-orchestrator/env
    printf 'AO_GITHUB_TOKEN=\nAO_TELEGRAM_TOKEN=\n' >/etc/agent-orchestrator/env
fi

# the unit
install -m 0644 "$SRC_DIR/agent-orchestrator.service" /etc/systemd/system/agent-orchestrator.service
systemctl daemon-reload

echo "done. next: fill /etc/agent-orchestrator/env, then see deploy/README.md"
