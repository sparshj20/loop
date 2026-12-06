#!/usr/bin/env bash
# Starts the WhatsApp bridge, the issue logger and (if PLANNER_ENABLED=1) the fix-planner in tmux
# session "wa-issues", each auto-restarting.
#   ./start.sh                   start whatever is missing (safe to run again)
#   tmux attach -t wa-issues     view (Ctrl-b d to leave)
set -euo pipefail
cd "$(dirname "$0")"
SESSION=wa-issues
env_get() { { grep -E "^$1=" .env 2>/dev/null || true; } | tail -1 | cut -d= -f2-; }
BRIDGE_DIR="$(env_get BRIDGE_DIR)"; BRIDGE_DIR="${BRIDGE_DIR:-whatsapp-mcp/whatsapp-bridge}"
[ -x "$BRIDGE_DIR/whatsapp-bridge" ] || { echo "Build the bridge first: cd $BRIDGE_DIR && go build -o whatsapp-bridge ."; exit 1; }
BRIDGE_DIR="$(cd "$BRIDGE_DIR" && pwd)"
ALLOWED_CHATS="$(env_get GROUP_JID)"  # the bridge stores nothing but this group
[ -n "$ALLOWED_CHATS" ] || { echo "Set GROUP_JID in .env (see .env.example)"; exit 1; }
DEVICE_NAME="$(env_get WHATSAPP_DEVICE_NAME)"; DEVICE_NAME="${DEVICE_NAME:-loop}"
# trap: Ctrl+C restarts the program instead of closing the window.
# Port 8090 keeps clear of other services on 8080; webhooks off because the logger reads the database.
# The log keeps no message text, contact names or protocol dumps, and rotates past 5 MB.
LOG_FILTER="\\] Message content:|\\] Stored message:| DEBUG\\]|name for contact|Using (local )?contact name|^\\[[0-9-]+ [0-9:]+\\] (←|→) |name for group|Using group name|chat name|Token:"
BRIDGE_CMD="trap : INT; umask 077; cd '$BRIDGE_DIR' && while true; do [ \$(stat -c%s bridge.log 2>/dev/null || echo 0) -gt 5000000 ] && mv bridge.log bridge.log.1; WHATSAPP_BRIDGE_PORT=8090 WEBHOOK_ENABLED=false WHATSAPP_ALLOWED_CHATS=$ALLOWED_CHATS WHATSAPP_DEVICE_NAME='$DEVICE_NAME' ./whatsapp-bridge 2>&1 | grep --line-buffered -vE '$LOG_FILTER' | tee -a bridge.log; echo 'bridge stopped, restarting in 5s'; sleep 5; done"
LOGGER_CMD="trap : INT; cd '$PWD' && while true; do .venv/bin/python logger.py; echo 'logger stopped, restarting in 5s'; sleep 5; done"
PLANNER_CMD="trap : INT; cd '$PWD' && while true; do .venv/bin/python planner.py; echo 'planner stopped, restarting in 5s'; sleep 5; done"

has_window() { tmux list-windows -t "$SESSION" -F '#W' 2>/dev/null | grep -qx "$1"; }

if ! tmux has-session -t "$SESSION" 2>/dev/null; then
  tmux new-session -d -s "$SESSION" -n bridge -x 200 -y 60 "$BRIDGE_CMD"
  sleep 5
elif ! has_window bridge; then
  tmux new-window -d -t "$SESSION" -n bridge "$BRIDGE_CMD"
fi
has_window logger || tmux new-window -d -t "$SESSION" -n logger "$LOGGER_CMD"
if [ "$(env_get PLANNER_ENABLED)" = 1 ]; then  # optional: fix-plans on Loop issues (planner.py)
  has_window planner || tmux new-window -d -t "$SESSION" -n planner "$PLANNER_CMD"
fi
echo "running — tmux attach -t $SESSION"
