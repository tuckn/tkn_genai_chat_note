"""Fictitious workspaces and rule comparisons. Never use the user's home directory."""

import json
import os
import re
from importlib.resources import files
from pathlib import Path

import pytest
from test_ai_dreams import DAY, WEEK, offline, read
from test_ai_memories import memories, model, op, project, run

from tkn_genai_chat_note.ai_dream_generation import DreamContractError
from tkn_genai_chat_note.ai_dream_inventory import _checked, references
from tkn_genai_chat_note.ai_dream_signals import attach, workspace
from tkn_genai_chat_note.process_settings import DreamsSettings, MemorySourceSettings


def entry(root, cwd, title, body, stamp, *, log=True):
    slug = re.sub("[^a-zA-Z0-9]", "-", str(cwd))
    parent = root / "claude/projects" / slug
    path = parent / "memory/item.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {title}\n---\n{body}\n", encoding="utf8")
    os.utime(path, (stamp, stamp))
    if log:
        (parent / "session.jsonl").write_text("bad\n{}\n" + json.dumps({"cwd": str(cwd)}) + "\n", encoding="utf8")
    return dict(id=title, source="local", app="claude-code", path=str(path), kind="added")


def configured(tmp_path):
    cfg, _ = project(tmp_path)
    cfg.memory_sources = {"local": MemorySourceSettings(app="claude-code", root=tmp_path / "claude/projects/*/memory")}
    return cfg


def classify(row, category, keys=(), refs=None, *, only=False, target="README.md"):
    item = dict(
        id=row["id"], reason="比較した", category=category, recordOnly=only, destination=target, evidence=list(keys)
    )
    return _checked({"inventory": [item]}, [row], refs or {}, refs or {})["inventory"][0]


def test_compare_even_unchanged_peers_and_ground_old_copy(tmp_path):
    cfg = configured(tmp_path)
    rule = "新規の図面を保存するときは背景の透明度を確認して出力形式を選ぶ。標準は"
    first = entry(tmp_path, tmp_path / "a", "描画", rule + "PNG", 1000000000)
    entry(tmp_path, tmp_path / "b", "描画", rule + "SVG", 1100000000)
    entry(tmp_path, tmp_path / "c", "別名", rule + "PNG", 1200000000)
    attach(cfg, [first], [])
    s = first["signals"]
    assert s["sameName"] == s["olderThan"] and s["sameContent"] != s["sameName"]
    assert len(s["sameContent"]) == len(s["olderThan"]) == 1
    newer = s["olderThan"][0]
    assert first["peers"][newer]["modifiedAt"] > s["modifiedAt"]
    assert s["workspace"] == "missing"
    d = classify(first, "already")
    assert d["category"] == "conflict" and d["evidence"] == [newer] and newer in first["facts"]


@pytest.mark.parametrize(
    ("original", "other", "stamp"),
    [
        (
            "公開前に印刷の解像度と紙のサイズを確認する。",
            "アプリの設定画面を開き、描画中の補助線を無効にする。",
            1100000000,
        ),
        ("旧版", "新版", 1100000000),
        ("線の色は青" * 10, "線の色は青" * 11, 1100000000),
        (
            "印刷の前に縮尺を確認し、用紙の設定を変更する。A4",
            "印刷の前に縮尺を確認し、用紙の設定を変更する。A3",
            1000000000,
        ),
    ],
)
def test_name_alone_or_equal_time_cannot_override_verified_rule(tmp_path, original, other, stamp):
    cfg = configured(tmp_path)
    row = entry(tmp_path, tmp_path / "one", "描画", original, 1000000000)
    entry(tmp_path, tmp_path / "two", "描画", other, stamp)
    attach(cfg, [row], [])
    assert row["signals"]["sameName"] and "olderThan" not in row["signals"]
    refs = {"R1": {"action": False, "project": ""}}
    result = classify(row, "already", ["R1"], refs)
    assert result["category"] == "already" and result["evidence"] == ["R1"]


