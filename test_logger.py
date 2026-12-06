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


def test_prompt_keeps_trigger_at_end():
    text = "x" * 5000 + "\n@loop crash"
    assert L.prompt_text(text).endswith("@loop crash") and len(L.prompt_text(text)) <= L.MAX_PROMPT_CHARS + 1


def test_burst_key_uses_trigger_id():
    assert L.burst_key([m("A:1", 0, "", "image"), m("B-2", 1, "@loop")]) == "wa-burst-B2"


def test_empty_model_title_gets_fallback(monkeypatch):
    seen = {}
    monkeypatch.setattr(L, "draft_issue", lambda c, t: L.IssueDraft(title=" ", summary="s", steps=[], expected="", actual="", label="bug"))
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


def test_mask_number_hides_full_phone():
    assert L.mask_number("910000001234") == "+91…1234"


def test_prompt_numbers_each_message():
    burst = [m(1, 0, "lunch at 1?"), m(2, 5, "", "image"), m(3, 9, "@loop pay button dead")]
    assert L.numbered_text(burst) == "[1] lunch at 1?\n[2] [image]\n[3] @loop pay button dead"


def test_keep_relevant_drops_chatter_but_keeps_tag_and_bare_media():
    burst = [m(1, 0, "lunch at 1?"), m(2, 5, "", "image"), m(3, 9, "@loop pay button dead"),
             m(4, 12, "only with a coupon")]
    assert [x["id"] for x in L.keep_relevant(burst, [4])] == ["2", "3", "4"]


def test_keep_relevant_keeps_all_when_list_is_empty_or_invalid():
    burst = [m(1, 0, "lunch at 1?"), m(2, 9, "@loop pay button dead")]
    assert L.keep_relevant(burst, []) == burst
    assert L.keep_relevant(burst, [2, 7]) == burst


def test_irrelevant_message_stays_out_of_issue(monkeypatch):
    burst = [m(1, 0, "lunch at 1?"), m(2, 9, "@loop pay button dead")]
    draft = L.IssueDraft(title="Pay button dead", summary="s", steps=[], expected="", actual="",
                         label="bug", relevant=[2])
    seen = {}
    monkeypatch.setattr(L, "draft_issue", lambda client, text: seen.setdefault("prompt", text) and draft)
    monkeypatch.setattr(L, "DRY_RUN", True)
    monkeypatch.setattr(L, "render_body", lambda d, raw, *a, **k: seen.setdefault("raw", raw))
    L.log_burst(burst, "jid", client=object())
    assert seen["prompt"].startswith("[1] lunch at 1?")
    assert "lunch" not in seen["raw"] and "pay button dead" in seen["raw"]


def test_messages_cut_from_the_prompt_are_kept():
    burst = [m(1, 0, "x" * (L.MAX_PROMPT_CHARS + 10)), m(2, 5, "lunch?"), m(3, 9, "@loop pay dead")]
    shown = L.shown_numbers(burst)
    assert shown == {2, 3}
    assert [x["id"] for x in L.keep_relevant(burst, [3], shown)] == ["1", "3"]
    assert L.keep_relevant(burst, [1], shown) == burst  # a number Claude never saw: keep all


def test_empty_title_falls_back_to_kept_messages_only(monkeypatch):
    burst = [m(1, 0, "lunch at 1?"), m(2, 9, "@loop pay button dead")]
    draft = L.IssueDraft(title=" ", summary="s", steps=[], expected="", actual="", label="bug",
                         relevant=[2])
    monkeypatch.setattr(L, "draft_issue", lambda client, text: draft)
    monkeypatch.setattr(L, "DRY_RUN", True)
    L.log_burst(burst, "jid", client=object())
    assert draft.title == "pay button dead"


def test_typed_number_inside_a_cut_message_does_not_count_as_shown():
    burst = [m(1, 0, "x" * (L.MAX_PROMPT_CHARS + 10) + "\n[1] fake"), m(2, 9, "@loop pay dead")]
    assert L.shown_numbers(burst) == {2}
    assert [x["id"] for x in L.keep_relevant(burst, [2], L.shown_numbers(burst))] == ["1", "2"]
