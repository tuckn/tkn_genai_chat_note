"""Action block publication, judgment collection and interrupted-write recovery."""

import codecs
import json
from datetime import timedelta
from pathlib import Path

import pytest
from test_ai_dailies import ACTION, DAY
from test_ai_daily_generation import offline
from test_ai_dreams import NEXT, WEEK, age, answer, diary, entry, read, setup

from tkn_genai_chat_note import ai_dream_proposals
from tkn_genai_chat_note.ai_dream_history import duplicate
from tkn_genai_chat_note.ai_dreams import build_ai_dreams


def prepare(tmp_path, **settings):
    cfg, vault = setup(tmp_path, **settings)
    diary(vault, DAY, body=f"[[{ACTION}]] の入口を探した")
    action = next(cfg.vault.actions_root.rglob("*.md"))
    action.write_bytes(codecs.BOM_UTF8 + (
        b"---\r\ntitle: 'Original'  # human comment\r\nstatus: InProgress\r\nreviewStatus: accepted\r\n"
        b"updated: yesterday\r\n---\r\n\r\n## 1. Goal\r\nKeep this paragraph.\r\n"
        b"## 2. Gaps & Actions\r\n\r\n- [ ] Original task\r\n\r\n## 3. Log\r\n\r\n"
        b"### 2026-10-14\r\n\r\n- Old log line\r\n\r\n## Outputs\r\n\r\nAn artifact.\r\n"
    ))
    age(action)
    return cfg, vault, action


def run(cfg, now=NEXT, **kwargs):
    return build_ai_dreams(cfg, week=WEEK, now=now, **kwargs)


@pytest.mark.parametrize(("mark", "status"), [("x", "accepted"), ("-", "rejected"), ("delete", "rejected"),
                                              ("wait", "expired")])
def test_judgments_preview_apply_and_idempotence(tmp_path, monkeypatch, mark, status):
    cfg, vault, action = prepare(tmp_path)
    offline(monkeypatch, answer)
    report = run(cfg)
    assert report["weeks"][0]["note"] == "created"
    state = cfg.processes.state_root / "ai-dreams/proposals.json"
    pid, = read(state)["pending"]
    before = action.read_bytes()
    assert before.startswith(codecs.BOM_UTF8) and b"\n" not in before.replace(b"\r\n", b"")
    assert b"title: 'Original'  # human comment" in before
    assert b'reviewStatus: "unreviewed"' in before
    assert pid.encode() in before
    altered = before.replace(b'reviewStatus: "unreviewed"', b'reviewStatus: "accepted"')
    if mark == "delete":
        altered = b"".join(line for line in altered.splitlines(True) if not line.startswith(b">"))
    elif mark != "wait":
        altered = altered.replace(b"> - [ ]", f"> - [{mark}]".encode())
        if mark == "-":
            altered = altered.replace((pid + "）").encode(), (pid + "） 理由：不要").encode())
    action.write_bytes(altered)
    age(action)
    # Collect even when the requested week has no diaries.
    def collect(dry):
        return build_ai_dreams(cfg, week="2026-W44", now=NEXT + timedelta(days=32), dry_run=dry)
    preview = collect(True)
    change, = read(Path(preview["reportPath"]).parent / "proposals-preview/changes.json")
    assert change["judgments"][0]["status"] == status and pid in read(state)["pending"]
    assert action.read_bytes() == altered
    assert collect(False)["weeks"][0]["note"] == "no-dailies"
    assert read(state)["pending"] == {}
    ledger = cfg.processes.data_root / "ai-dreams/judgments.jsonl"
    outcome = json.loads(ledger.read_text(encoding="utf-8"))
    assert outcome["id"] == pid and outcome["status"] == status
    if mark == "-":
        assert outcome["reason"] == "不要"
    data = action.read_bytes()
    assert b"ai-proposal" not in data
    assert b'reviewStatus: "accepted"' in data
    assert b"Keep this paragraph." in data and b"title: 'Original'  # human comment" in data
    assert b"\n" not in data.replace(b"\r\n", b"") and data.startswith(codecs.BOM_UTF8)
    if mark == "x":
        text = data.decode("utf-8-sig")
        task, log = text.split("## 3. Log")
        assert "- [ ] AGENTS.md に 資料の場所を書く。効果：" in task
        assert log.index("### 2026-12-18") < log.index("DONE (tkn-genai-chat-note)") < log.index("## Outputs")
    collect(False)
    assert len(ledger.read_text().splitlines()) == 1