def test_equal_content_and_distinct_sources(tmp_path):
    cfg = configured(tmp_path)
    one = entry(tmp_path, tmp_path / "a", "描画", "本文", 1100000000)
    two = entry(tmp_path, tmp_path / "b", "描画", "本文", 1200000000)
    cfg.memory_sources["other"] = MemorySourceSettings(app="codex", root=tmp_path / "other")
    path = tmp_path / "other/entry.md"
    path.parent.mkdir()
    path.write_bytes("本文\n".encode())
    attach(cfg, [one, two], [])
    assert one["contentId"] == two["contentId"]
    for item in (one, two):
        s = item["signals"]
        assert len(s["sameContent"]) == 2 and "olderThan" not in s
        assert {p["source"] for p in item["peers"].values()} == {"local", "other"}


def test_workspace_never_guessed_and_project_files_opt_in(tmp_path):
    cfg = configured(tmp_path)
    root = tmp_path / "art"
    (root / "docs/tools").mkdir(parents=True)
    (root / "README.md").write_text("絵具", encoding="utf8")
    (root / "docs/tools/tool.md").write_text("# 色\n色選び", encoding="utf8")
    (root / "docs/tools/secret.txt").write_text("outside", encoding="utf8")
    (tmp_path / "README.md").write_text("outside", encoding="utf8")
    found = entry(tmp_path, root, "描画", "色", 1100000000)
    missing = entry(tmp_path, tmp_path / "absent", "配置", "位置", 1100000000)
    unknown = entry(tmp_path, tmp_path / "other", "別", "線", 1100000000, log=False)
    rows = [found, missing, unknown]
    attach(cfg, rows, [])
    assert [r["signals"]["workspace"] for r in rows] == ["exists", "missing", "unknown"]
    assert classify(missing, "conflict", [missing["signals"]["fileId"]])["category"] == "conflict"
    with pytest.raises(DreamContractError):
        classify(unknown, "conflict", [unknown["signals"]["fileId"]])
    catalog = {"instructionFiles": [], "selfNotes": []}
    assert references(cfg, catalog, [], [], rows) == {}
    cfg.vault.dreams = DreamsSettings(project_files=["README.md", "docs/**/*"])
    refs = references(cfg, catalog, [], [], rows)
    assert {v["body"] for v in refs.values()} == {"絵具", "色選び"}
    assert all(v["project"] == found["signals"]["project"] for v in refs.values())
    assert classify(found, "already", refs, refs)["category"] == "already"
    with pytest.raises(DreamContractError):
        classify(missing, "already", refs, refs)
    cfg.chat_sources.clear()
    assert workspace(cfg, Path(found["path"]).parent.parent) == ("unknown", None)


@pytest.mark.parametrize("pattern", ["../README.md", "/top", "D:/top", "docs/../README.md", "~/docs", r"docs\*.md", ""])
def test_project_glob_is_relative(pattern):
    with pytest.raises(ValueError):
        DreamsSettings(project_files=[pattern])


def test_action_sources_and_share_destination():
    refs = {"R1": {"action": True, "project": ""}, "R2": {"action": False, "project": ""}}
    row = {"id": "S1", "signals": {}, "facts": {}}
    for cat, keys, only in [
        ("already", ["R1"], False),
        ("already", ["R2"], True),
        ("action-gap", ["R2"], True),
        ("action-gap", [], True),
        ("action-gap", ["R1"], False),
        ("already", [], False),
        ("conflict", ["F8"], False),
    ]:
        with pytest.raises(DreamContractError):
            classify(row, cat, keys, refs, only=only)
    with pytest.raises(DreamContractError):
        classify(row, "share", target=" ")
    for cat in ["already", "action-gap"]:
        assert classify(row, cat, ["R1"], refs, only=True)["category"] == cat
    assert classify(row, "already", ["R2"], refs)["category"] == "already"


