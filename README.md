# loop

Loop watches one WhatsApp group and turns messages tagged `@loop` into GitHub issues. Claude Haiku writes the issue title and body from the messages. Loop then replies in the group with the issue number and link.

## How to use it

1. In the group, describe the problem in one or more messages. Screenshots are fine.
2. Add `@loop` to one of the messages.
3. Stop typing. About 75 seconds after your last message, Loop creates the issue and replies with its link.

Loop takes your messages from up to 2 minutes before the tag until your first 75-second pause. Other people's messages stay out of your issue. Anyone in the group can tag `@loop`.

Each `@loop` tag makes one issue. If you tag twice before pausing, you get two issues. Claude Haiku looks at your other messages and screenshots and decides which tag each one belongs to, or leaves it out as chatter.

## Setup

You need Python 3.10+, Go 1.26+ with a C compiler (the bridge uses SQLite), tmux, and the GitHub CLI (`gh`).

1. Clone Loop with the WhatsApp bridge, then install it:
   ```bash
   git clone --recursive https://github.com/sparshj20/loop.git
   cd loop
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
   The bridge lives in the `whatsapp-mcp` submodule, a fork of [whatsapp-mcp](https://github.com/verygoodplugins/whatsapp-mcp) that adds `WHATSAPP_ALLOWED_CHATS`, so the bridge stores only your group. If you cloned without `--recursive`, run `git submodule update --init`.
2. Build the bridge:
   ```bash
   cd whatsapp-mcp/whatsapp-bridge && go build -o whatsapp-bridge . && cd ../..
   ```
3. Copy `.env.example` to `.env` and fill in `REPO`, `GROUP_NAME` and `GROUP_JID`. Add your Anthropic API key.
4. Sign in to GitHub: `gh auth login`. The account needs permission to create issues in `REPO`.
5. Start everything: `./start.sh`. The first time, attach with `tmux attach -t wa-issues` and scan the QR code with WhatsApp (Linked devices).
6. Keep `DRY_RUN=1` for a first test. Loop then logs the issue it would create. Set `DRY_RUN=0` to create real issues.

Run the tests with `.venv/bin/python -m pytest -q`. For a step-by-step setup that a coding agent can follow, see [AGENTS.md](AGENTS.md).

## Privacy

- The bridge stores messages from your one group only (`WHATSAPP_ALLOWED_CHATS`).
- Loop sends the tagged messages to the Anthropic API to draft the issue.
- Issues contain the original messages and the sender's contact name, never a full phone number. Screenshots go to an `issue-media` branch in `REPO`. If `REPO` is public, so are they.
- `.env`, `state.json` and the logs stay on your machine and are gitignored.