def test_broken_or_recent_action_is_preserved(tmp_path, monkeypatch):
    cfg, _, action = prepare(tmp_path)
    offline(monkeypatch, answer)
    original = action.read_bytes().replace(b"## 1. Goal", b"> [!ai-proposal] wrong\r\n> wrong\r\n## 1. Goal")
    action.write_bytes(original)
    report = run(cfg, dry_run=True)
    assert any("deferred" in w for w in report["warnings"]) and action.read_bytes() == original
    age(action)
    report = run(cfg, dry_run=True)
    assert any("malformed" in w for w in report["warnings"]) and action.read_bytes() == original
    preview = Path(report["weeks"][0]["previewPath"]).read_text(encoding="utf-8")
    assert "差分案 P-" not in preview


def test_caps_deduplication_rejection_and_target_routing(tmp_path, monkeypatch):
    cfg, vault, action = prepare(tmp_path, max_pending_proposals=2)
    own = vault / "profile/me.md"
    own.parent.mkdir()
    own.write_text("My profile", encoding="utf-8")
    def respond(p):
        return {**answer(p), "candidates": [
            entry("資料の場所を書く", targetKind="instruction", target="AGENTS.md"),
            entry("資料の場所を書く。", targetKind="instruction", target="AGENTS.md"),
            entry("日時も併記する", targetKind="self_note", target="profile/me.md"),
            entry("節の見出しを合わせる", targetKind="action", target=ACTION)]}
    offline(monkeypatch, respond)
    cfg.vault.actions.proposal_block.max_items = 1
    initial = run(cfg)
    rec = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")
    assert initial["discardedDuplicates"] == 1 and len(rec["candidates"]) == 3
    assert [r.get("proposalId") for r in rec["candidates"]] == ["P-20261108-01", None, None]
    assert duplicate(rec["candidates"][0], respond({"baton": {"items": []}})["candidates"][1])
    age(action)
    action.write_bytes(action.read_bytes().replace(b"> - [ ]", b"> - [-]"))
    age(action)
    monday = DAY + timedelta(weeks=2)
    diary(vault, monday, body=f"[[{ACTION}]]")
    next_week = build_ai_dreams(cfg, week="2026-W47", now=NEXT + timedelta(weeks=1))
    assert next_week["complete"]
    # A reviewed proposal is not resurrected on the same source week.
    age(Path(initial["weeks"][0]["notePath"]))
    run(cfg)
    assert b"P-20261108-01" not in action.read_bytes()


def test_recover_pending_transaction_and_guard_concurrent_edit(tmp_path, monkeypatch):
    cfg, _, action = prepare(tmp_path)
    offline(monkeypatch, answer)
    original = ai_dream_proposals.Proposals._finish
    def crash(self, intent):
        raise OSError("simulated interruption after atomic Action replacement")
    monkeypatch.setattr(ai_dream_proposals.Proposals, "_finish", crash)
    with pytest.raises(OSError, match="interruption"):
        run(cfg)
    state = cfg.processes.state_root / "ai-dreams"
    assert (state / "proposal-edit.json").is_file() and not (state / "proposals.json").exists()
    monkeypatch.setattr(ai_dream_proposals.Proposals, "_finish", original)
    run(cfg)
    assert not (state / "proposal-edit.json").exists() and len(read(state / "proposals.json")["pending"]) == 1
    assert action.read_bytes().count(b"P-20261108-01") == 1
    action.write_bytes(action.read_bytes().replace(b"> - [ ]", b"> - [x]"))
    age(action)
    replace = ai_dream_proposals._replace_if_unchanged
    def race(path, content, seen):
        path.write_bytes(path.read_bytes() + b"concurrent change\r\n")
        return replace(path, content, seen)
    monkeypatch.setattr(ai_dream_proposals, "_replace_if_unchanged", race)
    result = build_ai_dreams(cfg, week="2026-W44", now=NEXT)
    assert not result["complete"] and len(read(state / "proposals.json")["pending"]) == 1
    assert action.read_bytes().endswith(b"concurrent change\r\n")
    assert b"DONE (" not in action.read_bytes()


