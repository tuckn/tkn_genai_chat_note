"""Offline weekly regressions for provenance, planning and bounded calls."""

import json
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest
from test_ai_dailies import NOW, record, result, use
from test_ai_dream_grounding import plan, source
from test_ai_dream_signals import configured, entry
from test_ai_dreams import DAY, NEXT, S1, WEEK, answer, diary, offline, read
from test_ai_memories import memories, model, op, project, refresh, run

from tkn_genai_chat_note import ai_dream_inventory
from tkn_genai_chat_note.ai_dailies import build_ai_dailies
from tkn_genai_chat_note.ai_daily_context import dream_headings
from tkn_genai_chat_note.ai_daily_generation import DailyProfile
from tkn_genai_chat_note.ai_dream_evidence import WeekEvidence
from tkn_genai_chat_note.ai_dream_generation import _supports_event, validate
from tkn_genai_chat_note.ai_dream_input import WeekMetrics
from tkn_genai_chat_note.ai_memories import MemoryPlan, dump
from tkn_genai_chat_note.process_settings import (
    MEMORY_STAGING,
    AiDailySettings,
    AiDreamsLocation,
    AiMemoriesLocation,
    DreamsSettings,
    MemorySourceSettings,
    NotesSettings,
)
from tkn_genai_chat_note.runtime import PipelineError


def test_merge_followed_by_update_resolves_inherited_hash(tmp_path):
    planner = plan(tmp_path)
    inputs = {"D1": dict(link="日記", body="線", agent="Codex")}
    source_op = op("色", sourceIds=["S1"], chatIds=[], diaryIds=[])
    assert not planner._operation(source_op, {}, {}, {"S1": source()})
    original = planner.notes.pop("N1")
    # Simulate an existing fact with a source fingerprint, eligible for a merge.
    original["meta"]["memoryKind"] = "fact"
    planner.notes["M1"] = original
    assert not planner._operation(op("線", chatIds=[]), inputs, {}, {})
    survivor = planner.notes.pop("N2")
    planner.notes["M2"] = survivor
    assert not planner._operation(op("線", op="merge", target="M2", mergeFrom=["M1"], chatIds=[]), inputs, {}, {})
    assert original["meta"]["memoryStatus"] == "retired"
    retired = planner.files[original["name"]]
    # Read the saved files again, as a later week would. The ordering of M IDs may change.
    reloaded = MemoryPlan(planner.config, DAY + timedelta(weeks=1), NEXT, [], planner.files, planner.ownership)
    reloaded.generator = "test"
    reloaded.dream = "[[2026-W46 AI]]"
    target = next(k for k, n in reloaded.notes.items() if n["name"] == survivor["name"])
    update = op("新しい表現", op="update", target=target, sourceIds=["S1"], chatIds=[], diaryIds=[])
    assert not reloaded._operation(update, {}, {}, {"S1": source()})
    assert reloaded.notes[target]["meta"]["title"] == "新しい表現"
    assert original["name"] not in reloaded.files
    assert reloaded.before[original["name"]] == retired
    # A human decision must still outrank a matching live fingerprint.
    prior = next(n for k, n in reloaded.notes.items() if k != target)
    prior["meta"]["memoryStatus"] = "rejected"
    assert reloaded._operation(source_op, {}, {}, {"S1": source()}) == "closed memory"


def test_failed_lookup_preserves_fourth_call_for_organize(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)
    stages = []

    def reply(p):
        if "baton" in p:
            response = answer(p)
            if "rawExcerpts" in p:
                stages.append("raw")
            else:
                stages.append("extract")
                response["drilldownRequests"] = [dict(sessionId=S1, reason="missing.md")]
            return response
        if "toc" in p:
            stages.append("lookup")
            return {"requests": 17}
        stages.append("organize")
        assert any(k.startswith("R") for k in p["excerpts"])
        return model([op(chatIds=[])])(p)

    offline(monkeypatch, reply)
    report = run(cfg)
    assert report["complete"] and report["modelCalls"] == 4
    assert stages == ["extract", "raw", "lookup", "organize"]
    assert len(memories(folder)) == 1
    assert any("lookup failed" in w for w in report["weeks"][0]["warnings"])


