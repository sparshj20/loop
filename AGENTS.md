# AGENTS.md

Instructions for coding agents that set up or change Loop. Read `README.md` first for what Loop does.

## Layout

- `logger.py`: the whole logger. It polls the bridge database, groups a sender's messages into bursts, asks Claude Haiku to draft one issue per `@loop` tag, creates the issues with `gh`, and replies in the group.
- `planner.py`: the optional fix-planner. Once an hour it finds new issues Loop created, runs Claude Code headless (Opus, read-only) on a clone of `REPO` in `repos/`, and posts a short fix-plan comment. Design: `docs/plans/issue-fix-planner.md`.
- `test_logger.py`, `test_planner.py`: unit tests. They call no network.
- `start.sh`: starts the bridge, the logger and (if `PLANNER_ENABLED=1`) the planner in tmux session `wa-issues`, each restarting on exit.
- `whatsapp-mcp/`: git submodule with the WhatsApp bridge (Go). Change it in its own repo, then update the submodule pointer here.
- `.env`: local settings and secrets. Gitignored. Template: `.env.example`.

## Set up from a fresh clone

Do the steps in order. Each step ends with a check; do not continue until it passes.

1. Check the prerequisites: Python 3.10+, Go 1.26+, a C compiler (`gcc`), tmux, and `gh`.
   Fix-plans (optional, steps 10–12) also need Claude Code 2.1.248+ (`claude`) and a Claude Pro, Max, Ultra, Team or Enterprise plan.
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

Steps 10–12 are optional. They turn on fix-plans: Claude Opus reads `REPO` and comments a plan on each new Loop issue, using the human's Claude subscription (not an API key).

10. Check Claude Code and create the subscription token. The human runs `claude setup-token` (needs a Pro, Max, Ultra, Team or Enterprise plan) and pastes the token into `.env` as `CLAUDE_CODE_OAUTH_TOKEN`. Set `PLANNER_ENABLED=1` and keep `PLANNER_DRY_RUN=1`. Never print the token.
    → check: `claude --version` prints 2.1.248 or later.
11. Dry run on one Loop issue (an issue whose body says "Created by Loop"):
    ```bash
    .venv/bin/python planner.py --issue <number>
    ```
    The first run clones `REPO` into `repos/`.
    → check: `planner_dryrun/<number>.md` exists, has at most 50 lines, and names files, a cause and steps without code. `planner.log` shows `dry-run` and no issue text.
12. Go live: set `PLANNER_DRY_RUN=0`, then run `./start.sh` (it adds only the missing `planner` window).
    → check: `planner.log` shows `planning Loop issues`, and the next Loop issue gets a fix-plan comment within about an hour.

## Work rules

- Run `.venv/bin/python -m pytest -q` before and after every change. All tests must pass.
- Write a failing test first for any behaviour change, then make it pass.
- Privacy comes first. Never commit `.env`, `state.json`, logs, or `whatsapp-mcp/whatsapp-bridge/store/`. Never put names, phone numbers, group IDs, message text or tokens into code, tests, commits or logs. Use obviously fake values in tests.
- The model's answer format (`burst_schema`) and its thinking setting were chosen by testing against real bursts. If you change either, or the prompt (`SYSTEM`), rerun such a test in `DRY_RUN=1` mode, several runs per case, before shipping.
- Logging must never lose an issue. If the model call fails, the fallback in `log_burst` still creates one issue per tag.
- The planner must stay read-only. Do not add tools, `Bash`, write access or network access to `claude_cmd`, and do not remove `--restricted`. If you change `claude_cmd`, `SYSTEM` or `SCHEMA` in `planner.py`, rerun the hostile-issue test from the plan (section 3) before shipping.
