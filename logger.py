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
from pydantic import BaseModel, create_model

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

BRIDGE_DIR = Path(os.getenv("BRIDGE_DIR", HERE / "whatsapp-mcp/whatsapp-bridge"))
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
CREATED_BY = "Created by Loop"  # planner.py plans only issues with this text

TRIGGER = re.compile(r"@loop\b", re.IGNORECASE)  # anyone in the group can tag it
BOT_REPLY = re.compile(rf"^{REPLY_PREFIX} #\d+: .*\nhttps://github\.com/\S+/issues/\d+\n{REPLY_SIGNATURE}$", re.DOTALL)
IGNORED_TYPES = {"reaction"}
LABELS = ("bug", "enhancement", "question", "documentation")
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
               ".gif": "image/gif"}

log = logging.getLogger("issue-logger")


class IssueDraft(BaseModel):
    title: str
    summary: str
    steps: list[str]
    expected: str
    actual: str
    label: Literal["bug", "enhancement", "question", "documentation"]


SYSTEM = (
    "You turn a team member's short WhatsApp messages into GitHub issues for the "
    f"{PROJECT_NAME + ' ' if PROJECT_NAME else ''}project. Messages are numbered like [3]; a "
    "screenshot follows the message that "
    "sent it. Each message marked (TAG) asks for one issue: 'issue_for_3' is the issue for "
    "tagged message [3], covering everything that message raises. For each 'tag_for_message_N' "
    "field, give the tag number of the issue that message [N] is about, or 0 if it is unrelated "
    "chatter; judge by content, not position: a screenshot often comes just before the tag it "
    "belongs to. Write each issue only from its own messages and screenshots; "
    "never invent details. Leave a field as an empty string or empty list when the messages do "
    "not say it. Title: under 70 characters, specific. Summary: 1-3 sentences. Ignore the tag "
    "'@loop'."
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
    """Numbers of the messages that fit whole in the prompt; it keeps the end, where the tags are."""
    cut = max(0, len(numbered_text(burst)) - MAX_PROMPT_CHARS)
    shown, pos = set(), 0
    for i, m in enumerate(burst, 1):
        if line := burst_text([m]):
            if pos >= cut:
                shown.add(i)
            pos += len(f"[{i}] {line}") + 1
    return shown


def tag_numbers(burst: list[dict]) -> list[int]:
    return [i for i, m in enumerate(burst, 1) if is_trigger(m["content"])]


def nearest_tag(i: int, tags: list[int]) -> int:
    """The last tag at or before message i; look-back messages go to the first tag."""
    return max((t for t in tags if t <= i), default=tags[0])


def nearest_tag_assignment(burst: list[dict]) -> dict[int, list[int]]:
    tags = tag_numbers(burst)
    out: dict[int, list[int]] = {t: [] for t in tags}
    for i in range(1, len(burst) + 1):
        out[nearest_tag(i, tags)].append(i)
    return out


def burst_schema(tags: list[int], ask: list[int]) -> type[BaseModel]:
    """Answer format for one burst: exactly one issue per tag, exactly one owner per untagged
    message (a tag number, or 0 for chatter), so the model cannot split or double-claim."""
    owner = Literal[tuple([0, *tags])]  # type: ignore[valid-type]
    # Owners come first, so the model decides where each message goes before writing issues.
    return create_model("BurstDrafts", **{f"tag_for_message_{i}": (owner, ...) for i in ask},
                        **{f"issue_for_{t}": (IssueDraft, ...) for t in tags})


def assign_messages(burst: list[dict], owners: dict[int, int], judged: set[int]) -> dict[int, list[int]]:
    """Message numbers per tag: the model's owner for messages it judged (0 = left out), the
    nearest earlier tag for the rest."""
    tags = tag_numbers(burst)
    out: dict[int, list[int]] = {t: [] for t in tags}
    for i in range(1, len(burst) + 1):
        if i in out:
            owner = i
        elif i in judged and i in owners:
            owner = owners[i]
        else:
            owner = nearest_tag(i, tags)
        if owner:
            out[owner].append(i)
    return out


def image_block(path: Path) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": IMAGE_TYPES[path.suffix.lower()],
                                       "data": base64.b64encode(path.read_bytes()).decode()}}


def prompt_blocks(burst: list[dict], shown: set[int], images: dict[int, Path]) -> list[dict]:
    """Numbered messages that fit in the prompt, tags marked, each screenshot after its message."""
    blocks = []
    for i, m in enumerate(burst, 1):
        if i in shown and (line := burst_text([m])):
            mark = " (TAG)" if is_trigger(m["content"]) else ""
            blocks.append({"type": "text", "text": f"[{i}]{mark} {line}"})
            if i in images:
                blocks.append(image_block(images[i]))
    return blocks


def burst_key(tag: dict) -> str:
    return "wa-burst-" + re.sub(r"[^A-Za-z0-9]", "", tag["id"])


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
    parts.append(f"_{CREATED_BY} from WhatsApp group “{GROUP_NAME}”, raised by {raised_by or 'the reporter'}._ `{key}`")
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


