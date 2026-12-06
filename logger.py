"""Watch one WhatsApp group (via the whatsapp-mcp bridge database) and turn messages
tagged @loop into GitHub issues, then reply in the group."""
import base64
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import anthropic
import httpx
from dotenv import dotenv_values, load_dotenv
from pydantic import BaseModel

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

BRIDGE_DIR = Path(os.getenv("BRIDGE_DIR", HERE.parent / "whatsapp-mcp/whatsapp-bridge"))
MSG_DB = BRIDGE_DIR / "store/messages.db"
CONTACTS_DB = BRIDGE_DIR / "store/whatsapp.db"
TOKEN_FILE = BRIDGE_DIR / "store/.bridge-token"
BRIDGE_URL = os.getenv("BRIDGE_URL", "http://127.0.0.1:8090/api")
GROUP_NAME = os.getenv("GROUP_NAME", "")
GROUP_JID = os.getenv("GROUP_JID", "")  # set this if two groups share the name
REPO = os.getenv("REPO", "")  # owner/repo
PROJECT_NAME = os.getenv("PROJECT_NAME", "")
MEDIA_BRANCH = os.getenv("MEDIA_BRANCH", "issue-media")
MODEL = "claude-haiku-5-5"
POLL_SEC = int(os.getenv("POLL_SEC", "10"))
SILENCE_SEC = int(os.getenv("SILENCE_SEC", "75"))
LOOKBACK_SEC = int(os.getenv("LOOKBACK_SEC", "120"))
MAX_ISSUES_PER_DAY = int(os.getenv("MAX_ISSUES_PER_DAY", "30"))  # guards the $5 API credit
MAX_PROMPT_CHARS = 4000
KEEP_SEC = 86400  # how far back the logger looks for unprocessed triggers
DRY_RUN = os.getenv("DRY_RUN", "0") == "1"
STATE_FILE = HERE / "state.json"
REPLY_SIGNATURE = os.getenv("REPLY_SIGNATURE", "-loop")
REPLY_PREFIX = "✅ Logged"

TRIGGER = re.compile(r"@loop\b", re.IGNORECASE)  # anyone in the group can tag it
BOT_REPLY = re.compile(rf"^{REPLY_PREFIX} #\d+: .*\nhttps://github\.com/\S+/issues/\d+\n{REPLY_SIGNATURE}$", re.DOTALL)
IGNORED_TYPES = {"reaction"}
LABELS = ("bug", "enhancement", "question", "documentation")

log = logging.getLogger("issue-logger")


class IssueDraft(BaseModel):
    title: str
    summary: str
    steps: list[str]
    expected: str
    actual: str
    label: Literal["bug", "enhancement", "question", "documentation"]
    relevant: list[int] = []  # numbers of the messages that belong to this issue


SYSTEM = (
    "You turn a team member's short WhatsApp messages into one GitHub issue for the "
    f"{PROJECT_NAME + ' ' if PROJECT_NAME else ''}project. Use only facts in the messages; never invent details. Leave a field "
    "as an empty string or empty list when the messages do not say it. Title: under 70 "
    "characters, specific. Summary: 1-3 sentences. Ignore the tag '@loop'. "
    "Screenshots are attached separately; '[image]' marks where one was sent. Messages are "
    "numbered like [3]; in 'relevant', list the numbers of the messages about this issue. "
    "Keep unrelated chatter out of 'relevant' and out of every other field."
)


# ---------- pure helpers (unit-tested) ----------

def parse_ts(value: str) -> float:
    """Bridge timestamps look like '2026-11-28 17:53:18.123+05:30' (Go time via sqlite3)."""
    s = str(value).strip().replace("T", " ")
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)  # Python accepts at most 6 fractional digits
    s = re.sub(r" ?([+-]\d{2}:\d{2}|Z)$", r"\1", s).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def is_bot_reply(content: str) -> bool:
    return bool(BOT_REPLY.match((content or "").strip()))


def is_trigger(content: str) -> bool:
    return bool(content) and not is_bot_reply(content) and bool(TRIGGER.search(content))


def pick_burst(msgs: list[dict], processed: set, now: float):
    """msgs: group messages sorted by ts. Returns the first complete burst: the tagging
    sender's own messages from LOOKBACK_SEC before their tag up to their first SILENCE_SEC gap."""
    fresh = [m for m in msgs if m["id"] not in processed and m["media_type"] not in IGNORED_TYPES
             and not is_bot_reply(m["content"])]
    tried = set()
    for t in fresh:
        if not is_trigger(t["content"]) or t["sender"] in tried:
            continue
        tried.add(t["sender"])  # this sender's later tags wait until this burst is logged
        own = [m for m in fresh if m["sender"] == t["sender"]]
        burst = [m for m in own if t["ts"] - LOOKBACK_SEC <= m["ts"] <= t["ts"]]
        ready = False
        for m in own:
            if m["ts"] <= t["ts"]:
                continue
            if m["ts"] - burst[-1]["ts"] >= SILENCE_SEC:
                ready = True  # a later message after a gap belongs to their next burst
                break
            burst.append(m)
        if ready or now - burst[-1]["ts"] >= SILENCE_SEC:
            return burst
    return None


