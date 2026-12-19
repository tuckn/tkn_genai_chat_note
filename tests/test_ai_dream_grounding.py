"""Scenarios for diary attribution, source provenance and weekly output limits."""

from collections import Counter
from importlib.resources import files

import pytest
from test_ai_dreams import DAY, NEXT, S1, answer
from test_ai_memories import op, project

from tkn_genai_chat_note.action_notes import _frontmatter
from tkn_genai_chat_note.ai_daily_generation import DailyProfile
from tkn_genai_chat_note.ai_dream_generation import DreamContractError, validate
from tkn_genai_chat_note.ai_dream_inventory import _rank
from tkn_genai_chat_note.ai_dreams import _brief, body, fit
from tkn_genai_chat_note.ai_memories import MemoryPlan
from tkn_genai_chat_note.process_settings import MEMORY_STAGING


def test_model_grounding_and_classification_contract():
    root = files("tkn_genai_chat_note").joinpath("profiles", "ai-dreams", "ja")
    weekly = root.joinpath("prompt.md").read_text(encoding="utf8")
    memory = root.joinpath("organize.md").read_text(encoding="utf8")
    schema = root.joinpath("organize.schema.json").read_text(encoding="utf8")
    assert "その日のそのAI" in weekly and "citations" in weekly
    for phrase in [
        "同じ判断・操作",
        "コマンドの細部",
        "照合前に決めない",
        "公開や共有",
        "1件につき独立した判断",
        "断定に強めない",
        "citedChats",
    ]:
        assert phrase in memory
    assert "行動の差" in schema and "未確認の実測値" in schema


@pytest.mark.parametrize(
    "diff", [{}, {"app": "claude-code"}, {"sourceId": "remote"}, {"sessionId": "other"}, {"date": "2026-11-05"}]
)
def test_known_event_must_be_in_cited_diary(tmp_path, diff):
    cfg, _ = project(tmp_path)
    event = {"evidenceId": f"codex/local/{S1}@000000000000#L1", "time": f"{DAY}T15:00:00+09:00"}
    citation = {"app": "codex", "sessionId": S1, "sourceId": "local"}
    diary = {"id": "D1", "link": "first", "date": str(DAY), "citations": [{**citation, **diff}]}
    if "date" in diff:
        diary["date"] = diff["date"]
    payload = {
        "dailies": [diary, {**diary, "id": "D2", "link": "other", "date": str(DAY), "citations": [citation]}],
        "topConversations": [],
        "rawExcerpts": [{"events": [event]}],
        "baton": {"items": []},
    }
    result = answer(payload)
    result["candidates"] = []
    result["frictions"][0]["evidenceIds"] = [event["evidenceId"]]
    checked = validate(result, payload, cfg, DailyProfile.load("ja", "ai-dreams").schema, Counter())
    assert bool(checked["frictions"]) == (not diff)


def plan(tmp_path):
    cfg, _ = project(tmp_path)
    item = MemoryPlan(cfg, DAY, NEXT, [], {}, {})
    item.generator = "generator"
    item.dream = "[[週]]"
    return item


def source():
    return {
        "id": "S1",
        "app": "codex",
        "agent": "Codex",
        "project": "図形",
        "source": "work",
        "date": str(DAY),
        "name": "色",
        "body": "線を青にする",
        "description": "色の指定",
        "path": "rules.md",
        "evidence": [{"sessionId": S1}],
        "category": "share",
        "memoryNote": None,
    }


@pytest.mark.parametrize("matched", [True, False])
def test_inventory_cites_origin_only_and_keeps_original_memory_line(tmp_path, matched):
    item = plan(tmp_path)
    s = source()
    diary = {"link": "日記", "date": str(DAY), "agent": "Codex", "body": "色"}
    chats = {"C1": {"diary": "D1", "label": "Codex " + (S1 if matched else "other")}}
    assert not item._operation(op("描画", sourceIds=["S1"]), {"D1": diary}, chats, {"S1": s})
    n = next(iter(item.notes.values()))
    assert n["meta"]["aiDailies"] == (["[[日記]]"] if matched else [])
    assert n["meta"]["chatLogs"] == ["Codex " + S1]
    assert "Codex / 図形 / 色" in n["body"] and S1 in n["body"]
    assert not item._operation(op("描画", chatIds=[]), {"D1": diary}, {}, {})
    assert n["body"].count("Codex / 図形 / 色") == 1


