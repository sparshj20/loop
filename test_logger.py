from pydantic import ValidationError

import logger as L


def m(i, ts, content="", media="", sender="me"):
    return {"id": str(i), "ts": ts, "content": content, "media_type": media,
            "sender": sender, "from_me": sender == "me"}


def test_triggers():
    assert L.is_trigger("hey @loop login is broken")
    assert L.is_trigger("@LOOP checkout freezes")
    assert not L.is_trigger("@bug login is broken")  # other tags do not trigger
    assert not L.is_trigger("@issue checkout freezes")
    assert not L.is_trigger("keep me in the loop")  # plain word must not trigger
    assert not L.is_trigger("stuck in an infinite loop on login")
    assert not L.is_trigger("Log issue: button misaligned")  # keywords alone no longer trigger
    assert not L.is_trigger("found a bug in signup")
    assert not L.is_trigger("mail me at x@loopapp.com")  # tag must be a whole word
    assert not L.is_trigger("lunch?")
    assert not L.is_trigger(L.reply_text(3, "Signup bug", "https://github.com/o/r/issues/3"))  # our own reply


def test_screenshot_then_tag_is_one_burst():
    msgs = [m(1, 0, "old chat"), m(2, 900, "", "image"), m(3, 960, "login crashes @loop"),
            m(4, 980, "on android only")]
    assert L.pick_burst(msgs, set(), now=1000) is None  # still inside the silence window
    burst = L.pick_burst(msgs, set(), now=980 + L.SILENCE_SEC)
    assert [x["id"] for x in burst] == ["2", "3", "4"]  # 3-min look-back excludes msg 1


def test_processed_messages_are_skipped():
    msgs = [m(1, 0, "@loop one"), m(2, 1000, "unrelated")]
    assert L.pick_burst(msgs, {"1"}, now=5000) is None


def test_burst_text_marks_media():
    assert L.burst_text([m(1, 0, "", "image"), m(2, 1, "crash @loop")]) == "[image]\ncrash @loop"


def test_parse_ts_formats():
    a = L.parse_ts("2026-11-28 17:53:18+05:30")
    assert abs(L.parse_ts("2026-11-28 17:53:18.123456789+05:30") - a - 0.123456) < 1e-6
    assert L.parse_ts("2026-11-28T12:23:18Z") == a


def test_fallback_draft_strips_trigger():
    d = L.fallback_draft("@loop checkout button does nothing")
    assert d.title == "checkout button does nothing" and d.label == "bug"


def test_body_has_media_and_original():
    d = L.IssueDraft(title="t", summary="s", steps=["a"], expected="e", actual="x", label="bug")
    body = L.render_body(d, "raw ```text", ["![screenshot](u)"], "wa-burst-K1")
    assert "wa-burst-K1" in body and "1. a" in body and "![screenshot](u)" in body and "```" in body and "raw '''text" in body


def test_human_text_resembling_reply_still_triggers():
    assert L.is_trigger(f"✅ Logged into staging, @loop found a crash {L.REPLY_SIGNATURE}")


def test_gap_splits_bursts_after_downtime():
    msgs = [m(1, 0, "@loop A"), m(2, 300, "@loop B")]
    assert [x["id"] for x in L.pick_burst(msgs, set(), now=1000)] == ["1"]
    assert [x["id"] for x in L.pick_burst(msgs, {"1"}, now=1000)] == ["2"]


def test_reactions_ignored():
    msgs = [m(1, 0, "@loop"), m(2, 60, "👍", "reaction")]
    assert [x["id"] for x in L.pick_burst(msgs, set(), now=0 + L.SILENCE_SEC)] == ["1"]


def test_burst_key_uses_trigger_id():
    assert L.burst_key(m("B-2", 1, "@loop")) == "wa-burst-B2"


def test_empty_model_title_gets_fallback(monkeypatch):
    seen = {}
    monkeypatch.setattr(L, "draft_issues", lambda c, b, tags, ask: ({1: L.IssueDraft(title=" ", summary="s", steps=[], expected="", actual="", label="bug")}, {}))
    monkeypatch.setattr(L, "find_issue", lambda k: None)
    monkeypatch.setattr(L, "create_issue", lambda d, b: seen.setdefault("title", d.title) and (1, "u"))
    L.log_burst([m("T1", 0, "@loop checkout freezes")], "g@g.us", client=object())
    assert seen["title"] == "checkout freezes"


def test_real_reply_from_db_is_ignored():
    row = f"✅ Logged #309: Test log issue\nhttps://github.com/owner/repo/issues/309\n{L.REPLY_SIGNATURE}"
    assert L.is_bot_reply(row) and not L.is_trigger(row)


def test_burst_only_has_the_tagging_senders_messages():
    msgs = [m(1, 0, "", "image", "91111"), m(2, 10, "unrelated chat", sender="me"),
            m(3, 20, "@loop the export button crashes", sender="91111"),
            m(4, 30, "lol", sender="92222"), m(5, 40, "on iOS only", sender="91111")]
    burst = L.pick_burst(msgs, set(), now=40 + L.SILENCE_SEC)
    assert [x["id"] for x in burst] == ["1", "3", "5"]


