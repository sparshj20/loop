# AGENTS.md

Instructions for coding agents that set up or change Loop. Read `README.md` first for what Loop does.

## Layout

- `logger.py`: the whole logger. It polls the bridge database, groups a sender's messages into bursts, asks Claude Haiku to draft one issue per `@loop` tag, creates the issues with `gh`, and replies in the group.
- `test_logger.py`: unit tests. They call no network.
- `start.sh`: starts the bridge and the logger in tmux session `wa-issues`, each restarting on exit.
- `whatsapp-mcp/`: git submodule with the WhatsApp bridge (Go). Change it in its own repo, then update the submodule pointer here.
- `.env`: local settings and secrets. Gitignored. Template: `.env.example`.

## Set up from a fresh clone

Do the steps in order. Each step ends with a check; do not continue until it passes.

1. Check the prerequisites: Python 3.10+, Go 1.26+, a C compiler (`gcc`), tmux, and `gh`.
   → check: `python3 --version; go version; gcc --version; tmux -V; gh --version` all print versions.
2. Fetch the bridge and install Python packages:
   ```bash
   git submodule update --init
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```
   → check: `.venv/bin/python -m pytest -q` passes.
3. Build the bridge:
   ```bash
   cd whatsapp-mcp/whatsapp-bridge && go build -o whatsapp-bridge . && cd ../..
   ```
   → check: `whatsapp-mcp/whatsapp-bridge/whatsapp-bridge` exists.
4. Pair WhatsApp and find the group ID. This is the only step that needs the human: they scan a QR code with their phone. The first run has no allow-list yet, so the bridge briefly stores every chat. Step 5 deletes those messages.
   ```bash
   cd whatsapp-mcp/whatsapp-bridge && ./whatsapp-bridge
   ```
   Ask the human to scan the QR code (WhatsApp → Linked devices) and to wait about a minute while the chats sync. Then, in another terminal, list the groups:
   ```bash
   .venv/bin/python -c "import sqlite3; c = sqlite3.connect('whatsapp-mcp/whatsapp-bridge/store/messages.db'); print(*c.execute(\"SELECT jid, name FROM chats WHERE jid LIKE '%@g.us' ORDER BY name\"), sep='\n')"
   ```
   → check: the human's group appears with an ID ending in `@g.us`.
5. Stop the bridge with Ctrl+C. Delete the stored messages but keep the login (`store/whatsapp.db`):
   ```bash
   rm -f whatsapp-mcp/whatsapp-bridge/store/messages.db*
   ```
   → check: `store/whatsapp.db` still exists and `store/messages.db` does not.
6. Create `.env` from `.env.example`. Ask the human for: `REPO` (owner/repo that receives issues), `GROUP_NAME`, the `GROUP_JID` from step 4, and an Anthropic API key. Keep `DRY_RUN=1`. Never print or commit `.env`.
   → check: `grep -c '^REPO=\|^GROUP_JID=' .env` prints `2`.
7. Sign in to GitHub: the human runs `gh auth login`. The account needs write access to `REPO`. The repo needs the labels `bug`, `enhancement`, `question` and `documentation` (GitHub's defaults).
   → check: `gh repo view "$REPO"` works.
8. Start Loop: `./start.sh`. Ask the human to post a test message with `@loop` in the group.
   → check: about 75 seconds later, `logger.log` shows `DRY RUN issue:` and no errors.
9. Go live: set `DRY_RUN=0` in `.env`, then restart the logger (`tmux send-keys -t wa-issues:logger C-c`).
   → check: the next tagged message creates a real issue and a reply in the group.

## Work rules

- Run `.venv/bin/python -m pytest -q` before and after every change. All tests must pass.
- Write a failing test first for any behaviour change, then make it pass.
- Privacy comes first. Never commit `.env`, `state.json`, logs, or `whatsapp-mcp/whatsapp-bridge/store/`. Never put names, phone numbers, group IDs, message text or tokens into code, tests, commits or logs. Use obviously fake values in tests.
- The model's answer format (`burst_schema`) and its thinking setting were chosen by testing against real bursts. If you change either, or the prompt (`SYSTEM`), rerun such a test in `DRY_RUN=1` mode, several runs per case, before shipping.
- Logging must never lose an issue. If the model call fails, the fallback in `log_burst` still creates one issue per tag.