def test_explicit_origin_has_priority_over_short_citation():
    brief = {"app": "codex", "sessionId": S1}
    diary = {"date": str(DAY), "citations": [brief, {**brief, "sourceId": "desk"}]}
    event = {"evidenceId": f"codex/laptop/{S1}@000000000000#L7", "time": f"{DAY}T10:00:00+09:00"}
    assert not _supports_event(diary, event)
    diary["citations"].reverse()
    assert not _supports_event(diary, event)
    diary["citations"].append({**brief, "sourceId": "laptop"})
    assert _supports_event(diary, event)
    diary["citations"] = [brief, {**brief, "app": "claude-code", "sourceId": "desk"}]
    assert _supports_event(diary, event)


@pytest.mark.parametrize(
    ("weekly", "expected"),
    [
        ("AI.md", ["[[weeks/2026/W45/AI]]", "[[weeks/2026/W46/AI]]"]),
        ("W{isoweek:02d}.md", ["[[weeks/2026/W45/W45]]", "[[weeks/2026/W46/W46]]"]),
        ("{isoyear}-W{isoweek:02d} AI.md", ["[[2026-W45 AI]]", "[[2026-W46 AI]]"]),
    ],
)
def test_two_weeks_resolve_both_diary_and_week_links(tmp_path, monkeypatch, weekly, expected):
    cfg, folder = project(tmp_path)
    cfg.notes.ai_dreams = AiDreamsLocation(dir="weeks/{isoyear}/W{isoweek:02d}", filename=weekly)
    cfg.notes.ai_dailies = AiDailySettings(dir="days/{date:%Y}", filename="{date:%m%d}.md")
    offline(monkeypatch, model([op()]))
    for i in range(2):
        day = DAY + timedelta(weeks=i)
        path = cfg.notes.root / cfg.notes.ai_dailies.relative_path(day)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntype: aiDaily\nagent: Codex\n---\n\n記録（Codex {S1}）", encoding="utf8")
        assert run(cfg, week=f"2026-W{45 + i}", now=NEXT + timedelta(weeks=i))["complete"]
    (note,) = memories(folder).values()
    assert note["aiDreams"] == expected
    assert note["aiDailies"] == ["[[days/2026/1104]]", "[[days/2026/1111]]"]


@pytest.mark.parametrize("same_verdict", [False, True])
def test_peer_evidence_remains_scoped_to_its_project(tmp_path, monkeypatch, same_verdict):
    cfg = configured(tmp_path)
    cfg.notes.dreams = DreamsSettings(project_files=["README.md"])
    items = []
    for name in ["one", "two"]:
        work = tmp_path / name
        work.mkdir()
        (work / "README.md").write_text(f"# {name}\n色の指定方法", encoding="utf8")
        row = entry(tmp_path, work, "描画", "図の色を確認する", 1100000000)
        items.append({**row, "name": "描画", "description": "共通", "evidence": []})
    path = cfg.processes.data_root / f"ai-dailies/memory/changes/2026/{DAY}-claude-code.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(dict(schemaVersion="1.0.0", date=str(DAY), app="claude-code", changes=items)), encoding="utf8"
    )

    def reply(payload):
        result = model([])(payload)
        if "inventory" in result:
            for item, change in zip(result["inventory"], payload["changes"], strict=True):
                key = next(k for k, r in payload["excerpts"].items() if r["title"].startswith(change["project"] + " "))
                item.update(category="already", recordOnly=False, evidence=[key])
            if not same_verdict:
                result["inventory"][1].update(category="share", evidence=[])
        return result

    offline(monkeypatch, reply)
    assert run(cfg)["complete"]
    a, b = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")["memoryInventory"]
    assert a["category"] == b["category"] == "already"
    assert "one" in a["evidence"][0] and a["evidence"] != b["evidence"]
    if same_verdict:
        assert "two" in b["evidence"][0] and "one" not in b["evidence"][0]
    else:
        assert "代表 S1" in b["evidence"][0] and "代表 S1" in b["reason"]