def test_one_sender_still_typing_does_not_block_another():
    msgs = [m(1, 0, "@loop A", sender="91111"), m(2, 50, "@loop B", sender="92222"),
            m(3, 70, "more on A", sender="91111")]
    assert [x["id"] for x in L.pick_burst(msgs, set(), now=50 + L.SILENCE_SEC)] == ["2"]


def test_raised_by_only_for_others():
    d = L.IssueDraft(title="t", summary="s", steps=[], expected="", actual="", label="bug")
    assert "**Raised by Alex@Acme**" in L.render_body(d, "r", [], "k", "Alex@Acme")
    assert "Raised by" not in L.render_body(d, "r", [], "k")


def test_body_says_created_by_loop_and_keeps_key():
    d = L.IssueDraft(title="t", summary="s", steps=[], expected="", actual="", label="bug")
    footer = L.render_body(d, "r", [], "wa-burst-K1", "Alex@Acme").splitlines()[-1]
    assert L.CREATED_BY == "Created by Loop"
    assert footer.startswith("_Created by Loop from WhatsApp group") and "`wa-burst-K1`" in footer


def test_mask_number_hides_full_phone():
    assert L.mask_number("910000001234") == "+91…1234"


def test_prompt_numbers_each_message():
    burst = [m(1, 0, "lunch at 1?"), m(2, 5, "", "image"), m(3, 9, "@loop pay button dead")]
    assert L.numbered_text(burst) == "[1] lunch at 1?\n[2] [image]\n[3] @loop pay button dead"


def d(title="t"):
    return L.IssueDraft(title=title, summary="s", steps=[], expected="", actual="", label="bug")


def test_haiku_decides_which_tag_each_message_belongs_to():
    # A screenshot sent before the second tag belongs to it, not to the first tag.
    burst = [m(1, 0, "@loop cart idea", "image"), m(2, 20, "lunch?"), m(3, 40, "", "image"),
             m(4, 53, "@loop paytm text")]
    got = L.assign_messages(burst, {2: 0, 3: 4}, judged={1, 2, 3, 4})
    assert got == {1: [1], 4: [3, 4]}  # chatter [2] is in neither issue


def test_answer_format_allows_one_issue_per_tag_and_one_owner_per_message():
    schema = L.burst_schema([1, 3], [2])
    ok = {"issue_for_1": d().model_dump(), "issue_for_3": d().model_dump(), "tag_for_message_2": 3}
    assert schema.model_validate(ok).tag_for_message_2 == 3
    for bad in ({**ok, "tag_for_message_2": 5}, {k: v for k, v in ok.items() if k != "issue_for_3"}):
        try:
            schema.model_validate(bad)
            raise AssertionError("schema accepted a bad answer")
        except ValidationError:
            pass


def test_fallback_puts_each_message_with_the_nearest_earlier_tag():
    burst = [m(1, 0, "", "image"), m(2, 10, "@loop A"), m(3, 20, "more A"), m(4, 30, "@loop B"),
             m(5, 40, "more B")]
    assert L.nearest_tag_assignment(burst) == {2: [1, 2, 3], 4: [4, 5]}  # look-back joins the first tag


def test_two_tags_in_one_burst_wait_for_silence_together():
    msgs = [m(1, 0, "@loop cart idea", "image"), m(2, 53, "@loop paytm text", "image")]
    assert L.pick_burst(msgs, set(), now=60) is None
    assert [x["id"] for x in L.pick_burst(msgs, set(), now=53 + L.SILENCE_SEC)] == ["1", "2"]


def test_prompt_marks_tags_and_sends_screenshots(tmp_path):
    img = tmp_path / "a.jpg"
    img.write_bytes(b"jpg")
    burst = [m(1, 0, "lunch?"), m(2, 5, "", "image"), m(3, 9, "@loop pay dead")]
    blocks = L.prompt_blocks(burst, {1, 2, 3}, {2: img})
    assert [b["type"] for b in blocks] == ["text", "text", "image", "text"]
    assert blocks[0]["text"] == "[1] lunch?" and blocks[3]["text"] == "[3] (TAG) @loop pay dead"
    assert blocks[2]["source"]["media_type"] == "image/jpeg"


def fake_io(monkeypatch, tmp_path, drafts):
    """Stub GitHub, the bridge and Haiku; record what would be created."""
    created = []
    def download(msg_id, jid):
        p = tmp_path / f"{msg_id}.jpg"
        p.write_bytes(b"jpg")
        return p
    def draft(client, blocks, tags, ask):
        if isinstance(drafts, Exception):
            raise drafts
        return drafts
    monkeypatch.setattr(L, "download_media", download)
    monkeypatch.setattr(L, "draft_issues", draft)
    monkeypatch.setattr(L, "find_issue", lambda k: None)
    monkeypatch.setattr(L, "ensure_media_branch", lambda: None)
    monkeypatch.setattr(L, "upload_media", lambda path, msg_id, mt: f"![screenshot]({msg_id})")
    monkeypatch.setattr(L, "create_issue", lambda dr, body: created.append((dr.title, body)) or (len(created), "u"))
    return created