def mask_number(sender: str) -> str:
    digits = re.sub(r"\D", "", sender.split("@")[0])
    return f"+{digits[:2]}…{digits[-4:]}" if len(digits) > 6 else "unknown"


def burst_text(burst: list[dict]) -> str:
    lines = []
    for m in burst:
        text = (m["content"] or "").strip()
        if m["media_type"]:
            text = f"[{m['media_type']}] {text}".strip()
        if text:
            lines.append(text)
    return "\n".join(lines)


def numbered_text(burst: list[dict]) -> str:
    return "\n".join(f"[{i}] {line}" for i, m in enumerate(burst, 1) if (line := burst_text([m])))


def shown_numbers(burst: list[dict]) -> set[int]:
    """Numbers of the messages that fit whole in the prompt; prompt_text cuts from the start."""
    cut = max(0, len(numbered_text(burst)) - MAX_PROMPT_CHARS)
    shown, pos = set(), 0
    for i, m in enumerate(burst, 1):
        if line := burst_text([m]):
            if pos >= cut:
                shown.add(i)
            pos += len(f"[{i}] {line}") + 1
    return shown


def keep_relevant(burst: list[dict], relevant: list[int], shown: set[int] | None = None) -> list[dict]:
    """The model's pick, plus what it could not judge (the tag, captionless media, text cut
    from the prompt); everything if the pick is unusable."""
    shown = set(range(1, len(burst) + 1)) if shown is None else shown
    if not relevant or not set(relevant) <= shown:
        return burst
    return [m for i, m in enumerate(burst, 1) if i in relevant or i not in shown
            or is_trigger(m["content"]) or (m["media_type"] and not m["content"].strip())]


def prompt_text(text: str) -> str:
    # Keep the end: the trigger and follow-ups come last in a burst.
    return text if len(text) <= MAX_PROMPT_CHARS else "…" + text[-MAX_PROMPT_CHARS:]


def burst_key(burst: list[dict]) -> str:
    trigger = next(m for m in burst if is_trigger(m["content"]))
    return "wa-burst-" + re.sub(r"[^A-Za-z0-9]", "", trigger["id"])


def fallback_draft(text: str) -> IssueDraft:
    first = TRIGGER.sub("", text.splitlines()[0] if text else "").strip(" :-") or "Issue from WhatsApp"
    return IssueDraft(title=first[:70], summary=text, steps=[], expected="", actual="",
                      label="bug")


def render_body(d: IssueDraft, raw: str, media_md: list[str], key: str, raised_by: str = "") -> str:
    parts = ([f"**Raised by {raised_by}**"] if raised_by else []) + [d.summary.strip()]
    if d.steps:
        parts.append("### Steps to reproduce\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(d.steps, 1)))
    if d.expected:
        parts.append(f"### Expected\n{d.expected}")
    if d.actual:
        parts.append(f"### Actual\n{d.actual}")
    if media_md:
        parts.append("### Screenshots / media\n" + "\n\n".join(media_md))
    parts.append("<details><summary>Original WhatsApp messages</summary>\n\n```\n"
                 + raw.replace("```", "'''") + "\n```\n</details>")
    parts.append(f"_Logged from WhatsApp group “{GROUP_NAME}” by {raised_by or 'the reporter'}._ `{key}`")
    return "\n\n".join(parts)


def reply_text(number: int, title: str, url: str) -> str:
    return f"{REPLY_PREFIX} #{number}: {title}\n{url}\n{REPLY_SIGNATURE}"


# ---------- state ----------

def load_state() -> dict:
    if STATE_FILE.exists():
        s = json.loads(STATE_FILE.read_text())
    else:  # First run: ignore history so old messages never become issues.
        s: dict = {"since": time.time()}
    s.setdefault("processed", {})  # message id -> timestamp
    s.setdefault("day", "")
    s.setdefault("count", 0)
    s.setdefault("pending_replies", [])
    return s


def save_state(s: dict) -> None:
    s["processed"] = {k: v for k, v in s["processed"].items() if v >= s["since"]}
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s))
    tmp.replace(STATE_FILE)


# ---------- I/O ----------

def db():
    return sqlite3.connect(f"file:{MSG_DB}?mode=ro", uri=True, timeout=60)  # the bridge can hold write locks for a long time