def test_only_bounded_relevant_summaries_but_all_notes_block_duplicates(tmp_path, monkeypatch):
    limit = 12000
    cfg, folder = project(tmp_path, max_input_chars=limit)
    folder.mkdir(parents=True)
    for i in range(180):
        status = "open" if i < 2 else "retired"
        title = {0: "active", 1: "active-other", 2: "作業の場所", 179: "invisible"}.get(i, f"archive{i}")
        meta = dict(
            type="aiMemory",
            title=title,
            description=title + " " + "x" * 300,
            memoryKind="candidate",
            memoryStatus=status,
            noteId=f"id{i}",
            aiDreams=["[[2026-W44 AI]]"],
        )
        (folder / f"{i:03d}.md").write_bytes(dump(meta, "\n## 内容\n\n別の記憶\n"))
    before = {p: p.read_bytes() for p in folder.glob("*.md")}

    def reply(payload):
        if "memories" in payload:
            selected = payload["memories"]
            assert set(selected) == {"M1", "M2", "M3"}
            assert all("body" not in summary for summary in selected.values())
        if "toc" in payload:
            return {"requests": ["M3", "M180"]}
        if "excerpts" in payload:
            assert "M3" in payload["excerpts"] and "M180" not in payload["excerpts"]
        return model([op("invisible")])(payload)

    calls = offline(monkeypatch, reply)
    assert run(cfg)["complete"]
    assert len(calls) == 3 and all(len(prompt) <= limit for _, prompt, _ in calls)
    assert memories(folder).keys() == before.keys()
    assert all(p.read_bytes() == data for p, data in before.items())
    record = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")
    assert record["memoryOperations"][0]["reason"] == "closed memory"


def test_many_open_summaries_rank_the_relevant_ones_within_budget():
    from tkn_genai_chat_note.ai_daily_input import compact
    from tkn_genai_chat_note.ai_dream_inventory import _memory_summaries

    notes = {f"M{i}": dict(status="open", title="別件", kind="fact", description="長い説明" * 100) for i in range(150)}
    notes["M149"]["title"] = "関連する手順"
    result = _memory_summaries(notes, "今回に関連する手順", 1200)
    assert "M149" in result and len(result) < len(notes)
    assert len(compact(result)) - 2 <= 1200
    assert not _memory_summaries(notes, "関連する手順", 10)


def test_diary_survives_disappearing_optional_index(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    folder.mkdir(parents=True)
    cfg.processes.ai_dailies.use_ai = True
    index = folder / MEMORY_STAGING
    index.write_text("## candidate\n", encoding="utf8")
    original = Path.read_text

    def disappear(path, *args, **kwargs):
        if path == index and index.exists():
            index.unlink()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", disappear)
    offline(monkeypatch)
    report = build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=True)
    assert not index.exists()
    assert report["complete"] and report["days"][0]["note"] == "would-create"
    assert dream_headings(cfg.notes, DAY) == ""


