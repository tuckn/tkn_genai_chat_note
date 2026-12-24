"""Synthetic notes folder and offline Bridge tests of the memory planner and publishing protocol."""

import json
from collections import Counter
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
import yaml
from test_ai_dreams import DAY, NEXT, S1, WEEK, age, answer, diary, offline, read, setup

from tkn_genai_chat_note.action_notes import _frontmatter
from tkn_genai_chat_note.ai_daily_context import dream_headings
from tkn_genai_chat_note.ai_dream_inventory import CATEGORIES
from tkn_genai_chat_note.ai_dreams import build_ai_dreams
from tkn_genai_chat_note.ai_memories import filename
from tkn_genai_chat_note.cli import main
from tkn_genai_chat_note.config import load_app_config
from tkn_genai_chat_note.process_settings import MEMORY_STAGING, AiMemoriesLocation, MemorySourceSettings
from tkn_genai_chat_note.runtime import PipelineError


def project(tmp_path, **settings):
    cfg, note_folder = setup(tmp_path, **settings)
    diary(note_folder, DAY, body=f"作業の場所を記録した（Codex {S1}）")
    cfg.notes.ai_memories = AiMemoriesLocation(dir="ai-memories")
    return cfg, note_folder / "ai-memories"


def op(title="場所", kind="candidate", **kw):
    return {
        "op": "create",
        "target": "",
        "mergeFrom": [],
        "kind": kind,
        "title": title,
        "description": title + "の手順",
        "conclusion": title + "を探すと複数の同名ファイルがある。",
        "background": "入口が2か所にある。",
        "problem": "どちらを読むかで手順が変わる。",
        "issues": ["入口の一覧が今もあるか。"],
        "reason": "日記で探索を繰り返した。",
        "change": "探す前に" + title + "の入口を一覧に追記する。",
        "destination": "AGENTS.md",
        "diaryIds": ["D1"],
        "chatIds": ["C1"],
        "sourceIds": [],
        **kw,
    }


def model(operations):
    def respond(p):
        if "baton" in p:
            return answer(p)
        if "toc" in p:
            return {"requests": [*p["memories"], *list(p["toc"])[:1], "../../outside"]}
        actions = [k for k, v in p["excerpts"].items() if v["title"].startswith("Action ")]
        rules = [k for k in p["excerpts"] if k.startswith("R") and k not in actions]
        items = [
            {
                "id": r["id"],
                "category": cat,
                "recordOnly": cat == "action-gap" or (cat == "already" and not rules),
                "reason": "照合した結果",
                "destination": "AGENTS.md",
                "evidence": (
                    actions[:1]
                    if cat == "action-gap"
                    else (rules or actions)[:1]
                    if cat in {"already", "conflict"}
                    else []
                ),
            }
            for r, cat in zip(p.get("changes", []), CATEGORIES, strict=False)
        ]
        return {"inventory": items, "operations": operations}

    return respond


def run(cfg, **kw):
    return build_ai_dreams(cfg, week=kw.pop("week", WEEK), now=kw.pop("now", NEXT), **kw)


def memories(folder):
    return {p: _frontmatter(p.read_text(encoding="utf8"))[0] for p in folder.glob("*.md") if p.name != MEMORY_STAGING}


def refresh(cfg):
    age(cfg.notes.root / f"ai-dreams/2026/{WEEK} AI.md")