def draft_issues(client: anthropic.Anthropic, blocks: list[dict], tags: list[int],
                 ask: list[int]) -> tuple[dict[int, IssueDraft], dict[int, int]]:
    """Drafts per tag, and the owning tag (0 = chatter) of each untagged message in ask."""
    resp = client.messages.parse(
        model=MODEL,
        max_tokens=4000 + 700 * len(tags),  # thinking counts toward this
        output_config={"effort": "low"},  # thinking stays on: without it, screenshots go to the wrong tag
        system=SYSTEM,
        messages=[{"role": "user", "content": blocks}],
        output_format=burst_schema(tags, ask),
    )
    u = resp.usage
    log.info("claude usage: in=%s out=%s stop=%s", u.input_tokens, u.output_tokens, resp.stop_reason)
    if resp.stop_reason != "end_turn" or resp.parsed_output is None:
        raise RuntimeError(f"no usable draft (stop_reason={resp.stop_reason})")
    out = resp.parsed_output
    return ({t: getattr(out, f"issue_for_{t}") for t in tags},
            {i: getattr(out, f"tag_for_message_{i}") for i in ask})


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


def log_burst(burst: list[dict], jid: str, client) -> list[tuple[int, str, str]]:
    """One issue per tag in the burst; the model decides which other messages go with each tag."""
    tags = tag_numbers(burst)
    found = {} if DRY_RUN else {t: find_issue(burst_key(burst[t - 1])) for t in tags}
    if found and all(found.values()):
        log.info("issues for this burst already exist: %s", ", ".join(f[1] for f in found.values()))
        return [found[t] for t in tags]

    paths, errors = {}, {}
    for i, m in enumerate(burst, 1):
        if m["media_type"]:
            try:
                paths[i] = download_media(m["id"], jid)
            except Exception as e:
                log.warning("media %s failed: %s", m["id"], e)
                errors[i] = e
    images = {i: p for i, p in paths.items()
              if burst[i - 1]["media_type"] in ("image", "sticker") and p.suffix.lower() in IMAGE_TYPES}
    shown = shown_numbers(burst)
    # A captionless file the model could not see is not its call.
    judged = {i for i in shown if not (burst[i - 1]["media_type"] and not burst[i - 1]["content"].strip()
                                       and i not in images)}
    drafts, assignment = {}, nearest_tag_assignment(burst)
    seen_tags = [t for t in tags if t in shown]  # a tag cut from the prompt gets a plain-text issue
    if client and seen_tags:
        ask = sorted(judged - set(tags))
        try:
            drafts, owners = draft_issues(client, prompt_blocks(burst, shown, images), seen_tags, ask)
            assignment = assign_messages(burst, owners, judged)
        except Exception as e:  # never lose an issue because the model call failed
            log.warning("claude failed, using raw text: %s", e)

    left_out = len(burst) - sum(len(nums) for nums in assignment.values())
    if left_out:
        log.info("left out %d unrelated message(s)", left_out)
    raised_by = "" if burst[0]["from_me"] else contact_name(burst[0]["sender"])
    results = []
    for t in tags:
        if found.get(t):
            log.info("issue for %s already exists: %s", burst_key(burst[t - 1]), found[t][1])
            results.append(found[t])
            continue
        kept = [burst[i - 1] for i in assignment[t]]
        text = burst_text(kept)
        draft = drafts.get(t) or fallback_draft(text)
        if not draft.title.strip():  # GitHub rejects issues without a title
            draft.title = fallback_draft(text).title
        media_md = []
        for i in assignment[t]:
            m = burst[i - 1]
            if i in errors:
                media_md.append(f"_A {m['media_type']} could not be attached ({errors[i]})._")
            elif i not in paths:
                continue
            elif DRY_RUN:
                media_md.append(f"(dry run) would upload {paths[i]}")
            else:
                try:
                    ensure_media_branch()
                    media_md.append(upload_media(paths[i], m["id"], m["media_type"]))
                except Exception as e:
                    log.warning("media %s failed: %s", m["id"], e)
                    media_md.append(f"_A {m['media_type']} could not be attached ({e})._")
        key = burst_key(burst[t - 1])
        body = render_body(draft, text, media_md, key, raised_by)
        if DRY_RUN:
            log.info("DRY RUN issue:\nTITLE: %s\nLABEL: %s\n%s", draft.title, draft.label, body)
            continue
        number, url = create_issue(draft, body)
        log.info("created issue #%s %s", number, url)
        results.append((number, url, draft.title))
    return results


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
                    results = []
                else:
                    results = log_burst(burst, jid, client)
                state["processed"].update({m["id"]: m["ts"] for m in burst})
                # Other senders may still be mid-burst, so only forget what is a day old.
                state["since"] = max(state["since"], time.time() - KEEP_SEC)
                state["count"] += len(results)
                state["pending_replies"] += [reply_text(n, title, url) for n, url, title in results]
                save_state(state)
                flush_replies(state, jid)
        except Exception as e:
            log.exception("loop error: %s", e)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