def group_jid() -> str:
    if GROUP_JID:
        return GROUP_JID
    with db() as c:
        rows = c.execute("SELECT jid FROM chats WHERE name = ? AND jid LIKE '%@g.us'", (GROUP_NAME,)).fetchall()
    if len(rows) != 1:
        raise RuntimeError(f"Expected one group named '{GROUP_NAME}', found {len(rows)}; set GROUP_JID")
    return rows[0][0]


def group_messages(jid: str, since: float) -> list[dict]:
    with db() as c:
        rows = c.execute(
            "SELECT id, content, timestamp, media_type, sender, is_from_me FROM messages "
            "WHERE chat_jid = ? AND deleted_at IS NULL", (jid,)).fetchall()
    msgs = [{"id": r[0], "content": r[1] or "", "ts": parse_ts(r[2]), "media_type": r[3] or "",
             "sender": "me" if r[5] else (r[4] or ""), "from_me": bool(r[5])} for r in rows]
    return sorted((m for m in msgs if m["ts"] >= since), key=lambda m: m["ts"])


def contact_name(sender: str) -> str:
    """Name from the linked phone's contacts (or the sender's WhatsApp name); never a full number."""
    try:
        c = sqlite3.connect(f"file:{CONTACTS_DB}?mode=ro", uri=True, timeout=60)
        row = c.execute(
            "SELECT COALESCE(NULLIF(full_name,''), NULLIF(push_name,''), NULLIF(first_name,''), "
            "NULLIF(business_name,'')) FROM whatsmeow_contacts WHERE their_jid = ?",
            (f"{sender}@s.whatsapp.net",)).fetchone()
        c.close()
        if row and row[0]:
            return row[0]
    except sqlite3.Error as e:
        log.warning("contact lookup failed: %s", e)
    return mask_number(sender)


def bridge_headers() -> dict:
    token = os.getenv("WHATSAPP_BRIDGE_TOKEN") or TOKEN_FILE.read_text().strip()
    return {"Authorization": f"Bearer {token}"}


def download_media(msg_id: str, jid: str) -> Path:
    r = httpx.post(f"{BRIDGE_URL}/download", json={"message_id": msg_id, "chat_jid": jid},
                   headers=bridge_headers(), timeout=60)
    data = r.json()
    if not data.get("success"):
        raise RuntimeError(data.get("message"))
    return Path(data["path"])


def send_reply(jid: str, text: str) -> None:
    r = httpx.post(f"{BRIDGE_URL}/send", json={"recipient": jid, "message": text},
                   headers=bridge_headers(), timeout=30)
    if not r.json().get("success"):
        raise RuntimeError(r.text)


def gh(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True,
                          check=True).stdout.strip()


def ensure_media_branch() -> None:
    try:
        gh("api", f"repos/{REPO}/branches/{MEDIA_BRANCH}", "--silent")
    except subprocess.CalledProcessError:
        default = gh("api", f"repos/{REPO}", "--jq", ".default_branch")
        sha = gh("api", f"repos/{REPO}/git/ref/heads/{default}", "--jq", ".object.sha")
        gh("api", f"repos/{REPO}/git/refs", "-f", f"ref=refs/heads/{MEDIA_BRANCH}", "-f", f"sha={sha}")


def upload_media(path: Path, msg_id: str, media_type: str) -> str:
    """Commit the file to the media branch (stable path per message); return markdown."""
    dest = f"whatsapp-media/{re.sub(r'[^A-Za-z0-9]', '', msg_id)}{path.suffix.lower()}"
    try:  # already uploaded by an earlier attempt: reuse it
        gh("api", f"repos/{REPO}/contents/{dest}?ref={MEDIA_BRANCH}", "--silent")
    except subprocess.CalledProcessError:
        payload = json.dumps({"message": f"Add WhatsApp media {dest}", "branch": MEDIA_BRANCH,
                              "content": base64.b64encode(path.read_bytes()).decode()})
        gh("api", "-X", "PUT", f"repos/{REPO}/contents/{dest}", "--input", "-", stdin=payload)
    url = f"https://github.com/{REPO}/blob/{MEDIA_BRANCH}/{dest}?raw=true"
    return f"![screenshot]({url})" if media_type in ("image", "sticker") else f"[{media_type}: {path.name}]({url})"


def draft_issue(client: anthropic.Anthropic, text: str) -> IssueDraft:
    resp = client.messages.parse(
        model=MODEL,
        max_tokens=700,
        thinking={"type": "disabled"},
        output_config={"effort": "low"},
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt_text(text)}],
        output_format=IssueDraft,
    )
    u = resp.usage
    log.info("claude usage: in=%s out=%s stop=%s", u.input_tokens, u.output_tokens, resp.stop_reason)
    if resp.stop_reason != "end_turn" or resp.parsed_output is None:
        raise RuntimeError(f"no usable draft (stop_reason={resp.stop_reason})")
    return resp.parsed_output