def test_preview_and_natural_keys(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    action = next(cfg.notes.actions_root.rglob("*.md"))
    before = action.read_bytes()
    ops = [op("入口#^[]?"), op("入口#^[]?"), op("参照", "tendency"), op("検証", "fact"), op("選択", "hypothesis")]
    calls = offline(monkeypatch, model(ops))
    preview = run(cfg, dry_run=True)
    assert preview["complete"] and not folder.exists()
    assert all("changes" not in payload for _, _, payload in calls)
    assert (Path(preview["reportPath"]).parent / "notes/ai-memories" / MEMORY_STAGING).exists()
    report = run(cfg)
    assert report["cacheHits"] == len(calls) == 3 and report["modelCalls"] == 0
    notes = memories(folder)
    assert len(notes) == 4 and action.read_bytes() == before
    index = (folder / MEMORY_STAGING).read_text(encoding="utf8")
    assert index.index("## candidate") < index.index("## hypothesis") < index.index("## tendency")
    assert index.count("- [[") == 4
    assert dream_headings(cfg.notes, NEXT.date()).splitlines() == ["入口_____", "参照"]
    for p, m in notes.items():
        assert m["type"] == "aiMemory" and m["schemaVersion"] == "1.0.0" and UUID(m["noteId"])
        assert m["memoryStatus"] == "open" and m["reviewStatus"] == "unreviewed"
        assert m["chatLogs"] == [f"Codex {S1}"] and m["aiDailies"] == ["[[20261104 Codex]]"]
        assert m["aiDreams"] == ["[[2026-W45 AI]]"]
        text = p.read_text(encoding="utf8")
        headings = [line[3:] for line in text.splitlines() if line.startswith("## ")]
        expected = ["結論", "背景", "課題", "論点", *(["変える案"] if m["memoryKind"] == "candidate" else []), "根拠"]
        assert headings == expected
        assert "- 入口の一覧が今もあるか。" in text
        assert ("未確認の推測。" in text) == (m["memoryKind"] == "hypothesis")
        targets = {"candidate": "AGENTS.md", "hypothesis": "本人についてのノート"}
        assert m["proposedTarget"] == targets.get(m["memoryKind"], "")
        assert f"[[{p.stem}|" in index
    refresh(cfg)
    assert run(cfg)["complete"] and memories(folder) == notes
    assert len(filename(NEXT, "あ" * 200).encode()) < 200
    assert filename(NEXT, "ab:/[]* . ").endswith("_ab_____.md")


@pytest.mark.parametrize("flag", ["--no-memories", "--no-proposals"])
def test_disabled_and_deprecated(tmp_path, monkeypatch, flag):
    cfg, folder = project(tmp_path)
    path = tmp_path / "config.yaml"
    doc = yaml.safe_load(path.read_bytes())
    doc["notes"]["ai_memories"] = {"dir": "ai-memories"}
    path.write_text(yaml.safe_dump(doc), encoding="utf8")
    for section, key in (("actions", "proposal_block"), ("dreams", "target_action"),
                         ("ai_dreams", "write_proposals"), ("ai_dreams", "stale_proposal_days")):
        parent = doc["processes" if section == "ai_dreams" else "notes"][section]
        parent[key] = True
        path.write_text(yaml.safe_dump(doc), encoding="utf8")
        with pytest.raises(PipelineError, match=key):
            load_app_config(explicit_path=path, cwd=tmp_path)
        del parent[key]
    path.write_text(yaml.safe_dump(doc), encoding="utf8")
    calls = offline(monkeypatch, answer)
    assert main(["--config", str(path), "ai-dreams", "build", "--week", WEEK, flag]) == 0
    assert len(calls) == 1 and not folder.exists()
    assert not read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json").get("memoriesWritten")


def test_closed_and_human_edited(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    ops = [op(x) for x in ["入口", "出口", "準備", "終了"]]
    offline(monkeypatch, model(ops))
    assert run(cfg)["complete"]
    paths = sorted(memories(folder))
    for path, status in zip(paths[:3], ["adopted", "rejected", "retired"], strict=True):
        path.write_bytes(path.read_bytes().replace(b"memoryStatus: open", b"memoryStatus: " + status.encode()))
    edited = paths[3]
    edited.write_bytes(
        edited.read_bytes().replace(b"reviewStatus: unreviewed", b"reviewStatus: accepted") + b"mine\r\n"
    )
    before = [p.read_bytes() for p in paths]
    diary(cfg.notes.root, DAY + timedelta(weeks=1), body=f"記録（Codex {S1}）")
    report = run(cfg, week="2026-W46")
    assert report["complete"] and sorted(memories(folder)) == paths
    assert [p.read_bytes() for p in paths[:3]] == before[:3]
    assert edited.read_bytes().split(b"---\n", 2)[2] == before[3].split(b"---\n", 2)[2]
    assert memories(folder)[edited]["reviewStatus"] == "accepted"
    assert len(memories(folder)[edited]["aiDailies"]) == 2
    assert (folder / MEMORY_STAGING).read_text(encoding="utf8").count("- [[") == 1


def test_two_limits_aging_promotion_and_alert(tmp_path, monkeypatch):
    cfg, folder = project(
        tmp_path, max_candidates=1, max_pending_proposals=2, retire_after_weeks=2, zero_adoption_weeks_alert=2
    )
    ops = [op("入口"), op("出口"), op("準備", "fact"), op("検証", "tendency"), op("権限", "hypothesis")]
    offline(monkeypatch, model(ops))
    assert not run(cfg)["zeroAdoptionAlert"] and len(memories(folder)) == 4
    first = memories(folder)
    trend = next(p for p, m in first.items() if m["memoryKind"] == "tendency")
    refresh(cfg)
    assert run(cfg)["complete"] and len(memories(folder)) == 4
    for i in (1, 2, 3):
        diary(cfg.notes.root, DAY + timedelta(weeks=i), body=f"記録（Codex {S1}）")
    assert not run(cfg, week="2026-W46", no_memories=True)["zeroAdoptionAlert"]
    key = f"M{sorted(first).index(trend) + 1}"
    offline(monkeypatch, model([op("新しい検証", op="promote", target=key), op("出口")]))
    res = run(cfg, week="2026-W47", now=NEXT + timedelta(weeks=2))
    assert res["zeroAdoptionAlert"] and "open candidate limit reached" in res["warnings"]
    assert memories(folder)[trend]["memoryKind"] == "candidate"
    assert memories(folder)[trend]["noteId"] == first[trend]["noteId"]
    offline(monkeypatch, model([op("追加")]))
    assert run(cfg, week="2026-W48", now=NEXT + timedelta(weeks=3))["complete"]
    current = memories(folder)
    assert Counter(v["memoryStatus"] for v in current.values()) == {"open": 3, "retired": 1}
    assert next(m for m in current.values() if m["memoryKind"] == "fact")["decisionReason"]


def test_inventory_all_categories_readonly_and_evidence(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    source = tmp_path / "memory"
    source.mkdir()
    cfg.memory_sources = {"pc": MemorySourceSettings(app="codex", root=source)}
    items = []
    for i, cat in enumerate(CATEGORIES, 1):
        path = source / f"{cat}.md"
        path.write_text(f"CURRENT-{i} sk-abcdefghijklmnopqrstuvwxyz", encoding="utf8")
        items.append(
            dict(
                source="pc",
                app="codex",
                path=str(path),
                name=cat,
                description=cat,
                evidence=[],
                kind="deleted" if i == 2 else "added",
            )
        )
    dest = cfg.processes.data_root / f"ai-dailies/memory/changes/2026/{DAY}-codex.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps(dict(schemaVersion="1.0.0", date=str(DAY), app="codex", changes=items)), encoding="utf8")
    ref = tmp_path / "rule.md"
    ref.write_text("## 比較先\n資料を照合する", encoding="utf8")
    cfg.notes.dreams.reference_files = [str(ref)]
    ops = [
        op(c, "hypothesis" if c == "inference" else "candidate", sourceIds=[f"S{i}"])
        for i, c in enumerate(CATEGORIES, 1)
    ]
    ops.extend([op("捏造", chatIds=["wrong"]), op("無関係", diaryIds=["D2"]), op("同僚は心配性")])
    calls = offline(monkeypatch, model(ops))
    report = run(cfg)
    assert report["complete"] and len(calls) == 3
    assert all("CURRENT-1" in p and "CURRENT-2" not in p and "sk-abc" not in p for _, p, _ in calls[1:])
    assert "資料を照合する" not in calls[1][1] and "資料を照合する" in calls[2][1]
    assert not any("CURRENT-1" in p.read_text(encoding="utf8") for p in cfg.processes.state_root.rglob("*.json"))
    record = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")
    assert [r["category"] for r in record["memoryInventory"]] == list(CATEGORIES)
    assert [bool(r["memoryNote"]) for r in record["memoryInventory"]] == [True, False, False, True, True, True]
    assert Counter(m["memoryKind"] for m in memories(folder).values()) == {"candidate": 3, "hypothesis": 1}
    assert record["memoryInventory"][1]["evidence"] and record["memoryInventory"][3]["evidence"]
    assert all("sk-abc" in p.read_text(encoding="utf8") for p in source.glob("*.md"))


def test_batch_recovery_and_no_action_writes(tmp_path, monkeypatch):
    from tkn_genai_chat_note import ai_dreams

    cfg, folder = project(tmp_path)
    action = next(cfg.notes.actions_root.rglob("*.md"))
    before = action.read_bytes()
    offline(monkeypatch, model([op()]))
    replace = ai_dreams._replace_if_unchanged

    def crash(p, b, old):
        if p.name == MEMORY_STAGING:
            raise OSError("interrupted")
        return replace(p, b, old)

    monkeypatch.setattr(ai_dreams, "_replace_if_unchanged", crash)
    with pytest.raises(OSError, match="interrupted"):
        run(cfg)
    assert len(memories(folder)) == 1
    monkeypatch.setattr(ai_dreams, "_replace_if_unchanged", replace)
    run(cfg, week="2026-W44", dry_run=True)
    assert not (folder / MEMORY_STAGING).exists()
    run(cfg, week="2026-W44")
    assert (folder / MEMORY_STAGING).is_file() and action.read_bytes() == before
    cfg.notes.ai_memories = AiMemoriesLocation(dir=cfg.notes.actions.dir)
    refresh(cfg)
    with pytest.raises(PipelineError, match="actions"):
        run(cfg)
    assert action.read_bytes() == before


def test_four_memory_weeks_include_dry_overlay_and_exclude_legacy(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    for i in range(1, 4):
        diary(cfg.notes.root, DAY - timedelta(weeks=i), body=f"記録（Codex {S1}）")
    path = cfg.processes.data_root / "ai-dreams/records/2026/2026-W41.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"candidates": [{"proposalId": "P-00000000-01"}]}), encoding="utf8")
    offline(monkeypatch, model([op()]))
    report = run(cfg, dry_run=True, weeks=4)
    assert [r["zeroAdoptionAlert"] for r in report["weeks"]] == [False, False, False, True]
    preview = Path(report["reportPath"]).parent / "notes/ai-memories"
    assert len(memories(preview)) == 1 and not folder.exists()
    assert len(next(iter(memories(preview).values()))["aiDailies"]) == 4


def test_merge_retire_and_unknown_ids(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    offline(monkeypatch, model([op("A", "tendency"), op("B", "fact"), op("C", "fact")]))
    assert run(cfg)["complete"]
    paths = sorted(memories(folder))
    refresh(cfg)
    operations = [
        op("A", "tendency", op="merge", target="M1", mergeFrom=["M2"]),
        op("C", "fact", op="retire", target="M3"),
        op("無効", op="update", target="M8"),
    ]
    offline(monkeypatch, model(operations))
    report = run(cfg)
    assert report["complete"] and sorted(memories(folder)) == paths
    assert [memories(folder)[p]["memoryStatus"] for p in paths] == ["open", "retired", "retired"]
    assert "統合" in memories(folder)[paths[1]]["decisionReason"]
    assert (folder / MEMORY_STAGING).read_text(encoding="utf8").count("- [[") == 1
    record = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")
    assert record["memoryOperations"][-1]["reason"] == "unknown target"


def test_memory_race_and_legacy_artifacts(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    for path in [
        cfg.processes.state_root / "ai-dreams/proposals.json",
        cfg.processes.data_root / "ai-dreams/judgments.jsonl",
        cfg.processes.data_root / "ai-dreams/applied.jsonl",
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"ignored")
    offline(monkeypatch, model([op()]))
    assert run(cfg)["complete"]
    path = next(iter(memories(folder)))
    refresh(cfg)

    def respond(payload):
        if "excerpts" in payload:
            path.write_bytes(path.read_bytes() + b"reserved")
        return model([op()])(payload)

    offline(monkeypatch, respond)
    assert run(cfg, no_cache=True)["notes"] == {"deferred": 1}
    assert path.read_bytes().endswith(b"reserved")


def test_duplicates_in_different_projects_and_evidence_requirement(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    cfg.memory_sources = {"pc": MemorySourceSettings(app="codex", root=tmp_path / "source")}
    events = []
    for i in range(2):
        p = tmp_path / f"source/{i}/entry.md"
        p.parent.mkdir(parents=True)
        p.write_text("共通の本文", encoding="utf8")
        events.append(
            dict(source="pc", app="codex", path=str(p), name="規則", description="共通", evidence=[], kind="changed")
        )
    path = cfg.processes.data_root / f"ai-dailies/memory/changes/2026/{DAY}-codex.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(dict(schemaVersion="1.0.0", app="codex", date=str(DAY), changes=events)), encoding="utf8"
    )

    def respond(p):
        value = model([op("入門", sourceIds=["S1"]), op("手引き", sourceIds=["S2"])])(p)
        if "inventory" in value:
            assert p["changes"][1]["sameBodyAs"] == "S1"
            value["inventory"][1].update(category="share", evidence=[])
        return value

    offline(monkeypatch, respond)
    assert run(cfg)["complete"] and len(memories(folder)) == 1
    rows = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")["memoryInventory"]
    assert rows[0]["memoryNote"] == rows[1]["memoryNote"] and rows[0]["memoryNote"]
    refresh(cfg)

    def invalid(p):
        value = respond(p)
        if "inventory" in value:
            value["inventory"][0].update(category="already", evidence=["R9999"])
        return value

    calls = offline(monkeypatch, invalid)
    assert not run(cfg, no_cache=True)["complete"] and len(calls) == 4


def test_body_omits_empty_sections_and_reads_the_former_layout():
    from tkn_genai_chat_note.ai_memories import _lead, _section, render_body

    fact = op("事実", "fact", background="", problem="", issues=[])
    body = render_body("fact", fact, ["[[20261104 Codex]]"])
    assert [line for line in body.splitlines() if line.startswith("## ")] == ["## 結論", "## 根拠"]
    assert _section(body, "根拠").endswith("- [[20261104 Codex]]")
    former = (
        "\n## 内容\n\n未確認の推測。 古い主張\n\n## 根拠\n\n説明\n"
        "- Memory 2026-12-01 Codex / P / n\n\n## 変える案\n\nA — B\n"
    )
    assert _lead(former) == "古い主張"
    assert _section(former, "根拠").splitlines()[-1] == "- Memory 2026-12-01 Codex / P / n"
    assert _lead(render_body("hypothesis", op("仮説", "hypothesis"), [])) == "仮説を探すと複数の同名ファイルがある。"


@pytest.mark.parametrize("label", ["未確認の推測。", "未確認の推測。 未確認の推測。", "未確認の推測："])
def test_hypothesis_label_is_written_once(label):
    from tkn_genai_chat_note.ai_memories import _lead, _same_body, _section, render_body

    plain = op("仮説", "hypothesis", conclusion="本人は短い手順を好む。")
    labelled = {**plain, "conclusion": label + plain["conclusion"]}
    body = render_body("hypothesis", labelled, [])
    assert _section(body, "結論") == "未確認の推測。本人は短い手順を好む。"
    assert body == render_body("hypothesis", plain, [])
    assert _same_body(body, labelled) and _same_body(body, plain)
    # Notes already written with the label twice still match the same claim.
    twice = body.replace("未確認の推測。", "未確認の推測。未確認の推測。")
    assert _lead(twice) == "本人は短い手順を好む。" and _same_body(twice, labelled)
    # The words inside a sentence are part of the claim, and other kinds keep their text.
    inside = {**plain, "conclusion": "未確認の推測を減らしたい。"}
    assert _section(render_body("hypothesis", inside, []), "結論") == "未確認の推測。未確認の推測を減らしたい。"
    assert _section(render_body("fact", labelled, []), "結論").startswith("未確認の推測")


def test_hypothesis_with_only_the_label_is_not_saved(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    offline(monkeypatch, model([op("空", "hypothesis", conclusion="未確認の推測。"), op("選択", "hypothesis")]))
    run(cfg)
    assert [m["title"] for m in memories(folder).values()] == ["選択"]


def test_section_markers_are_dropped_from_memory_text(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    destination = "AGENTS.md（## 入口、### 手順 ###）とREADME.mdの## C# 版 #12"
    change = "## 入口 を ### 入口 に変える。"
    offline(monkeypatch, model([op(destination=destination, change=change)]))
    run(cfg)
    path, meta = next(iter(memories(folder).items()))
    text = path.read_text(encoding="utf8")
    assert meta["proposedTarget"] == "AGENTS.md（入口、手順）とREADME.mdのC# 版 #12"
    from tkn_genai_chat_note.ai_memories import HEADING

    paths = ("docs/## Setup/README.md", "docs/Release ## Draft/README.md")
    for literal in (*paths, "README.md (Issue # 12)", "README.md (# Title)"):
        assert HEADING.sub(r"\1", literal) == literal
    assert HEADING.sub(r"\1", "README.md (## Setup ##, ## Issue # 12)") == "README.md (Setup, Issue # 12)"
    # The proposed change quotes the syntax it changes, so it keeps the markers.
    assert "AGENTS.md（入口、手順）とREADME.mdのC\\# 版 \\#12 — \\#\\# 入口 を \\#\\#\\# 入口 に変える。" in text


def test_duplicate_body_matching_across_layouts_scenes_and_causes():
    from tkn_genai_chat_note.ai_memories import _same_body, render_body

    crlf = "\r\n## 内容\r\n\r\n古い主張\r\n\r\n## 根拠\r\n\r\n説明\r\n- Memory 2026-12-01 Codex / P / n\r\n"
    assert _same_body(crlf, op("別", conclusion="古い主張", background=""))
    former = "\n## 内容\n\n保存が止まる。一括変換で起きる。\n\n## 根拠\n\n説明\n"
    assert _same_body(former, op("別", conclusion="保存が止まる。", background="一括変換で起きる。"))
    # The same proposal can target a same-named file in another project.
    proposal = "\n## 内容\n\n色が戻らない\n\n## 変える案\n\nAGENTS.md — 手順を足す。\n"
    assert not _same_body(proposal, op("別", conclusion="手順を足す。", destination="AGENTS.md", change="手順を足す。"))
    scene = dict(conclusion="保存が途中で止まる。", background="一括変換")
    body = render_body("fact", op("止まる", "fact", problem="文字コードが合わない。", **scene), [])
    assert _same_body(body, op("止まる", "fact", problem="文字コードが合わない。", **scene))
    assert not _same_body(body, op("止まる", "fact", problem="出力先の容量が足りない。", **scene))
    assert not _same_body(body, op("止まる", "fact", problem="文字コードが合わない。", conclusion=scene["conclusion"]))
    bare = render_body("candidate", op("足す", background="", problem="", issues=[]), [])
    assert not _same_body(bare, op("別", background="", problem=""))


@pytest.mark.parametrize(
    ("field", "text", "allowed"),
    [
        ("conclusion", "現行の上限は42件のため、3件に変更する。", False),
        ("conclusion", "上限を3件に変更する。", True),
        ("issues", ["再試行が3回連続で失敗した場合も続けてよいか。"], True),
        ("issues", ["失敗が42件減ったかは未確認である。"], True),
        ("issues", ["失敗が42件減った。"], False),
        ("issues", ["失敗が42件減ったのかを確かめる。"], True),
        ("issues", ["現行の上限が42件かを確かめる。"], True),
        ("conclusion", "現行の上限を3件に変更する。", True),
        ("conclusion", "現行のルールでは3回以内に打ち切る。", False),
    ],
)
def test_current_values_and_conditions_in_conclusion_and_issues(tmp_path, field, text, allowed):
    from test_ai_dream_grounding import plan

    planner = plan(tmp_path)
    diaries = {"D1": dict(body="試した。", link="記録", agent="Codex")}
    outcome = planner._operation(op(**{field: text}, chatIds=[]), diaries, {}, {})
    assert outcome == ("" if allowed else "quantity absent from cited evidence")


def test_the_hypothesis_target_comes_from_the_settings(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    cfg.notes.dreams.hypothesis_target = "profile/me.md"
    # Whatever the model answers, an empty destination included, the setting decides.
    ops = [op("選択", "hypothesis", destination=""), op("順序", "hypothesis", destination="elsewhere.md")]
    offline(monkeypatch, model(ops))
    assert run(cfg)["complete"]
    assert [m["proposedTarget"] for m in memories(folder).values()] == ["profile/me.md"] * 2


def test_a_week_without_action_notes(tmp_path, monkeypatch):
    cfg, folder = project(tmp_path)
    cfg.notes.actions.dir = None
    calls = offline(monkeypatch, model([op()]))
    report = run(cfg)
    assert report["complete"] and len(memories(folder)) == 1
    assert calls[0][2]["catalog"]["actions"] == []
    note = Path(report["weeks"][0]["notePath"]).read_text(encoding="utf-8")
    assert "- 統計：" in note and "Action事前読込" not in note