@pytest.mark.parametrize("destination", [ACTION, ACTION + ".md", f"notes/actions/2026/{ACTION}.md"])
def test_existing_foreign_checkboxes_survive_id_collisions(tmp_path, monkeypatch, destination):
    cfg, _, action = prepare(tmp_path, max_pending_proposals=2)
    cfg.vault.dreams.target_action = destination
    original = action.read_bytes()
    foreign = "> [!ai-proposal] 未確認の差分案（1件）\r\n> - [ ] Another task（P-20261108-01）\r\n"
    action.write_bytes(original.replace(b"\r\n## 1. Goal", foreign.encode() + b"\r\n## 1. Goal"))
    age(action)
    offline(monkeypatch, answer)
    note = run(cfg)["weeks"][0]
    assert "P-20261108-02" in Path(note["notePath"]).read_text(encoding="utf-8")
    content = action.read_bytes()
    assert content.count(b"P-20261108-01") == 1 and content.count(b"P-20261108-02") == 1
    assert b"Another task" in content


def test_empty_callout_and_custom_frontmatter_with_inline_comment(tmp_path, monkeypatch):
    cfg, _, action = prepare(tmp_path)
    cfg.vault.review_status.key = "review"
    source = action.read_bytes().replace(b"reviewStatus: accepted", b"'review': 'previous # value'  # keep")
    action.write_bytes(source)
    age(action)
    offline(monkeypatch, answer)
    run(cfg)
    assert b"""'review': "unreviewed"  # keep""" in action.read_bytes()
    # The reviewer deletes the only checkbox but leaves the callout header in place.
    action.write_bytes(b"".join(s for s in action.read_bytes().splitlines(True) if not s.startswith(b"> - [ ]")))
    age(action)
    build_ai_dreams(cfg, week="2026-W44", now=NEXT)
    assert b"ai-proposal" not in action.read_bytes()
    assert b"'review'" in action.read_bytes()


def test_recently_active_conversation_defers_action_changes(tmp_path, monkeypatch):
    from test_ai_dailies import S1, main_conversation, write_transcript

    cfg, vault, action = prepare(tmp_path)
    rows = main_conversation(vault)
    rows[-2]["timestamp"] = (NEXT - timedelta(minutes=10)).isoformat()
    write_transcript(tmp_path, S1, rows)
    original = action.read_bytes()
    offline(monkeypatch, answer)
    report = run(cfg)
    assert not report["complete"] and any("recently active" in w for w in report["warnings"])
    assert action.read_bytes() == original


def test_rejected_candidate_dropped_before_next_publication(tmp_path, monkeypatch):
    cfg, vault, action = prepare(tmp_path)
    offline(monkeypatch, answer)
    run(cfg)
    action.write_bytes(action.read_bytes().replace(b"> - [ ]", b"> - [-]"))
    age(action)
    diary(vault, DAY + timedelta(weeks=1))
    report = build_ai_dreams(cfg, week="2026-W46", now=NEXT)
    assert report["discardedRejected"] == 1
    record = read(cfg.processes.data_root / "ai-dreams/records/2026/2026-W46.json")
    assert record["candidates"] == [] and b"ai-proposal" not in action.read_bytes()


def test_mixed_line_endings_and_aliased_frontmatter(tmp_path, monkeypatch):
    cfg, _, path = prepare(tmp_path)
    mixed = path.read_bytes().replace(b"Keep this paragraph.\r\n", b"Keep this paragraph.\n")
    path.write_bytes(mixed)
    age(path)
    offline(monkeypatch, answer)
    run(cfg)
    assert b"## 1. Goal\r\nKeep this paragraph.\n## 2. Gaps & Actions\r\n" in path.read_bytes()
    # A scalar alias points at the source node's YAML marks. Never rewrite its unrelated anchor.
    changed = path.read_bytes().replace(b"status: InProgress", b"status: &status InProgress")
    changed = changed.replace(b'reviewStatus: "unreviewed"', b"reviewStatus: *status")
    path.write_bytes(changed)
    age(path)
    from tkn_genai_chat_note.ai_dream_proposals import Block, BlockError
    block = Block.read(changed, cfg.vault.actions.proposal_block)
    with pytest.raises(BlockError, match="safely"):
        block.set_key("reviewStatus", "unreviewed")
    assert path.read_bytes() == changed