def test_copied_source_body_blocks_new_wording_after_decision(tmp_path):
    item = plan(tmp_path)
    original = source()
    assert not item._operation(op("色指定", sourceIds=["S1"], diaryIds=[], chatIds=[]), {}, {}, {"S1": original})
    n = next(iter(item.notes.values()))
    n["meta"]["memoryStatus"] = "rejected"
    copy = {**original, "path": "different.md", "name": "別の題", "project": "別の作業", "memoryNote": None}
    other = op("筆の設定", conclusion="次回に使う筆を整える", sourceIds=["S1"], diaryIds=[], chatIds=[])
    assert item._operation(other, {}, {}, {"S1": copy}) == "closed memory"
    assert len(item.notes) == 1


def test_unverified_quantities_and_no_evidence(tmp_path):
    item = plan(tmp_path)
    assert item._operation(op(diaryIds=[], chatIds=[]), {}, {}, {}) == "insufficient evidence or content"
    assert (
        item._operation(
            op(chatIds=[], reason="処理が42秒で終了した。"), {"D1": {"body": "終了した可能性がある。"}}, {}, {}
        )
        == "quantity absent from cited evidence"
    )
    assert not item.notes
    s = source()
    s["body"] = "指定の変換は42秒で終了した。"
    assert not item._operation(
        op(sourceIds=["S1"], diaryIds=[], chatIds=[], reason="42秒で終了した。"), {}, {}, {"S1": s}
    )


def test_short_week_keeps_each_summary_and_destination():
    rec = {
        "frictions": [],
        "userInsights": [],
        "candidates": [],
        "statisticsLine": "統計",
        "memoriesWritten": True,
        "memoryChanges": [
            dict(
                description="形式を記録する。" + "補足" * 30,
                action="追加",
                destination="docs/AGENTS.md",
                link=f"記憶{i}",
            )
            for i in range(4)
        ],
    }
    fit(rec, 230)
    text = body(rec)
    assert len(text) <= 230 and text.count("形式を記録する") == 4 and text.replace("→ ", "→").count("→AGENTS.md") == 4
    assert "配布候補" not in text and text.count("[[記憶") == 4


SECTIONS_FOLDER = "repo/user/instructions/sections/ の配備環境に関する共通指示の節"


@pytest.mark.parametrize(
    ("destination", "width", "shown"),
    [
        # A file name shared by many folders keeps the folder that tells which one.
        ("repo/user/skills/draw-figures/SKILL.md の手順6「素材と照合する」", 60, " → draw-figures/SKILL.md の手順6"),
        (
            "some-repository/README.md の管理と配備の方針を説明する節の後半",
            60,
            " → some-repository/README.md の管理と配備の方針を説明す…",
        ),
        # A folder written with a trailing slash stays in sight, even in a tight week.
        (SECTIONS_FOLDER, 60, " → sections/ の配備環境に関する共通指示の節"),
        (SECTIONS_FOLDER, 24, "→sections/ の配備環境…"),
        # A distinctive file name needs no folder, and a tight week spends none on a shared one.
        ("repo/docs/reference/explanation-style-guide.md の「図を使う条件」", 60, " → explanation-style-guide.md の"),
        ("repo/user/skills/draw-figures/SKILL.md の手順6", 24, "→SKILL.md の手順6"),
        ("docs/AGENTS.md", 60, " → docs/AGENTS.md"),
        # The folder is added only if the file name stays whole, and it keeps its own spaces.
        (
            "deep/path/abcdefghijklmnopq/README.md の管理・配備方針を説明する節",
            40,
            " → README.md の管理・配備方針を説明する節",
        ),
        ("repo/docs/abcdefghijklmnopq/README.md", 40, " → abcdefghijklmnopq/README.md"),
        (
            "User Guides/README.md の配備方針を説明する節の全体と後半のまとめ",
            60,
            " → User Guides/README.md の配備方針を説明する節の全体と後半…",
        ),
        ("User Guides/", 24, "→User Guides/"),
        # A file that only starts like a shared name, and a slash between words, are left as they were.
        ("deep/path/abcdefghijklmnop/README.md.bak の節", 40, " → README.md.bak の節"),
        ("deep/path/abcdefghijklmnop/README.md.旧版 の節", 40, " → README.md.旧版 の節"),
        ("README.md / deployment", 24, "→deployment"),
        (
            "README.md /AGENTS.md の配備方針を説明する節の全体と後半のまとめ",
            60,
            " → AGENTS.md の配備方針を説明する節の全体と後半のまとめ",
        ),
        # The note after a folder may mention a Skill or hold a slash without replacing the folder.
        ("repo/user/instructions/sections/ Skill deployment guidance", 40, " → sections/ Skill deployment…"),
        ("repo/user/instructions/sections/ 配備/運用に関する共通指示", 24, "→sections/ 配備/運用…"),
        # A bracket or backticks right after the trailing slash end the path as a space does.
        ("repo/user/instructions/sections/（配備/運用の方針）", 24, "→sections/（配備/運用…"),
        ("`repo/user/instructions/sections/` の配備環境の節", 24, "→sections/ の配備環境…"),
    ],
)
def test_long_destination_still_names_its_document(destination, width, shown):
    line = _brief({"description": "説明", "destination": destination}, width)
    assert line == "説明" + shown