def test_two_tags_make_two_issues_each_with_its_own_screenshot(monkeypatch, tmp_path):
    # Real case: two tagged screenshots 53 s apart became one issue (#360).
    burst = [m("T1", 0, "final cart image like uber @loop", "image"),
             m("T2", 53, "@loop paytm upi redundant text", "image")]
    created = fake_io(monkeypatch, tmp_path, ({1: d("Cart image"), 2: d("Paytm text")}, {}))
    results = L.log_burst(burst, "jid", client=object())
    assert [r[2] for r in results] == ["Cart image", "Paytm text"]
    (t1, b1), (t2, b2) = created
    assert "(T1)" in b1 and "(T2)" not in b1 and "`wa-burst-T1`" in b1 and "paytm" not in b1
    assert "(T2)" in b2 and "(T1)" not in b2 and "`wa-burst-T2`" in b2 and "uber" not in b2


def test_model_failure_still_makes_one_issue_per_tag(monkeypatch, tmp_path):
    burst = [m("T1", 0, "@loop cart idea"), m("S1", 10, "", "image"), m("T2", 53, "@loop paytm text")]
    created = fake_io(monkeypatch, tmp_path, RuntimeError("api down"))
    L.log_burst(burst, "jid", client=object())
    assert [t for t, _ in created] == ["cart idea", "paytm text"]
    assert "(S1)" in created[0][1] and "(S1)" not in created[1][1]


def test_irrelevant_message_stays_out_of_issue(monkeypatch):
    burst = [m(1, 0, "lunch at 1?"), m(2, 9, "@loop pay button dead")]
    draft = L.IssueDraft(title="Pay button dead", summary="s", steps=[], expected="", actual="",
                         label="bug")
    seen = {}
    monkeypatch.setattr(L, "draft_issues", lambda client, blocks, tags, ask: seen.setdefault("prompt", blocks[0]["text"]) and ({2: draft}, {1: 0}))
    monkeypatch.setattr(L, "DRY_RUN", True)
    monkeypatch.setattr(L, "render_body", lambda d, raw, *a, **k: seen.setdefault("raw", raw))
    L.log_burst(burst, "jid", client=object())
    assert seen["prompt"] == "[1] lunch at 1?"
    assert "lunch" not in seen["raw"] and "pay button dead" in seen["raw"]


def test_messages_cut_from_the_prompt_are_kept():
    burst = [m(1, 0, "x" * (L.MAX_PROMPT_CHARS + 10)), m(2, 5, "lunch?"), m(3, 9, "@loop pay dead")]
    shown = L.shown_numbers(burst)
    assert shown == {2, 3}
    assert L.assign_messages(burst, {2: 0}, shown) == {3: [1, 3]}  # Haiku never saw [1]


def test_empty_title_falls_back_to_kept_messages_only(monkeypatch):
    burst = [m(1, 0, "lunch at 1?"), m(2, 9, "@loop pay button dead")]
    draft = L.IssueDraft(title=" ", summary="s", steps=[], expected="", actual="", label="bug")
    monkeypatch.setattr(L, "draft_issues", lambda client, blocks, tags, ask: ({2: draft}, {1: 0}))
    monkeypatch.setattr(L, "DRY_RUN", True)
    L.log_burst(burst, "jid", client=object())
    assert draft.title == "pay button dead"


def test_typed_number_inside_a_cut_message_does_not_count_as_shown():
    burst = [m(1, 0, "x" * (L.MAX_PROMPT_CHARS + 10) + "\n[1] fake"), m(2, 9, "@loop pay dead")]
    assert L.shown_numbers(burst) == {2}
    assert L.assign_messages(burst, {}, L.shown_numbers(burst)) == {2: [1, 2]}


def test_tag_cut_from_the_prompt_gets_a_plain_text_issue(monkeypatch, tmp_path):
    burst = [m("T1", 0, "@loop cart idea"), m("F1", 10, "x" * (L.MAX_PROMPT_CHARS + 10)),
             m("T2", 53, "@loop paytm text")]
    seen = {}
    def draft(client, blocks, tags, ask):
        seen["tags"] = tags
        return {3: d("Paytm text")}, {}
    created = fake_io(monkeypatch, tmp_path, None)
    monkeypatch.setattr(L, "draft_issues", draft)
    L.log_burst(burst, "jid", client=object())
    assert seen["tags"] == [3]  # Haiku only writes issues for tags it can see
    assert [t for t, _ in created] == ["cart idea", "Paytm text"]