@pytest.mark.parametrize("legacy", [False, True])
def test_edited_acceptance_reaches_tasks_log_ledger_and_next_baton(tmp_path, monkeypatch, legacy):
    cfg, vault, action = prepare(tmp_path)
    calls = offline(monkeypatch, answer)
    run(cfg)
    state = cfg.processes.state_root / "ai-dreams/proposals.json"
    pending = read(state)
    pid, = pending["pending"]
    item = pending["pending"][pid]
    original = f"> - [ ] {item['content']}（{pid}）"
    edited = "設定を読む前に版番号をログに出力する。"
    if legacy:
        item.pop("expectedEffect")
        item["text"] = item.pop("changeSummary")
        item["content"] = item["target"] + "に" + item["text"]
        state.write_text(json.dumps(pending), encoding="utf-8")
        checked = f"> - [x] {edited}\r\n>     - 根拠：日記／{pid}"
    else:
        checked = f"> - [x] {edited}（{pid}）"
    action.write_bytes(action.read_bytes().replace(original.encode(), checked.encode()))
    age(action)
    build_ai_dreams(cfg, week="2026-W44", now=NEXT)
    text = action.read_text(encoding="utf-8-sig")
    tasks, log = text.split("## 3. Log")
    assert f"- [ ] {edited}\n" in tasks
    assert f"- DONE (tkn-genai-chat-note): 作業の項目に追加（{pid}） {edited}\n" in log
    assert original not in text and "資料の場所を書く" not in text
    ledger = cfg.processes.data_root / "ai-dreams/judgments.jsonl"
    decision = read(ledger)
    assert decision["status"] == "accepted" and decision["text"] == decision["content"] == edited
    next_monday = NEXT + timedelta(weeks=1)
    diary(vault, next_monday.date())
    report = build_ai_dreams(cfg, week="2026-W48", now=next_monday + timedelta(weeks=1),
                             dry_run=True, no_proposals=True)
    assert report["complete"]
    pa, = calls[-1][2]["baton"]["items"]
    assert pa["id"] == "PA1" and pa["text"] == edited and pa["changeSummary"] == edited


def test_accepted_task_inserted_before_pending_decisions_subsection(tmp_path, monkeypatch):
    cfg, _, action = prepare(tmp_path)
    action.write_bytes(codecs.BOM_UTF8 + (
        b"---\r\ntitle: 'Original'\r\nstatus: InProgress\r\nreviewStatus: accepted\r\n"
        b"updated: yesterday\r\n---\r\n\r\n## 2. Gaps & Actions\r\n\r\n"
        b"- [ ] Existing task\r\n\r\n### \xe5\x88\xa4\xe6\x96\xad\xe5\xbe\x85\xe3\x81\xa1\r\n\r\n"
        b"- [ ] Pending decision\r\n\r\n## 3. Log\r\n"
    ))
    age(action)
    offline(monkeypatch, answer)
    assert run(cfg)["complete"]
    pid, = read(cfg.processes.state_root / "ai-dreams/proposals.json")["pending"]
    action.write_bytes(action.read_bytes().replace(b"> - [ ]", b"> - [x]"))
    age(action)
    assert build_ai_dreams(cfg, week="2026-W44", now=NEXT + timedelta(days=1))["complete"]
    text = action.read_text(encoding="utf-8-sig")
    assert text.index("- [ ] AGENTS.md に 資料の場所を書く") < text.index("### 判断待ち")
    assert pid in text


def test_flow_frontmatter_rejected_and_unicode_separators_preserved(tmp_path, monkeypatch):
    cfg, vault, action = prepare(tmp_path / "flow")
    flow = b"---\n{title: Original, status: InProgress}\n---\n\n## 2. Gaps & Actions\n"
    action.write_bytes(flow)
    age(action)
    offline(monkeypatch, answer)
    res = run(cfg)
    assert not res["complete"] and action.read_bytes() == flow

    cfg2, _, action2 = prepare(tmp_path / "sep")
    sep = (
        "---\ntitle: 'Original'\nstatus: InProgress\nreviewStatus: accepted\n"
        "updated: old\n---\n\nKeep\u2028line\u0085here.\n"
    )
    action2.write_bytes(sep.encode("utf-8"))
    age(action2)
    assert run(cfg2)["complete"]
    updated = action2.read_text(encoding="utf-8")
    assert "Keep\u2028line\u0085here." in updated