def test_rebuilding_past_week_only_adds_links_to_newer_memory(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    diary(cfg.notes.root, DAY + timedelta(weeks=1), body=f"最新の根拠（Codex {S1}）")
    offline(monkeypatch, model([op("入口", destination="現在の文書"), op("線", "tendency")]))
    assert run(cfg, week="2026-W46")["complete"]
    paths = sorted(memories(folder))
    for path in paths:
        path.write_bytes(path.read_bytes().replace(b"reviewStatus: unreviewed", b"reviewStatus: reviewed"))
    before = memories(folder)
    bodies = {p: p.read_bytes().split(b"---\n", 2)[2] for p in paths}

    def reply(payload):
        operations = []
        if "excerpts" in payload:
            ids = {v["title"]: k for k, v in payload["memories"].items()}
            operations = [
                op("入口", conclusion="古い手順", description="以前の説明", destination="古い文書"),
                op("別の題", op="update", target=ids["入口"]),
                op("線", op="promote", target=ids["線"]),
                op("線", "tendency", op="retire", target=ids["線"]),
            ]
        return model(operations)(payload)

    offline(monkeypatch, reply)
    assert run(cfg, now=NEXT + timedelta(days=1))["complete"]
    after = memories(folder)
    assert before.keys() == after.keys()
    for p, meta in after.items():
        assert p.read_bytes().split(b"---\n", 2)[2] == bodies[p]
        assert meta["aiDreams"] == ["[[2026-W46 AI]]", "[[2026-W45 AI]]"]
        assert meta["aiDailies"] == ["[[20261111 Codex]]", "[[20261104 Codex]]"]
        assert meta == {
            **before[p],
            "aiDreams": meta["aiDreams"],
            "aiDailies": meta["aiDailies"],
            "updated": meta["updated"],
        }
    assert (folder / MEMORY_STAGING).read_text(encoding="utf8").count("（2026-W46）") == 2
    journal = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")
    reasons = [e["reason"] for e in journal["memoryOperations"]]
    assert reasons == ["newer evidence: links only"] * 3 + ["protected retirement"]
    refresh(cfg)
    assert run(cfg, now=NEXT + timedelta(days=2))["complete"]
    assert memories(folder) == after  # No additional link, so leave updated alone too.


def test_rebuilding_a_week_keeps_the_memories_it_placed(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    operations = [op("入口"), op("線", "tendency")]
    offline(monkeypatch, model(operations))
    assert run(cfg)["complete"]
    note = cfg.notes.root / f"ai-dreams/2026/{WEEK} AI.md"
    journal = cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json"
    placed = read(journal)["memoryChanges"]
    links = [f"[[{p.stem}]]" for p in sorted(memories(folder))]
    assert len(links) == 2 and all(link in note.read_text(encoding="utf8") for link in links)
    assert [c["action"] for c in placed] == ["追加", "追加"]

    def reworded(payload):
        response = model(operations)(payload)
        return {**response, "description": "週の記録を書き直した。"} if "baton" in payload else response

    # The rebuild finds both notes in place and adds none. They are still what the week placed.
    refresh(cfg)
    offline(monkeypatch, reworded)
    assert run(cfg, no_cache=True)["weeks"][0]["note"] == "rebuilt"
    assert len(memories(folder)) == 2
    text = note.read_text(encoding="utf8")
    assert "週の記録を書き直した。" in text and all(link in text for link in links)
    assert read(journal)["memoryChanges"] == placed
    # A note the person removed since is no longer listed.
    removed = next(p for p, meta in memories(folder).items() if meta["memoryKind"] == "tendency")
    removed.unlink()
    refresh(cfg)
    offline(monkeypatch, model([]))
    assert run(cfg)["complete"]
    text = note.read_text(encoding="utf8")
    assert f"[[{removed.stem}]]" not in text and sum(link in text for link in links) == 1


@pytest.mark.parametrize("file_hash", [True, False])
def test_fresh_rebuild_replaces_only_the_open_unedited_memories_the_week_added(tmp_path, monkeypatch, file_hash):
    cfg, folder = project(tmp_path)
    first_ops = [op("入口"), op("線", "tendency"), op("色", "fact"), op("型", "fact"), op("名", "fact")]
    offline(monkeypatch, model(first_ops))
    assert run(cfg)["complete"]
    hashes = cfg.processes.state_root / "ai-dreams/memory-ownership.json"
    if not file_hash:
        # Notes written before the whole-file hash was kept are judged by their Frontmatter.
        saved = read(hashes)
        assert all(item.pop("fileHash") for item in saved.values())
        hashes.write_text(json.dumps(saved), encoding="utf8")
    first = memories(folder)
    by_title = {meta["title"]: path for path, meta in first.items()}
    # A person edits one note and decides another. Both stay through a fresh build.
    edited = by_title["線"]
    edited.write_text(edited.read_text(encoding="utf8") + "\n本人のメモ\n", encoding="utf8")
    decided = by_title["色"]
    decided.write_text(
        decided.read_text(encoding="utf8").replace("memoryStatus: open", "memoryStatus: rejected"), encoding="utf8"
    )
    # A change to the Frontmatter alone is a person's hand too.
    tagged = by_title["型"]
    tagged.write_text(tagged.read_text(encoding="utf8").replace("tags: []", "tags: [mine]"), encoding="utf8")
    # So is a new title, which an older note without the whole-file hash shows only by its file name.
    renamed = by_title["名"]
    renamed.write_text(renamed.read_text(encoding="utf8").replace('title: "名"', 'title: "新しい名"'), encoding="utf8")
    gone = by_title["入口"]
    # A plain rebuild that refreshes the notes keeps the person's changes recognized.
    refresh(cfg)
    offline(monkeypatch, model(first_ops))
    assert run(cfg, no_cache=True)["complete"]
    assert "mine" in tagged.read_text(encoding="utf8")
    marks = read(hashes)
    assert marks[first[tagged]["noteId"]].get("handEdited") and marks[first[renamed]["noteId"]].get("handEdited")
    before = gone.read_bytes()
    refresh(cfg)
    calls = offline(monkeypatch, model([op("索引", "candidate")]))
    preview = run(cfg, dry_run=True, fresh=True, no_cache=True)
    assert preview["weeks"][0]["wouldRemoveMemories"] == [gone.name] and gone.exists()
    assert "removedMemories" not in preview["weeks"][0]
    # The model is not shown the note it would otherwise see and match.
    shown = [p["memories"] for _, _, p in calls if "memories" in p]
    assert shown and all("入口" not in json.dumps(m, ensure_ascii=False) for m in shown)
    preview_index = Path(preview["reportPath"]).parent / "notes/ai-memories" / MEMORY_STAGING
    assert gone.stem not in preview_index.read_text(encoding="utf8")

    refresh(cfg)
    report = run(cfg, fresh=True, no_cache=True)
    assert report["complete"] and report["weeks"][0]["removedMemories"] == [gone.name]
    after = memories(folder)
    titles = {meta["title"] for meta in after.values()}
    assert not gone.exists() and {"線", "色", "型", "索引"} <= titles and len(after) == 5
    backup = next((cfg.processes.state_root / "ai-dreams/removed").rglob(gone.name))
    assert backup.read_bytes() == before
    text = (cfg.notes.root / f"ai-dreams/2026/{WEEK} AI.md").read_text(encoding="utf8")
    assert f"[[{gone.stem}]]" not in text
    assert gone.stem not in (folder / MEMORY_STAGING).read_text(encoding="utf8")
    ownership = read(cfg.processes.state_root / "ai-dreams/memory-ownership.json")
    assert first[gone]["noteId"] not in ownership


def test_fresh_needs_memory_output_and_profile_must_exist(tmp_path, monkeypatch):
    cfg, _ = project(tmp_path)
    offline(monkeypatch, model([]))
    with pytest.raises(PipelineError, match="--fresh"):
        run(cfg, fresh=True, no_memories=True)
    with pytest.raises(PipelineError, match="one week at a time"):
        run(cfg, fresh=True, weeks=2)
    with pytest.raises(PipelineError, match="unknown GenAI profile"):
        run(cfg, profile="no-such-profile")


def test_profile_option_outranks_the_configured_weekly_profile(tmp_path, monkeypatch):
    cfg, _ = project(tmp_path)
    base = cfg.genai_profiles[cfg.generation.genai_profile]
    cfg.genai_profiles["other"] = base.model_copy(
        update={"bridge": base.bridge.model_copy(update={"model": "other-model"})}
    )
    cfg.processes.ai_dreams.genai_profile = cfg.generation.genai_profile
    calls = offline(monkeypatch, model([]))
    assert run(cfg, dry_run=True, profile="other")["complete"]
    assert calls and all(profile.model == "other-model" for profile, _, _ in calls)


@pytest.mark.parametrize("later", ["M1", "M2"])
def test_past_merge_protects_both_sides(tmp_path, later):
    planner = plan(tmp_path)
    inputs = {"D1": dict(link="日記", body="線", agent="Codex")}
    for i, title in enumerate(["点", "線"], 1):
        assert not planner._operation(op(title, "fact", chatIds=[]), inputs, {}, {})
        planner.notes[f"M{i}"] = planner.notes.pop(f"N{i}")
    planner.notes[later]["week"] = "2026-W46"
    before = dict(planner.files)
    merge = op("点", "fact", op="merge", target="M1", mergeFrom=["M2"], chatIds=[])
    assert planner._operation(merge, inputs, {}, {})
    assert planner.files == before


def test_model_cannot_target_or_merge_omitted_open_notes(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    offline(monkeypatch, model([op("A", "fact"), op("B", "fact")]))
    assert run(cfg)["complete"]
    refresh(cfg)
    before = {p: p.read_bytes() for p in memories(folder)}
    select = ai_dream_inventory._memory_summaries
    monkeypatch.setattr(ai_dream_inventory, "_memory_summaries", lambda m, c, b: select(m, c, 120))

    def reply(payload):
        if "memories" in payload:
            assert list(payload["memories"]) == ["M1"]
        return model(
            [
                op("別の題", "fact", op="update", target="M2"),
                op("B", "fact", op="retire", target="M2"),
                op("A", "fact", op="merge", target="M1", mergeFrom=["M2"]),
            ]
        )(payload)

    offline(monkeypatch, reply)
    assert run(cfg)["complete"]
    assert {p: p.read_bytes() for p in memories(folder)} == before
    journal = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")
    assert [e["reason"] for e in journal["memoryOperations"]] == ["unknown target"] * 2 + ["unknown merge source"]


def _record_change(cfg, tmp_path):
    root = tmp_path / "memory"
    root.mkdir()
    cfg.memory_sources = {"pc": MemorySourceSettings(app="codex", root=root)}
    path = root / "rules.md"
    path.write_text("線を青にする", encoding="utf8")
    change = dict(
        source="pc",
        app="codex",
        path=str(path),
        name="色",
        description="図形",
        kind="added",
        evidence=[dict(sessionId=S1, evidenceId=f"codex/local/{S1}@000000000000#L7")],
    )
    dest = cfg.processes.data_root / f"ai-dailies/memory/changes/2026/{DAY}-codex.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(
        json.dumps(dict(schemaVersion="1.0.0", date=str(DAY), app="codex", changes=[change])), encoding="utf8"
    )


@pytest.mark.parametrize("origin", ["local", "remote", None])
def test_change_chat_source_filters_hints_and_links(tmp_path, monkeypatch, origin):
    cfg, folder = project(tmp_path)
    _record_change(cfg, tmp_path)
    citation = f"codex/{origin}/{S1}@000000000000#L1" if origin else ""
    diary(cfg.notes.root, DAY, body=f"記録（Codex {S1}） {citation}")

    def reply(payload):
        if "changes" in payload:
            expected = [] if origin == "remote" else ["C1"]
            assert payload["changes"][0].get("citedChats", []) == expected
        # The model explicitly requests the diary even for the wrong source.
        return model([op(sourceIds=["S1"])])(payload)

    offline(monkeypatch, reply)
    assert run(cfg)["complete"]
    (meta,) = memories(folder).values()
    assert meta["aiDailies"] == ([] if origin == "remote" else ["[[20261104 Codex]]"])
    assert meta["chatLogs"] == [f"Codex {S1}"]


@pytest.mark.parametrize("flag", ["no_memories", "no_proposals"])
def test_weekly_only_rebuild_keeps_inventory_and_observation(tmp_path, monkeypatch, flag):
    cfg, folder = project(tmp_path, zero_adoption_weeks_alert=2)
    _record_change(cfg, tmp_path)
    offline(monkeypatch, model([op(sourceIds=["S1"])]))
    assert run(cfg)["complete"]
    record_path = cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json"
    original = read(record_path)
    assert original["memoryInventory"] and original["memoryOperations"] and original["memoriesWritten"]
    before = {p: p.read_bytes() for p in folder.glob("*.md")}
    refresh(cfg)
    offline(monkeypatch, lambda p: {**answer(p), "description": "週の記録だけを更新した。"})
    assert run(cfg, **{flag: True})["complete"]
    saved = read(record_path)
    assert saved["description"] != original["description"]
    for key in (
        "memoryInventory",
        "memoryOperations",
        "memoryChanges",
        "memoryModel",
        "memoriesWritten",
        "inventoryEnabled",
        "inventorySignals",
        "inventoryCounts",
        "referenceLookup",
    ):
        assert saved[key] == original[key]
    assert {p: p.read_bytes() for p in folder.glob("*.md")} == before
    diary(cfg.notes.root, DAY + timedelta(weeks=1), body=f"記録（Codex {S1}）")
    offline(monkeypatch, model([]))
    assert run(cfg, week="2026-W46")["zeroAdoptionAlert"]


@pytest.mark.parametrize("field", ["title", "description", "conclusion"])
def test_diary_only_update_matches_survivor_after_merge(tmp_path, field):
    planner = plan(tmp_path)
    inputs = {"D1": dict(link="日記", body="観察", agent="Codex")}
    for i, title in enumerate(["A", "B"], 1):
        assert not planner._operation(op(title, "fact", chatIds=[]), inputs, {}, {})
        planner.notes[f"M{i}"] = planner.notes.pop(f"N{i}")
    # Only one field is shared with the original, which sorts before the survivor.
    original = op("A", "fact")
    merge = op(
        "別の題",
        "fact",
        op="merge",
        target="M2",
        mergeFrom=["M1"],
        chatIds=[],
        description="保存手順",
        conclusion="名前を決めてから保存する。",
    )
    merge[field] = original[field]
    assert not planner._operation(merge, inputs, {}, {})
    reloaded = MemoryPlan(planner.config, DAY + timedelta(weeks=1), NEXT, [], planner.files, planner.ownership)
    reloaded.generator = "test"
    reloaded.dream = "[[2026-W46 AI]]"
    inputs["D1"]["link"] = "翌週の日記"
    update = op(
        "後日の発見",
        "fact",
        op="update",
        target="M2",
        chatIds=[],
        description="出力形式",
        conclusion="保存前に形式を選ぶ。",
    )
    update[field] = original[field]
    assert not reloaded._operation(update, inputs, {}, {})
    assert "[[翌週の日記]]" in reloaded.notes["M2"]["meta"]["aiDailies"]
    assert reloaded.notes["M1"]["name"] not in reloaded.files
    for status in ("adopted", "rejected"):
        reloaded.notes["M1"]["meta"]["memoryStatus"] = status
        assert reloaded._match(update, set()) == "M1"


def test_weekly_subagent_event_is_grounded_by_verified_parent(tmp_path):
    cfg, _ = project(tmp_path)
    child = tmp_path / "claude/projects/C--work" / S1 / "subagents/agent-a1.jsonl"
    child.parent.mkdir(parents=True)
    cwd = "C:/path/to/work"
    entries = [
        record("user", "Review", S1, cwd, "2026-11-04T01:00:00Z"),
        use("g1", "Grep", {"pattern": "x", "path": cwd}, S1, cwd, "2026-11-04T01:01:00Z"),
        result("g1", "a.py", S1, cwd, "2026-11-04T01:01:30Z"),
    ]
    child.write_text("".join(json.dumps({**e, "isSidechain": True}) + "\n" for e in entries), encoding="utf8")
    key = ("claude-code", "pc", S1)
    stats = WeekMetrics(scores=Counter({key: 1}))
    top = WeekEvidence(cfg, DAY - timedelta(days=DAY.weekday()), stats, []).top(stats)
    (event,) = [e for e in top[0]["tools"] if not e["evidenceId"].startswith("/".join(key) + "@")]
    citation = dict(app="claude-code", sessionId=S1, sourceId="pc")
    daily = dict(id="D1", date=str(DAY), link="親", citations=[citation])
    payload = {"dailies": [daily], "topConversations": top, "baton": {"items": []}}
    response = answer(payload)
    response["candidates"] = []
    response["frictions"][0]["evidenceIds"] = [event["evidenceId"]]
    checked = validate(response, payload, cfg, DailyProfile.load("ja", "ai-dreams").schema, Counter())
    assert checked["frictions"][0]["evidenceIds"] == [event["evidenceId"]]
    assert not _supports_event({**daily, "date": "2026-11-05"}, event)
    for diff in ({"sourceId": "remote"}, {"sessionId": "other"}, {"app": "codex"}):
        assert not _supports_event({**daily, "citations": [{**citation, **diff}]}, event)
    short = {"app": "claude-code", "sessionId": S1}
    assert _supports_event({**daily, "citations": [short]}, event)
    assert not _supports_event({**daily, "citations": [short, {**citation, "sourceId": "remote"}]}, event)


@pytest.mark.parametrize("location", ["ai_dreams", "ai_dailies", "dailies"])
def test_fixed_memory_folder_is_reserved(location):
    with pytest.raises(ValueError, match="ai_memories"):
        NotesSettings.model_validate({"ai_memories": {"dir": "notes/Shared"}, location: {"dir": "notes/shared"}})


@pytest.mark.parametrize("dry", [True, False])
def test_resolved_week_and_index_collision_leaves_no_journal(tmp_path, monkeypatch, dry):
    cfg, _ = project(tmp_path)
    cfg.notes.ai_memories = AiMemoriesLocation(dir="weeks/2026/W45")
    cfg.notes.ai_dreams = AiDreamsLocation(dir="weeks/{isoyear}/W{isoweek:02d}", filename=MEMORY_STAGING)
    calls = offline(monkeypatch, model([op()]))
    with pytest.raises(PipelineError, match="overlap"):
        run(cfg, dry_run=dry)
    assert calls == []
    assert not (cfg.processes.state_root / "ai-dreams/note-edit.json").exists()
    assert not (cfg.notes.root / cfg.notes.ai_memories.dir).exists()
    cfg.notes.ai_dreams = AiDreamsLocation()
    assert run(cfg)["complete"]


@pytest.mark.parametrize("dry", [True, False])
def test_colliding_planned_notes_are_rejected_before_publication(tmp_path, monkeypatch, dry):
    cfg, folder = project(tmp_path)
    offline(monkeypatch, model([op()]))
    real_staging = MemoryPlan._staging

    def duplicate(plan):
        real_staging(plan)
        plan.files[MEMORY_STAGING.lower()] = b"another note"

    monkeypatch.setattr(MemoryPlan, "_staging", duplicate)
    with pytest.raises(PipelineError, match="overlap"):
        run(cfg, dry_run=dry)
    assert not folder.exists()
    assert not (cfg.processes.state_root / "ai-dreams/note-edit.json").exists()


@pytest.mark.parametrize(
    ("change", "evidence", "allowed"),
    [
        ("失敗が42件減った手順を採用する。", "手順を試した。", False),
        ("失敗が42件減った手順を採用する。", "失敗が42件減った。", True),
        ("実測値は12.5秒。制限を20秒にする。", "実行した。", False),
        ("実測値は12.5秒。制限を20秒にする。", "所要時間は12.5秒だった。", True),
        ("2回まで再試行し、失敗率が30％低下した方式を使う。", "失敗率が30%低下した。", True),
        ("2回まで再試行し、失敗率が30％低下した方式を使う。", "試した。", False),
        ("処理が42秒で終了したため、上限は60秒にする。", "試した。", False),
        ("失敗を42件減らすため、上限を3回に設定する。", "試した。", True),
        ("タイムアウトを42秒に短縮する。", "試した。", True),
        ("失敗が42件減ったら適用する。", "試した。", True),
        ("実測で42秒以下を目標にする。", "試した。", True),
        ("失敗が42件から3件に減った手順を残す。", "失敗は3件だった。", False),
        ("失敗が42件から3件に減った手順を残す。", "失敗が42件から3件に減った。", True),
        ("上限を42件から3件に減らす。", "試した。", True),
    ],
)
@pytest.mark.parametrize("field", ["change", "conclusion"])
def test_proposed_setting_is_not_an_observed_quantity(tmp_path, change, evidence, allowed, field):
    # A candidate's conclusion states the proposed change as well.
    planner = plan(tmp_path)
    outcome = planner._operation(
        op(**{field: change}, chatIds=[]), {"D1": dict(body=evidence, link="記録", agent="Codex")}, {}, {}
    )
    assert outcome == ("" if allowed else "quantity absent from cited evidence")
    assert bool(planner.files) == allowed
