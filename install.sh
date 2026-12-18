#!/bin/sh
# AngleForge one-command install helper. No packages, Python 3.9+ only.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
echo "AngleForge MCP server: python3 $DIR/angleforge.py serve"
if command -v claude >/dev/null 2>&1; then
  echo "Claude Code found. Run:"
  echo "  claude mcp add angleforge -- python3 $DIR/angleforge.py serve"
fi
cat <<JSON
Cursor / generic MCP config:
{
  "mcpServers": {
    "angleforge": {
      "command": "python3",
      "args": ["$DIR/angleforge.py", "serve"]
    }
  }
}
JSON
cat <<TOML
Codex (~/.codex/config.toml):
[mcp_servers.angleforge]
command = "python3"
args = ["$DIR/angleforge.py", "serve"]
TOML