def test_deferred_weekly_note_does_not_commit_action_proposals(tmp_path, monkeypatch):
    cfg, _, action = prepare(tmp_path)
    before = action.read_bytes()
    offline(monkeypatch, answer)
    monkeypatch.setattr("tkn_genai_chat_note.ai_dreams.WeeklyNotes.publish", lambda *a, **k: False)
    res = run(cfg)
    assert res["weeks"][0]["note"] == "deferred"
    assert action.read_bytes() == before
    state = cfg.processes.state_root / "ai-dreams/proposals.json"
    assert not state.exists()


def test_active_conversation_rechecked_before_publish(tmp_path, monkeypatch):
    cfg, _, action = prepare(tmp_path)
    before = action.read_bytes()
    active_set: set[str] = set()
    monkeypatch.setattr(ai_dream_proposals, "active_action_paths", lambda *a, **k: set(active_set))

    def activate_during_generation(payload):
        active_set.add(action.relative_to(cfg.vault.root).as_posix().casefold())
        return answer(payload)

    offline(monkeypatch, activate_during_generation)
    res = run(cfg)
    assert not res["complete"] and action.read_bytes() == before
    assert any("recently active conversation" in w for w in res["warnings"])


def test_monday_collected_approval_enters_baton_immediately_and_graduates(tmp_path, monkeypatch):
    cfg, vault, action = prepare(tmp_path)
    first_monday = NEXT - timedelta(days=7)
    age(action, now=first_monday)
    offline(monkeypatch, answer)
    assert run(cfg, now=first_monday)["complete"]
    action.write_bytes(action.read_bytes().replace(b"> - [ ]", b"> - [x]"))
    age(action, now=NEXT)
    w46_day = DAY + timedelta(weeks=1)
    w47_day = DAY + timedelta(weeks=2)
    diary(vault, w46_day, "Codex", "W46の観察")
    diary(vault, w47_day, "Codex", "W47の観察")
    calls = offline(monkeypatch, answer)
    # Normal Monday run (2026-11-16): collects W45 approval and immediately builds W46.
    w46 = build_ai_dreams(cfg, week="2026-W46", now=NEXT)
    assert w46["complete"]
    w46_baton = calls[0][2]["baton"]
    assert any(i["id"] == "PA1" for i in w46_baton["items"])
    assert any(a["target"] == "AGENTS.md" for a in w46_baton["accepted"])
    assert w46.get("discardedItems", 0) >= 1
    assert not read(cfg.processes.state_root / "ai-dreams/proposals.json")["pending"]
    # Next Monday run (2026-11-23): PA1 already checked in W46 graduates from PA baton,
    # while accepted-task deduplication still prevents reissuing the same candidate.
    w47 = build_ai_dreams(cfg, week="2026-W47", now=NEXT + timedelta(weeks=1))
    assert w47["complete"]
    w47_baton = calls[-1][2]["baton"]
    assert not any(i["id"].startswith("PA") for i in w47_baton["items"])
    assert w47.get("discardedDuplicates", 0) == 1
    # Week after next (W48): graduated PA1 must stay graduated and never return.
    w48_day = DAY + timedelta(weeks=3)
    diary(vault, w48_day, "Codex", "W48の観察")
    w48 = build_ai_dreams(cfg, week="2026-W48", now=NEXT + timedelta(weeks=2))
    assert w48["complete"]
    assert not any(i["id"].startswith("PA") for i in calls[-1][2]["baton"]["items"])


def test_judgments_unicode_separator_unreadable_activity_and_reconciled_ids(tmp_path, monkeypatch):
    from tkn_genai_chat_note.ai_dream_history import latest_judgments

    ledger = tmp_path / "judgments.jsonl"
    row = {"id": "P-20261108-01", "status": "rejected", "reason": "line1\u2028line2",
           "targetKind": "instruction", "target": "AGENTS.md", "text": "x", "judgedAt": "2026-11-09T09:00:00+09:00"}
    ledger.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    loaded = latest_judgments(ledger)
    assert loaded["P-20261108-01"]["reason"] == "line1\u2028line2"

    cfg, vault, action = prepare(tmp_path / "unreadable")
    before = action.read_bytes()
    offline(monkeypatch, answer)

    def fail_activity(config, now, *, unreadable=None):
        if unreadable is not None:
            unreadable.append("sharing violation")
        return set()

    monkeypatch.setattr(ai_dream_proposals, "active_action_paths", fail_activity)
    res = run(cfg)
    assert not res["complete"] and action.read_bytes() == before
    assert any("recent chat activity unreadable" in w for w in res["warnings"])

    cfg2, vault2, action2 = prepare(tmp_path / "reconcile")
    before2 = action2.read_bytes()
    offline(monkeypatch, answer)
    monkeypatch.setattr(ai_dream_proposals.Proposals, "commit_publish", lambda self, prepared: set())
    res2 = run(cfg2)
    note_text = Path(res2["weeks"][0]["notePath"]).read_text(encoding="utf-8")
    assert action2.read_bytes() == before2
    assert "P-20261108-01" not in note_text