def test_prompt_schema_first_match():
    root = files("tkn_genai_chat_note").joinpath("profiles", "ai-dreams", "ja")
    prompt = root.joinpath("organize.md").read_text(encoding="utf8")
    schema = json.loads(root.joinpath("organize.schema.json").read_bytes())
    items = schema["properties"]["inventory"]["items"]
    expected = ["conflict", "inference", "already", "action-gap", "app-only", "share"]
    assert items["properties"]["category"]["enum"] == re.findall(r"^\d\. ([-a-z]+)：", prompt, re.M) == expected
    assert "recordOnly" in items["required"]
    for rule in ["本人の発言", "一部しか", "Actionを確認できない", "Windows", "PowerShell", "迷えば share"]:
        assert rule in prompt


def test_removed_file_has_project_but_no_invented_version(tmp_path):
    cfg = configured(tmp_path)
    root = tmp_path / "art"
    root.mkdir()
    gone = entry(tmp_path, root, "描画", "元の記憶", 1100000000)
    gone.update(name="描画", kind="deleted")
    Path(gone["path"]).unlink()
    entry(tmp_path, tmp_path / "b", "描画", "別の内容", 1200000000)
    attach(cfg, [gone], [])
    assert gone["signals"]["workspace"] == "exists" and gone["folder"] == root
    assert gone["body"] == "" and gone["signals"]["sameName"]
    assert "olderThan" not in gone["signals"] and "modifiedAt" not in gone["signals"]


def test_ambiguous_project_identifier_is_unknown(tmp_path):
    cfg = configured(tmp_path)
    a, b = tmp_path / "one-two", tmp_path / "one.two"
    a.mkdir()
    b.mkdir()
    row = entry(tmp_path, a, "描画", "色", 1200000000)
    parent = Path(row["path"]).parent.parent
    (parent / "second.jsonl").write_text(json.dumps({"cwd": str(b)}), encoding="utf8")
    assert workspace(cfg, parent) == ("unknown", None)


def test_both_passes_see_signals_and_one_operation_binds_all_copies(tmp_path, monkeypatch):
    cfg = configured(tmp_path)
    root = tmp_path / "editor"
    root.mkdir()
    (root / "AGENTS.md").write_text("# 確認先\n色の指定方法", encoding="utf8")
    cfg.vault.dreams = DreamsSettings(project_files=["AGENTS.md"])
    items = [
        entry(tmp_path, work, "描画", "図の色を確認する", stamp)
        for work, stamp in [(root, 1100000000), (tmp_path / "closed", 1200000000)]
    ]
    for item in items:
        item.update(name="描画", description="共通", evidence=[])
    path = cfg.processes.data_root / f"ai-dailies/memory/changes/2026/{DAY}-claude-code.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(dict(schemaVersion="1.0.0", date=str(DAY), app="claude-code", changes=items)), encoding="utf8"
    )

    def respond(payload):
        if "changes" in payload:
            a, b = payload["changes"]
            assert (a["workspace"], b["workspace"]) == ("exists", "missing")
            assert b["sameBodyAs"] == a["id"] and b["sameContent"] == [a["fileId"]]
            assert a["modifiedAt"] == payload["peers"][a["fileId"]]["modifiedAt"]
            assert str(root) not in str(payload)
            if "toc" in payload:
                assert any(v.startswith(a["project"] + " AGENTS.md") for v in payload["toc"].values())
        result = model([op("絵具", sourceIds=["S1"])])(payload)
        if "inventory" in result:
            result["inventory"][1].update(category="app-only", evidence=[])
        return result

    calls = offline(monkeypatch, respond)
    assert run(cfg)["complete"] and len(calls) == 3
    assert len(memories(cfg.vault.root / "fleeting/aiMemories")) == 1
    record = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")
    a, b = record["memoryInventory"]
    assert a["category"] == b["category"] == "share"
    assert a["memoryNote"] == b["memoryNote"] and b["memoryNote"]
    assert record["memoryOperations"][0]["sourceIds"] == ["S1", "S2"]