def test_staging_warns_at_actual_line_boundary(tmp_path):
    item = plan(tmp_path)
    for i in range(84):
        item.notes[str(i)] = {
            "meta": dict(title="題", description="説明", memoryStatus="open", memoryKind="fact"),
            "name": f"{i}.md",
            "week": "2026-W45",
        }
        if i in (82, 83):
            item._staging()
            raw = item.files[MEMORY_STAGING].decode()
            assert len(raw.splitlines()) == i + 18
            assert bool(item.warnings) == (i == 83)
            assert _frontmatter(raw)[1].count("- [[") == i + 1


def test_bulk_lookup_finds_non_action_comparison_for_each_change():
    refs = {
        "R1": {"title": "A", "body": "palette", "action": False},
        "R2": {"title": "B", "body": "transform", "action": False},
        "R3": {"title": "C", "body": "palette transform rendering", "action": True},
        "R4": {"title": "D", "body": "diaries", "action": False},
    }
    coverage = {}
    ranked = _rank(refs, ["palette", "transform", "palette rendering", "diaries"], coverage)
    assert set(ranked) == set(refs)
    assert set(coverage) == {"R1", "R2"} and len(coverage["R1"]) == 2


def test_week_keeps_complete_descriptions_before_extra_observations():
    rows = [dict(pattern="描画" * 12, cause="環境", mechanism="変換" * 12, diaries=["一", "二"]) for _ in range(3)]
    changes = [
        dict(
            link=f"描画{i}",
            action="追加",
            description="描画後に変換手順と設定の差分を確認する。",
            destination="docs/RULES.md「変換手順に沿った設定項目の確認」",
        )
        for i in range(4)
    ]
    rec = dict(
        frictions=rows,
        userInsights=[],
        candidates=[],
        statisticsLine="集計",
        memoryChanges=changes,
        memoriesWritten=True,
    )
    fit(rec, 420)
    text = body(rec)
    assert len(text) <= 420 and text.count("差分を確認する") == 4 and text.count("RULES.md") == 4
    assert "配布候補" not in text and len(rec["frictions"]) >= 2


def test_week_counts_the_memory_notes_that_do_not_fit():
    changes = [
        dict(link=f"20261104T090000+0900_記憶の題{i:02}", action="追加", description="形式を記録する。", destination="")
        for i in range(12)
    ]
    rec = dict(
        frictions=[],
        userInsights=[],
        candidates=[],
        statisticsLine="統計",
        memoriesWritten=True,
        memoryChanges=changes,
    )
    fit(rec, 400)
    text = body(rec)
    listed = text.count("[[20261104T090000")
    assert len(text) <= 400 and 0 < listed < 12 and f"- ほか{12 - listed}件" in text
    assert "[[20261104T090000+0900_記憶の題00]]" in text and len(rec["memoryChanges"]) == 12
    assert "\n追加\n" in text and "- 追加 [[" not in text
    # The count may hide another action, so the listed notes are not put under one.
    mixed = [*changes[:8], *({**c, "action": "除外"} for c in changes[8:])]
    other = {**rec, "memoryLines": None, "memoryChanges": mixed}
    fit(other, 400)
    text = body(other)
    assert len(text) <= 400 and "ほか" in text and "\n追加\n" not in text and "- 追加 [[" in text
    # Without room even for the headings, the week is still given up.
    with pytest.raises(DreamContractError):
        fit({**rec, "memoryLines": None}, 20)


def test_tight_week_keeps_diaries_specific_to_each_event():
    row = dict(pattern="図を描く", cause="環境", mechanism="設定が異なる")
    rec = dict(
        frictions=[dict(**row, diaries=["共通", "線", "色"]), dict(**row, diaries=["共通", "点"])],
        userInsights=[],
        candidates=[],
        statisticsLine="統計",
        citationLimit=2,
    )
    assert "[[線]]、[[色]]" in body(rec)
    assert "[[共通]]、[[点]]" in body(rec)
    rec["frictions"][0]["rawEvidenceIds"] = ["event"]
    assert "[[共通]]、[[線]]、[[色]]、event" in body(rec)