def find_issue(key: str) -> tuple[int, str, str] | None:
    """An earlier run may have created this issue and crashed before saving state."""
    out = gh("issue", "list", "-R", REPO, "--state", "all", "--search", f'"{key}" in:body',
             "--json", "number,url,title", "--jq", ".[0] | select(.) | [.number, .url, .title] | @tsv")
    if not out:
        return None
    number, url, title = out.split("\t", 2)
    return int(number), url, title


def create_issue(d: IssueDraft, body: str) -> tuple[int, str]:
    label = d.label if d.label in LABELS else "bug"
    url = gh("issue", "create", "-R", REPO, "--title", d.title[:120], "--label", label,
             "--body-file", "-", stdin=body)
    return int(url.rstrip("/").rsplit("/", 1)[-1]), url


def log_burst(burst: list[dict], jid: str, client) -> tuple[int, str, str] | None:
    key = burst_key(burst)
    if not DRY_RUN and (found := find_issue(key)):
        log.info("issue for %s already exists: %s", key, found[1])
        return found
    text = burst_text(burst)
    prompt = prompt_text(numbered_text(burst))
    try:
        draft = draft_issue(client, prompt) if client else fallback_draft(text)
    except Exception as e:  # never lose an issue because the model call failed
        log.warning("claude failed, using raw text: %s", e)
        draft = fallback_draft(text)
    kept = keep_relevant(burst, draft.relevant, shown_numbers(burst))
    if len(kept) < len(burst):
        log.info("left out %d unrelated message(s)", len(burst) - len(kept))
    text = burst_text(kept)
    if not draft.title.strip():  # GitHub rejects issues without a title
        draft.title = fallback_draft(text).title

    media_md = []
    for m in kept:
        if not m["media_type"]:
            continue
        try:
            path = download_media(m["id"], jid)
            if DRY_RUN:
                media_md.append(f"(dry run) would upload {path}")
            else:
                ensure_media_branch()
                media_md.append(upload_media(path, m["id"], m["media_type"]))
        except Exception as e:
            log.warning("media %s failed: %s", m["id"], e)
            media_md.append(f"_A {m['media_type']} could not be attached ({e})._")

    raised_by = "" if burst[0]["from_me"] else contact_name(burst[0]["sender"])
    body = render_body(draft, text, media_md, key, raised_by)
    if DRY_RUN:
        log.info("DRY RUN issue:\nTITLE: %s\nLABEL: %s\n%s", draft.title, draft.label, body)
        return None
    number, url = create_issue(draft, body)
    log.info("created issue #%s %s", number, url)
    return number, url, draft.title


def flush_replies(state: dict, jid: str) -> None:
    while state["pending_replies"]:
        send_reply(jid, state["pending_replies"][0])
        state["pending_replies"].pop(0)
        save_state(state)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(HERE / "logger.log")])
    if not REPO or not (GROUP_NAME or GROUP_JID):
        sys.exit("Set REPO and GROUP_NAME (or GROUP_JID) in .env; see .env.example")
    env_file = os.getenv("ANTHROPIC_ENV_FILE")  # optional: read the key from another .env file
    key = os.getenv("ANTHROPIC_API_KEY") or (env_file and dotenv_values(env_file).get("ANTHROPIC_API_KEY"))
    client = anthropic.Anthropic(api_key=key, max_retries=2) if key else None
    if not client:
        log.warning("no ANTHROPIC_API_KEY found; issues will use raw message text")
    state = load_state()
    save_state(state)  # pin 'since' so a restart never skips a pending trigger
    jid = None
    log.info("watching '%s' -> %s (dry_run=%s)", GROUP_NAME, REPO, DRY_RUN)
    while True:
        try:
            jid = jid or group_jid()
            flush_replies(state, jid)
            burst = pick_burst(group_messages(jid, state["since"]), set(state["processed"]), time.time())
            if burst:
                today = datetime.now().strftime("%Y-%m-%d")
                if state["day"] != today:
                    state["day"], state["count"] = today, 0
                if state["count"] >= MAX_ISSUES_PER_DAY:
                    log.warning("daily limit reached; skipping burst")
                    result = None
                else:
                    result = log_burst(burst, jid, client)
                state["processed"].update({m["id"]: m["ts"] for m in burst})
                # Other senders may still be mid-burst, so only forget what is a day old.
                state["since"] = max(state["since"], time.time() - KEEP_SEC)
                if result:
                    state["count"] += 1
                    state["pending_replies"].append(reply_text(result[0], result[2], result[1]))
                save_state(state)
                flush_replies(state, jid)
        except Exception as e:
            log.exception("loop error: %s", e)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