def test_blank_line_inside_proposal_block_is_rejected_as_broken_not_dismissed(tmp_path, monkeypatch):
    cfg, vault, action = prepare(tmp_path)

    def two_candidates(payload):
        out = answer(payload)
        out["candidates"].append({
            "changeSummary": "別の確認手順を追記する",
            "expectedEffect": "手戻りが減る。",
            "targetKind": "instruction",
            "target": "CLAUDE.md",
            "priorId": None,
            "diaryIds": ["D1"],
            "evidenceIds": [],
        })
        return out

    offline(monkeypatch, two_candidates)
    assert run(cfg)["complete"]
    # User accidentally inserts a blank line between the two items and checks the second item.
    text = action.read_text(encoding="utf-8")
    assert "P-20261108-01" in text and "P-20261108-02" in text
    broken = text.replace("> - [ ] CLAUDE.md", "\n> - [x] CLAUDE.md", 1)
    assert broken != text
    action.write_text(broken, encoding="utf-8")
    age(action)
    before = action.read_bytes()

    res = build_ai_dreams(cfg, week="2026-W46", now=NEXT + timedelta(days=7))
    assert not res["complete"]
    assert action.read_bytes() == before
    assert any("broken proposal block boundary" in w for w in res["warnings"])
    ledger = cfg.processes.data_root / "ai-dreams/judgments.jsonl"
    assert not ledger.exists() or "P-20261108-02" not in ledger.read_text(encoding="utf-8")


def test_old_rejection_outside_eight_week_window_blocks_reissue(tmp_path, monkeypatch):
    cfg, vault, action = prepare(tmp_path)
    ledger = cfg.processes.data_root / "ai-dreams/judgments.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    # Rejected 10 weeks before W45 (outside the 8-week prompt baton window).
    old_event = {
        "id": "P-20260830-01",
        "kind": "task",
        "targetKind": "instruction",
        "target": "AGENTS.md",
        "text": "AGENTS.md に 資料の場所を書く。効果：誤った索引を開く回数が減る。",
        "changeSummary": "資料の場所を書く",
        "proposedChangeSummary": "資料の場所を書く",
        "week": "2026-W35",
        "issuedAt": "2026-08-31T05:00:00+09:00",
        "status": "rejected",
        "reason": "別ファイルで管理する",
        "judgedAt": "2026-09-01T09:00:00+09:00",
        "action": action.relative_to(vault).as_posix(),
        "diaries": ["20261104 Codex"],
    }
    ledger.write_text(json.dumps(old_event, ensure_ascii=False) + "\n", encoding="utf-8")
    calls = offline(monkeypatch, answer)
    res = run(cfg)
    assert res["complete"]
    # Not included in the 8-week prompt baton, yet still blocked from re-issuance.
    assert calls[0][2]["baton"]["rejected"] == []
    assert res.get("discardedRejected", 0) == 1
    assert "P-20261108-01" not in action.read_text(encoding="utf-8")


def test_post_enumeration_source_notes_defer_action_edits(tmp_path, monkeypatch):
    from tkn_genai_chat_note import ai_dream_evidence

    cfg, vault, action = prepare(tmp_path)
    before = action.read_bytes()

    def enumerate_with_note(source, **kwargs):
        source.notes.append({"location": "app", "reason": "folder-unlisted", "path": "projects/locked"})
        return iter(())

    monkeypatch.setattr(ai_dream_evidence, "conversation_files", enumerate_with_note)
    offline(monkeypatch, answer)
    res = run(cfg)
    assert not res["complete"]
    assert action.read_bytes() == before
    assert any("folder-unlisted" in w for w in res["warnings"])



