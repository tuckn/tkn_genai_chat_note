"""Exercise stage 2b from the CLI and synthetic transcripts through an offline Bridge backend."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
import yaml
from archive_fixtures import tree
from test_ai_dailies import ACTION, DAY, NOTE, NOW, S1, S2, S3, configure, record, result, use, write_transcript
from tkn_genai_bridge import OutputValidationError, ProviderError, Runtime, Usage
from tkn_genai_bridge.providers.base import ProviderResponse

from tkn_genai_chat_note import api_inference, inference
from tkn_genai_chat_note.ai_dailies import build_ai_dailies
from tkn_genai_chat_note.ai_daily_render import item_line
from tkn_genai_chat_note.ai_daily_text import SECTIONS
from tkn_genai_chat_note.cli import main
from tkn_genai_chat_note.config import load_app_config
from tkn_genai_chat_note.usage_report import collect_usage


def setup(root, **settings):
    path, note_folder = configure(root)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["processes"]["ai_dailies"] = settings
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path, note_folder


def entry(alias, text="Claude Codeが作業した", **kwargs):
    return {"text": text, "evidenceIds": [alias], "actions": [], "userQuote": None, "carryoverId": None, **kwargs}


def response(payload):
    evidence = [e for g in payload["workGroups"] for e in g["evidence"]]
    sections = {s: [] for s in SECTIONS}
    primary = next((e for e in evidence if e["role"] == "user"), evidence[0])
    sections[SECTIONS[0]] = [entry(primary["id"])]
    return {"description": ("インポーターの作業を通じて、資料の所在や依頼の対象を確かめる手順が、"
                            "行き違いの解消とその後の作業の進め方にどう関わるかを振り返った。"),
            "descriptionSources": [{"section": SECTIONS[0], "index": 1}],
            "discardedAsChangelog": [], "falsePositiveCorrections": [],
            "carryoverStatuses": [{"id": r["id"], "status": "untouched", "evidenceIds": []}
                                  for r in payload["referenceOnly"]["previousCarryovers"]],
            "sections": sections, "correctionChecks": [{"evidenceId": e["id"], "verdict": "confirmed"}
            for e in evidence if e.get("correctionCandidate")]}


def offline(monkeypatch, answer=response):
    calls = []

    class Backend:
        def generate(self, profile, request):
            payload = json.loads(request.prompt.splitlines()[-1])
            calls.append((profile, request.prompt, payload))
            return ProviderResponse(data=answer(payload), response_model="actual-model",
                                    usage=Usage(input_tokens=10, output_tokens=3))

    def runtime(profile, **kwargs):
        return Runtime(profile, backend=Backend(), **kwargs)

    monkeypatch.setattr(inference, "Runtime", runtime)
    monkeypatch.setattr(api_inference, "Runtime", runtime)
    return calls


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def test_page_budget_reserves_the_first_four_themes_even_on_a_crowded_day(tmp_path, monkeypatch):
    path, _ = setup(tmp_path)
    config = load_app_config(explicit_path=path, cwd=tmp_path)

    def crowded(payload):
        value = response(payload)
        alias = value["sections"][SECTIONS[0]][0]["evidenceIds"][0]
        for section in SECTIONS:
            value["sections"][section] = [
                entry(alias, f"{section}の項目{i}。" + "あ" * 90, actions=[ACTION]) for i in range(10)
            ]
        value["sections"][SECTIONS[1]].insert(0, value["sections"][SECTIONS[0]][0])
        for lesson in value["sections"][SECTIONS[3]]:
            lesson["basis"] = "criterion"
        return value

    offline(monkeypatch, crowded)
    built = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    body = Path(built["days"][0]["previewPath"]).read_text(encoding="utf-8").split("\n---\n", 1)[1]
    assert 1800 <= len(body) <= 2000
    for i in range(4):
        assert f"今日やったことの項目{i}。" in body
    assert body.count("今日やったことの項目0。") == 1
    for section in SECTIONS[1:]:
        assert f"{section}の項目0。" in body
    assert body.count("- 統計：") == 1
    assert ("- 統計：資料探し 4回（読込失敗 1・再検索 1・再読 0・広走査 0）"
            "／拒否 1・確定訂正 1件／Action事前読込 1/1・記録 1/1") in body


def test_item_references_quotes_and_markdown_are_readable():
    row = {"text": "tkn_excel_note の retry_wait と [[bad]] <tag> #title", "actions": ["A", "B"],
           "citations": ["Codex one", "Codex two", "Codex three"], "userQuote": "「「要点を先に」」"}
    line = item_line(row)
    assert line == (r"- 「要点を先に」 — tkn_excel_note の retry_wait と \[\[bad\]\] \<tag\> \#title"
                    "（[[A]]、Codex one、Codex two）")
    row.update(citations=[f"Codex {S1}", f"Claude Code {S2}"], userQuote="要点を先に")
    assert item_line(row).startswith("- 「要点を先に」 — ") and item_line(row).endswith(f"（[[A]]、Codex {S1}）")


def test_lookup_hotspots_match_the_day_counts_and_fold_subcalls(tmp_path, monkeypatch):
    path, _ = setup(tmp_path)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    cwd = "C:/demo"
    now = "2026-11-04T01:00:00Z"
    yesterday = "2026-11-03T01:00:00Z"
    secret = "sk-" + "x" * 40
    # Two distinct tool calls can have exactly the same digest line ID.
    calls = [use("missing", "Read", {"file_path": "missing.md"}, S1, cwd, now),
             use("scan", "Bash", {"command": "rg --files src"}, S1, cwd, now)]
    parent = [
        record("user", "資料の所在を調べる", S1, cwd, now),
        record("assistant", [call["message"]["content"][0] for call in calls], S1, cwd, now),
        result("missing", "Cannot find path: missing.md " + secret, S1, cwd, now, error=True),
        result("scan", "src/app.py", S1, cwd, now),
    ]
    for i in range(3):
        target = "Guide.md" if i == 0 else "guide.md"
        parent.extend([use(str(i), "Read", {"file_path": target}, S1, cwd, now),
                       result(str(i), "doc", S1, cwd, now)])
    write_transcript(tmp_path, S1, parent)
    write_transcript(tmp_path, S2, [
        use("old", "Read", {"file_path": "yesterday.md"}, S2, cwd, yesterday),
        result("old", "File does not exist.", S2, cwd, yesterday, error=True),
        use("again", "Read", {"file_path": "missing.md"}, S2, cwd, now),
        result("again", "File does not exist.", S2, cwd, now, error=True),
    ])
    requests = offline(monkeypatch)
    built = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    payload = requests[0][2]
    group, = payload["workGroups"]
    assert group["subcalls"] == 1
    rows = group["evidence"]
    examples = {s["kind"]: (r, s) for r in rows for s in r.get("hotspots", [])}
    failure, detail = examples["readFailure"]
    assert detail == {"kind": "readFailure", "target": "missing.md", "count": 2, "failureKind": "not-found",
                      "errorSummary": "Cannot find path: missing.md [REDACTED]", "nextLookup": "Guide.md",
                      "nextLookupLine": 5}
    assert examples["reread"][1] == {"kind": "reread", "target": "Guide.md", "count": 3}
    scan, detail = examples["broadScan"]
    assert detail == {"kind": "broadScan", "count": 1, "target": "rg --files src", "reason": "no-depth-limit"}
    assert "missing.md" in failure["text"] and "rg --files" in scan["text"]
    assert failure["id"] != scan["id"] and failure["line"] == scan["line"]
    assert sum("missing.md" in r["text"] for r in rows) == 1
    assert all(x not in requests[0][1] for x in (secret, "yesterday.md", "#L"))
    counts = read(built["days"][0]["metricsPath"])["totals"]
    assert (counts["readFailures"], counts["rereadFiles"], counts["broadScans"]) == ({"not-found": 2}, 1, 1)


def test_cli_profile_precedence_usage_and_no_ai(tmp_path, monkeypatch, capsys):
    path, note_folder = setup(tmp_path, genai_profile="claude-default")
    calls = offline(monkeypatch)
    args = ["--config", str(path), "ai-dailies", "build", "--date", str(DAY), "--json", "--dry-run"]
    for flags, provider, model in [([], "claude-code", None), (["--model", "chosen"], "claude-code", "chosen"),
                                   (["--profile", "codex-default", "--model", "other", "--reasoning-effort", "high"],
                                    "codex", "other")]:
        assert main([*args, *flags]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["modelCalls"] == 1 and report["usage"]["inputTokens"] == 10
        assert calls[-1][0].provider == provider and calls[-1][0].model == model
    assert calls[-1][0].reasoning_effort == "high"
    assert not (note_folder / NOTE).exists()
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    usage = collect_usage(config)
    assert len([r for r in usage["records"] if r["command"] == "ai-dailies build"]) == 3
    assert main([*args, "--no-ai"]) == 0
    assert json.loads(capsys.readouterr().out)["generativeAiUsed"] is False
    assert len(calls) == 3


def test_daily_alias_quote_action_validation_and_cache(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    config = load_app_config(explicit_path=path, cwd=tmp_path)

    def answer(payload):
        value = response(payload)
        candidate = value["correctionChecks"][0]["evidenceId"]
        value["sections"][SECTIONS[0]] = [
            entry(candidate, "Claude Codeが\n順序を修正 " + "あ" * 140,
                  evidenceIds=[candidate, "e999"], actions=[ACTION, "invented"], userQuote="偽の引用"),
            entry("e999", "無効な根拠の項目"),
        ]
        value["sections"][SECTIONS[3]] = [
            entry(candidate, "対象を確かめる", userQuote="a.py を直して", basis="correction")]
        value["sections"][SECTIONS[2]] = [entry(candidate, "sk-abcdefghijklmnopqrstuvwx が原因")]
        return value

    calls = offline(monkeypatch, answer)
    result = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    day = result["days"][0]
    assert day["note"] == "created" and result["complete"]
    note = (note_folder / NOTE).read_text(encoding="utf-8")
    head, body = note.split("\n---\n", 1)
    metadata = yaml.safe_load(head[4:])
    assert metadata["generator"] == "tkn-genai-chat-note (actual-model)"
    assert metadata["description"] == response(calls[0][2])["description"]
    assert metadata["description"] not in body
    assert "「a.py を直して」" in body and f"[[{ACTION}]]、Claude Code {S1}" in body
    assert "確定訂正 1件" in body and "なし" in body and len(body) <= 2000
    assert all(s not in body for s in ("偽の引用", "無効な根拠", "invented", "sk-abcdefgh", "e999"))
    assert day["discardedItems"] == 1 and day["discardedEvidenceIds"] == 2 and day["discardedActions"] == 1
    assert result["discardedQuotes"] == 1 and result["unverifiedQuotesLeaked"] == 0
    root = Path(result["reportPath"]).parent / str(DAY) / "day"
    stored = read(root / "validation.json")["sections"][SECTIONS[0]][0]
    assert len(stored["text"]) == 120 and "\n" not in stored["text"]
    assert stored["evidenceIds"][0].startswith(f"claude-code/pc/{S1}@")
    assert "#L" in stored["evidenceIds"][0] and "@"+stored["evidenceIds"][0].split("@")[1] not in calls[0][1]
    assert read(day["metricsPath"])["correctionChecks"] == {stored["evidenceIds"][0]: True}
    again = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    assert again["cacheHits"] == 1 and again["modelCalls"] == 0 and again["days"][0]["note"] == "unchanged"
    fresh = build_ai_dailies(config, end=DAY, dry_run=True, no_cache=True, now=NOW)
    assert fresh["cacheHits"] == 0 and len(calls) == 2
    cache = next((config.cache_root / "ai-dailies").glob("*.json"))
    cache.write_text("{", encoding="utf-8")
    assert build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)["modelCalls"] == 1


@pytest.mark.parametrize(("failure", "repair"), [("json", True), ("missing", False), ("all-invalid", False),
                                                ("corrections", False), ("transport", False),
                                                ("copied-overview", True), ("missing-overview", False),
                                                ("long-overview", False), ("blank-overview", False),
                                                ("duplicate-check", False), ("unknown-check", False),
                                                ("assistant-check", False), ("contradictory-check", False),
                                                ("unknown-carry", False), ("too-many-exclusions", False)])
def test_repair_and_failure_do_not_publish_partial_notes(tmp_path, monkeypatch, failure, repair):
    path, note_folder = setup(tmp_path)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    before = tree(note_folder)
    attempts = 0

    def answer(payload):
        nonlocal attempts
        attempts += 1
        value = response(payload)
        if repair and attempts == 2:
            return value
        if failure == "json":
            raise OutputValidationError("malformed JSON", code="invalid_json")
        if failure == "transport":
            raise ProviderError("timeout", submission_unknown=True)
        if failure == "missing":
            return {"sections": {}}
        if failure == "copied-overview":
            sentence = "資料の読み込みで対象の取り違えが起き、本人にパスを確認した。"
            value["sections"][SECTIONS[2]] = [entry(value["correctionChecks"][0]["evidenceId"], sentence)]
            value["description"] = f"{DAY}には{sentence}"
        elif failure == "missing-overview":
            del value["description"]
        elif failure in {"long-overview", "blank-overview"}:
            value["description"] = "あ" * 141 if failure == "long-overview" else "  "
        elif failure == "duplicate-check":
            value["correctionChecks"] *= 2
        elif failure in {"assistant-check", "unknown-check"}:
            assistant = next(e for g in payload["workGroups"] for e in g["evidence"] if e["role"] == "assistant")
            alias = assistant["id"] if failure == "assistant-check" else "e999"
            value["correctionChecks"].append({"evidenceId": alias, "verdict": "confirmed"})
        elif failure == "contradictory-check":
            alias = value["correctionChecks"][0]["evidenceId"]
            value["falsePositiveCorrections"] = [{"evidenceIds": [alias], "reason": "別案の相談"}]
        elif failure == "unknown-carry":
            value["carryoverStatuses"] = [{"id": "C1", "status": "untouched", "evidenceIds": []}]
        elif failure == "too-many-exclusions":
            ids = value["sections"][SECTIONS[0]][0]["evidenceIds"]
            value["discardedAsChangelog"] = [{"reason": "完了報告", "evidenceIds": ids} for _ in range(6)]
        elif failure == "all-invalid":
            value["sections"][SECTIONS[0]] = [entry("prior-day-id")]
        else:
            value["correctionChecks"] = []
        return value

    calls = offline(monkeypatch, answer)
    result = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    assert result["modelCalls"] == (1 if failure == "transport" else 2)
    if failure != "transport":
        assert "前回の応答" in calls[1][1]
    assert result["complete"] is repair
    journal = config.processes.state_root / "ai-dailies" / "usage" / result["runId"]
    assert len(list(journal.glob("*.json"))) == attempts
    if not repair:
        assert result["days"][0]["note"] == "error" and tree(note_folder) == before
        assert not (config.processes.state_root / "ai-dailies/notes.json").exists()
        assert not list((config.cache_root / "ai-dailies").glob("*.json"))


@pytest.mark.parametrize("dry_run", [False, True])
def test_chained_context_is_date_scoped_and_only_contains_selected_sections(tmp_path, monkeypatch, dry_run):
    path, note_folder = setup(tmp_path)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["notes"]["ai_memories"] = {"dir": "memories"}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    dreams = note_folder / "ai-dreams/2026"
    dreams.mkdir(parents=True)
    (note_folder / "memories").mkdir()
    (note_folder / "memories/AI Memory Staging.md").write_text(
        "## candidate\n- [[link|候補44]] 詳細は不要（2026-W44）\n- [[late|候補46]] 後日（2026-W46）\n"
        "## fact\n- [[fact|候補40]] 対象外（2026-W40）\n", encoding="utf-8")
    action = note_folder / "notes/actions/2026" / f"{ACTION}.md"
    with action.open("a", encoding="utf-8") as f:
        f.write("## Goal\n目標1\n目標2\n目標3\n目標4\n目標5\n目標6\n目標7\n"
                "## Log\n" + "\n".join(f"ログ{i}" for i in range(8)))
    seed = note_folder / "ai-dailies/2026/20261102 AI.md"
    seed.parent.mkdir(parents=True)
    seed.write_text("## 今日やったこと\n昨日だけの事実\n## 持ち越し\n初日の種\n## うまくいかなかったこと\n"
                    "- 未解決の原因\n- 解決済みの問題\n- 未解決だったが修正済み\n", encoding="utf-8")
    write_transcript(tmp_path, S2, [record("user", "前日の作業", S2, "C:/demo", "2026-11-03T01:00:00Z"),
                                    record("assistant", "本日だけの回答", S2, "C:/demo", "2026-11-04T01:00:00Z")])
    before = tree(note_folder)

    def answer(payload):
        value = response(payload)
        if payload["date"] == "2026-11-03":
            alias = value["sections"][SECTIONS[0]][0]["evidenceIds"][0]
            value["sections"][SECTIONS[4]] = [entry(alias, "初日に生成した持ち越し")]
        else:
            # The model tries to repeat yesterday's baton with an unrelated, but real, alias.
            alias = value["sections"][SECTIONS[0]][0]["evidenceIds"][0]
            value["sections"][SECTIONS[4]] = [entry(alias, "初日に生成した持ち越し")]
        return value

    calls = offline(monkeypatch, answer)
    result = build_ai_dailies(config, end=DAY, days=2, dry_run=dry_run, now=NOW)
    assert result["complete"] and len(calls) == 2
    first, second = [c[2]["referenceOnly"] for c in calls]
    assert first["previousCarryovers"] == [{"id": "C1", "text": "初日の種"}]
    assert second["previousCarryovers"] == [{"id": "C1", "text": "初日に生成した持ち越し"}]
    first, second = first["notes"], second["notes"]
    assert "未解決の原因" in first
    assert "候補44" in first and "候補44" in second
    assert "目標6" in second and "ログ3" in second and "ログ7" in second
    assert all(s not in first + second for s in ("候補40", "候補46", "詳細は不要", "解決済みの問題",
                                                 "昨日だけの事実", "目標7", "ログ2", "対象外", "修正済み"))
    assert "前日の作業" not in [e["text"] for g in calls[1][2]["workGroups"] for e in g["evidence"]]
    assert len(second) <= 3000 and (not dry_run or tree(note_folder) == before)
    second_note = Path(result["days"][1].get("previewPath") or note_folder / NOTE)
    assert second_note.read_text(encoding="utf-8").endswith("## 持ち越し\n\nなし\n")


def test_busy_day_groups_parent_and_orphan_subcalls_and_keeps_the_counts(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    folder = tmp_path / "codex/sessions/2026/11/04"
    folder.mkdir(parents=True)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["chat_sources"]["codex"] = {"app": "codex", "source_id": "pc", "root": str(tmp_path / "codex")}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    for n in range(21):
        sid = str(UUID(int=n + 1))
        write_transcript(tmp_path, sid, [record("user", f"theme{n}", sid, f"C:/theme/{n}", "2026-11-04T01:00:00Z")])
    for n in range(63):
        sid = str(UUID(int=n + 101))
        cwd = "C:/path/to/tkn_sample" if n < 60 else "C:/path/to/orphan"
        role = "assistant" if n == 62 else "user"
        rows = [{"type": "session_meta", "payload": {"id": sid, "cwd": cwd, "originator": "codex_exec"}},
                {"type": "response_item", "payload": {"type": "message", "role": role, "content": [{
                    "type": "output_text" if role == "assistant" else "input_text", "text": f"review {n}" * 60}]}}]
        (folder / f"rollout-2026-11-04T00-03-00-{sid}.jsonl").write_text(
            "".join(json.dumps({**r, "timestamp": "2026-11-04T00:03:00Z"}) + "\n" for r in rows), encoding="utf-8")

    def answer(payload):
        value = response(payload)
        alias = value["sections"][SECTIONS[0]][0]["evidenceIds"][0]
        if payload["scope"] == "addition":
            value["sections"][SECTIONS[0]] = [entry(g["evidence"][0]["id"], "追加の作業 " + g["folder"])
                                              for g in payload["workGroups"]]
            return value
        orphan = next((g for g in payload["workGroups"] if g["folder"] == "orphan"), None)
        helpers = [entry(e["id"], "関連レビュー" + str(i)) for i, e in enumerate(orphan["evidence"])] if orphan else []
        value["sections"][SECTIONS[0]] = [*helpers, *(entry(alias, f"作業{i}") for i in range(50))]
        value["sections"][SECTIONS[2]] = [entry(alias, "読込失敗の具体的な原因")]
        value["sections"][SECTIONS[3]] = [entry(alias, "本人の判断基準", basis="criterion")]
        return value

    calls = offline(monkeypatch, answer)
    result = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    metrics = read(result["days"][0]["metricsPath"])
    assert len(metrics["conversations"]) == 85 and metrics["totals"]["readFailures"]["not-found"] == 1
    assert sum(r["originator"] == "codex_exec" for r in metrics["conversations"]) == 63
    groups = calls[0][2]["workGroups"]
    assert len(groups) == 23 and sorted(g["subcalls"] for g in groups)[-2:] == [3, 60]
    packet = read(Path(result["reportPath"]).parent / str(DAY) / "day/input.json")
    assert 0 < packet["subcallChars"] * 5 <= packet["payloadChars"]
    assert all(any(not e.get("subcall") for e in g["evidence"]) for g in groups if g["interactive"])
    body = (note_folder / NOTE).read_text(encoding="utf-8").split("\n---\n", 1)[1]
    validated = read(Path(result["reportPath"]).parent / str(DAY) / "day/validation.json")["sections"]
    assert sum(e["text"].startswith("関連レビュー") for e in validated[SECTIONS[0]]) == 1
    assert 4 <= body.count("- 作業") <= 6 and len(body) <= 2000
    assert "読込失敗の具体的な原因" in body and "本人の判断基準" in body
    # The person edits the compressed diary. Previously covered, uncited sessions are not new work.
    note = note_folder / NOTE
    note.write_bytes(note.read_bytes().replace(b"\n", b"\r\n") + "本人の追記\r\n".encode())
    ts = (NOW - timedelta(hours=1)).timestamp()
    os.utime(note, (ts, ts))
    assert build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)["days"][0]["note"] == "kept"
    write_transcript(tmp_path, S3, [record("user", "新たなテーマ", S3, "C:/extra", "2026-11-04T12:03:00Z")])
    original = next(folder.glob("*" + str(UUID(int=101)) + ".jsonl"))
    late = str(UUID(int=999))
    (folder / original.name.replace(str(UUID(int=101)), late)).write_text(
        original.read_text(encoding="utf-8").replace(str(UUID(int=101)), late), encoding="utf-8")
    result = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    addition = next(payload for _, _, payload in calls if payload["scope"] == "addition")
    parent = next(g for g in addition["workGroups"] if g["folder"] == "tkn_sample")
    assert parent["interactive"] and parent["subcalls"] == 1 and len(parent["evidence"]) == 1
    assert result["days"][0]["note"] == "appended"
    after = note.read_bytes().decode()
    assert "本人の追記\r\n\r\n## 追加" in after and "\n" not in after.replace("\r\n", "")
    assert S3 in after.split("## 追加", 1)[1] and S1 in after.split("## 追加", 1)[1]
    folder = Path(result["reportPath"]).parent / str(DAY) / "addition"
    child = next(e for e in read(folder / "validation.json")["sections"][SECTIONS[0]] if "tkn_sample" in e["text"])
    assert child["citations"][0] == f"Claude Code {S1}"
    assert child["evidenceIds"][0].startswith(f"codex/pc/{late}@")


def test_optional_fields_pasted_quotes_and_failed_corrections(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path, max_input_chars=4000, max_context_chars=300, max_output_chars=600)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    write_transcript(tmp_path, S1, [
        record("user", "条件の <pasted_content>候補 A</pasted_content> を比較してから判断したい", S1,
               "C:/demo", "2026-11-04T01:00:00Z"),
        record("assistant", "AIだけが言ったこと", S1, "C:/demo", "2026-11-04T01:01:00Z"),
        record("user", "違う条件の <pasted_content>候補  A</pasted_content> を比較", S1, "C:/demo",
               "2026-11-04T01:02:00Z"),
    ])

    def answer(payload):
        value = response(payload)
        candidate = value["correctionChecks"][0]
        candidate["verdict"] = "false_positive"
        alias = candidate["evidenceId"]
        value["falsePositiveCorrections"] = [{"reason": "別案の依頼", "evidenceIds": [alias]}]
        first = next(e["id"] for g in payload["workGroups"] for e in g["evidence"] if e["line"] == 1)
        ai = next(e["id"] for g in payload["workGroups"] for e in g["evidence"] if e["role"] == "assistant")
        value["sections"][SECTIONS[0]] = [{"text": "本人が比較を依頼した", "evidenceIds": [alias], "carryoverId": None}]
        value["sections"][SECTIONS[1]] = [entry(ai, "要点を返した", userQuote="AIだけが言ったこと")]
        value["sections"][SECTIONS[3]] = [
            entry(first, "条件をそろえる", userQuote="条件の 候補 A を比較", basis="criterion")]
        return value

    calls = offline(monkeypatch, answer)
    result = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    day = result["days"][0]
    note = Path(day["previewPath"]).read_text(encoding="utf-8")
    assert result["complete"] and result["discardedQuotes"] == 1 and result["modelCalls"] == 1
    assert "確定訂正 0件" in note and "「条件の 候補 A を比較」" in note and "AIだけが言ったこと" not in note
    assert len(calls[0][1]) <= 4000 and len(note.split("\n---\n", 1)[1]) <= 600
    assert not (note_folder / NOTE).exists()


def test_corrupt_output_keeps_previous_note_and_a_later_day_can_run(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    offline(monkeypatch)
    assert build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)["complete"]
    original = (note_folder / NOTE).read_bytes()
    index = config.processes.state_root / "ai-dailies/notes.json"
    identity = read(index)["notes"][NOTE]
    write_transcript(tmp_path, S2, [record("user", "翌日の作業", S2, "C:/demo", "2026-11-05T03:00:00Z")])
    calls = offline(monkeypatch, lambda payload: {} if payload["date"] == str(DAY) else response(payload))
    result = build_ai_dailies(config, end=DAY + timedelta(days=1), days=2, dry_run=False,
                              no_cache=True, now=NOW + timedelta(days=1))
    assert not result["complete"] and [d["note"] for d in result["days"]] == ["error", "created"]
    assert len(calls) == 3 and (note_folder / NOTE).read_bytes() == original and read(index)["notes"][NOTE] == identity


def test_model_can_confirm_a_user_correction_without_regex_candidates(tmp_path, monkeypatch):
    path, _ = setup(tmp_path)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    turns = [("user", "表の並びを確認して"), ("assistant", "名前順で整理します"),
             ("user", "元の行順を保ってください"), ("user", "日付順も見られますか")]
    write_transcript(tmp_path, S1, [record(role, text, S1, "C:/demo", f"2026-11-04T01:0{i}:00Z")
                                    for i, (role, text) in enumerate(turns)])
    overview = "表の整理方法を見直した。元資料と照合できるように行の順序を保った。"

    def answer(payload):
        value = response(payload)
        assert value["correctionChecks"] == []
        ids = {e["text"]: e["id"] for g in payload["workGroups"] for e in g["evidence"]}
        correction, question = ids[turns[2][1]], ids[turns[3][1]]
        value["description"] = overview
        value["correctionChecks"] = [{"evidenceId": correction, "verdict": "confirmed"},
                                     {"evidenceId": question, "verdict": "false_positive"}]
        value["sections"][SECTIONS[3]] = [entry(correction, "照合には元の行順が必要", basis="correction"),
                                         entry(question, "日付順を好む", basis="preference")]
        return value

    offline(monkeypatch, answer)
    run = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    assert run["complete"] and run["modelCalls"] == 1
    day, = run["days"]
    head, body = Path(day["previewPath"]).read_text(encoding="utf-8").split("\n---\n", 1)
    assert yaml.safe_load(head[4:])["description"] == overview
    assert "照合には元の行順が必要" in body and "日付順を好む" not in body
    metrics = read(day["metricsPath"])
    assert metrics["totals"]["correctionCandidates"] == metrics["totals"]["uncheckedCorrectionCandidates"] == 0
    assert metrics["totals"]["confirmedCorrections"] == 1
    omitted, = day["extractions"][0]["falsePositiveCorrections"]
    assert metrics["correctionVerdicts"][omitted["evidenceIds"][0]] == "false_positive"


def test_verdicts_exclusions_and_quiet_day_are_reflected_in_the_published_page(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    turns = ["会社の環境で使って改善案が挙がりました", "違う案も比較して", "違う点は何ですか",
             "違う、その方法では出所を追えないので出典を先に確認して", "設定を反映した"]
    rows = [record("user", text, S1, "C:/demo", f"2026-11-04T01:0{i}:00Z") for i, text in enumerate(turns)]
    rows.insert(3, record("assistant", "出典を省略して概要を書きます", S1, "C:/demo", "2026-11-04T01:02:30Z"))
    write_transcript(tmp_path, S1, rows)

    def answer(payload):
        value = response(payload)
        ids = {e["text"]: e["id"] for g in payload["workGroups"] for e in g["evidence"]}
        work, alternative, question, correction, completed = [ids[t] for t in turns]
        value["correctionChecks"] = [{"evidenceId": a, "verdict": v} for a, v in (
            (alternative, "false_positive"), (question, "insufficient"), (correction, "confirmed"))]
        value["falsePositiveCorrections"] = [{"evidenceIds": [alternative], "reason": "別案の相談"},
                                             {"evidenceIds": [work], "reason": "通常の改善依頼"}]
        value["discardedAsChangelog"] = [{"evidenceIds": [completed], "reason": "設定反映のみ"}]
        quote = "出典を先に確認して"
        value["sections"][SECTIONS[0]] = [entry(correction, "出所を追える調査方法を検討した", userQuote=quote),
                                         entry(completed, "設定を反映した")]
        value["sections"][SECTIONS[2]] = [entry(correction, "出所を示せず作業が戻った", userQuote=quote),
                                         entry(work, "異なる環境で結果が揃わなかった"), entry(work, "余分な事例")]
        value["sections"][SECTIONS[3]] = [
            *(entry(work, "一度の依頼を誤って一般化", basis=b) for b in ("request", "handoff", "scope")),
            entry(work, "一度の依頼を判断基準として再掲", basis="criterion"),
            entry(question, "不確かな訂正", basis="correction"), entry(alternative, "別案を好む", basis="preference"),
            entry(correction, "判断を説明するには出典が要る", userQuote=quote, basis="criterion"),
        ]
        value["descriptionSources"] = [{"section": SECTIONS[2], "index": 3}]
        return value

    offline(monkeypatch, answer)
    run = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    day = run["days"][0]
    validation = read(Path(run["reportPath"]).parent / str(DAY) / "day/validation.json")
    head, body = Path(day["previewPath"]).read_text(encoding="utf-8").split("\n---\n", 1)
    assert yaml.safe_load(head[4:])["description"] != validation["description"]
    assert body.count("「出典を先に確認して」") == 1 and "「出典を先に確認して」 — 判断を説明" in body
    excluded = ("設定を反映した", "一度の依頼", "不確かな訂正", "別案を好む", "余分な事例")
    assert all(word not in body for word in excluded)
    assert "確定訂正 1件" in body and not (note_folder / NOTE).exists()
    audit, = read(run["reportPath"])["days"][0]["extractions"]
    for name in ("falsePositiveCorrections", "discardedAsChangelog"):
        assert audit[name] == validation[name] and audit[name][0]["evidenceIds"][0].startswith("claude-code/pc/")
    assert set(audit["correctionVerdicts"].values()) == {"confirmed", "false_positive", "insufficient"}


def test_fourteen_day_chain_requires_current_evidence_and_stops_after_resolution(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    start = DAY - timedelta(days=13)
    seed = note_folder / f"ai-dailies/2026/{start - timedelta(days=1):%Y%m%d} AI.md"
    seed.parent.mkdir(parents=True)
    seed.write_text("## 持ち越し\n- 検証を続ける\n- 古い調査\n- 別の修正\n- 未確認の論点\n", encoding="utf-8")
    for n in range(14):
        sid = str(UUID(int=n + 100))
        when = f"{start + timedelta(days=n)}T03:00:00Z"
        write_transcript(tmp_path, sid, [record("user", f"検証の進捗{n}", sid, "C:/demo", when)])
    before = tree(note_folder)

    def answer(payload):
        value = response(payload)
        n = (DAY.fromisoformat(payload["date"]) - start).days
        alias = value["sections"][SECTIONS[0]][0]["evidenceIds"][0]
        statuses = value["carryoverStatuses"]
        if n == 13:
            assert statuses == []
            return value
        assert [r["id"] for r in statuses] == (["C1", "C2", "C3", "C4"] if n == 0 else ["C1"])
        statuses[0].update(status="resolved" if n == 12 else "progressed" if n == 0 else "still_open",
                           evidenceIds=[alias])
        carry = value["sections"][SECTIONS[4]]
        carry.append(entry(alias, f"当日の検証{n}が未完了", carryoverId="C1"))
        if n == 0:
            statuses[2].update(status="resolved", evidenceIds=[alias])
            statuses[3].update(status="still_open", evidenceIds=["e999"])
            for row in statuses[1:]:
                carry.append(entry(alias, f"書き写そうとした項目{row['id']}", carryoverId=row["id"]))
        return value

    calls = offline(monkeypatch, answer)
    run = build_ai_dailies(config, end=DAY, days=14, dry_run=True, now=NOW)
    assert run["complete"] and len(calls) == 14 and before == tree(note_folder)
    for i, day in enumerate(run["days"]):
        carry = Path(day["previewPath"]).read_text(encoding="utf-8").split("## 持ち越し\n", 1)[1]
        assert "書き写そうとした項目" not in carry
        assert f"検証{i}が未完了" in carry if i < 12 else carry.strip() == "なし"
    audit = run["days"][0]["extractions"][0]["carryoverStatuses"]
    assert [r["status"] for r in audit] == ["progressed", "untouched", "resolved", "untouched"]
    assert audit[0]["evidenceIds"][0].startswith("claude-code/pc/") and audit[3]["evidenceIds"] == []


def test_api_profile_budget_is_shared_across_days_and_cache_hits_do_not_consume_it(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path, genai_profile="local")
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["genai_profiles"] = {"local": {"provider": "ollama", "model": "test-model", "limits": {"max_calls": 1}}}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    write_transcript(tmp_path, S2, [record("user", "前日の依頼", S2, "C:/demo", "2026-11-03T01:00:00Z")])
    calls = offline(monkeypatch)
    first = build_ai_dailies(config, end=DAY, days=2, dry_run=False, now=NOW)
    assert first["modelCalls"] == 1 and len(calls) == 1 and not first["complete"]
    assert "max_calls" in first["days"][1]["reason"] and not (note_folder / NOTE).exists()
    assert first["usage"]["inputTokens"] == 10
    again = build_ai_dailies(config, end=DAY, days=2, dry_run=False, now=NOW)
    assert again["complete"] and again["cacheHits"] == 1 and again["modelCalls"] == 1 and (note_folder / NOTE).is_file()


def test_codex_review_regressions(tmp_path, monkeypatch):
    from tkn_genai_chat_note.ai_daily_context import dream_headings
    from tkn_genai_chat_note.ai_daily_render import item_line
    from tkn_genai_chat_note.safety import redact

    # P1: JSON-formatted credentials are redacted before model calls and logs.
    raw_json = '{"api_key": "abcdefgh1234567890", "password": "secretpassword123456"}'
    masked = redact(raw_json)
    assert "abcdefgh1234567890" not in masked and "secretpassword123456" not in masked

    # P2: Parent-first citation keeps the actual supporting subcall citation on paper.
    line = item_line({
        "text": "サブ作業を親テーマにまとめた",
        "userQuote": "",
        "actions": [],
        "citations": [f"Claude Code {S1}", f"Codex {S2}"],
        "evidenceCitations": [f"Codex {S2}"],
    })
    assert f"Claude Code {S1}" in line and f"Codex {S2}" in line

    # P3: Only candidate/tendency titles in the memory index are read.
    path, note_folder = setup(tmp_path)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["notes"]["ai_memories"] = {"dir": "memories"}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    dream = note_folder / "memories/AI Memory Staging.md"
    dream.parent.mkdir(parents=True)
    dream.write_text("## tendency\n- [[ref|AGENTS.mdに事前確認手順を足す]] 内容（2026-W44）\n", encoding="utf-8")
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    assert "AGENTS.mdに事前確認手順を足す" in dream_headings(config.notes, DAY)

    # P2: Failed regeneration preserves persisted metrics and passes existing note to next day.
    day1 = DAY - timedelta(days=1)
    write_transcript(tmp_path, S2, [record("user", "前日の作業", S2, "C:/demo", "2026-11-03T01:00:00Z")])
    offline(monkeypatch, lambda p: {
        **response(p),
        "sections": {
            **response(p)["sections"],
            SECTIONS[4]: [entry(response(p)["sections"][SECTIONS[0]][0]["evidenceIds"][0], "前日の未解決タスク")],
        },
    })
    built = build_ai_dailies(config, end=day1, days=1, dry_run=False, now=NOW)
    assert built["days"][0]["note"] == "created"
    persisted_metrics = Path(built["days"][0]["metricsPath"])
    before_metrics = persisted_metrics.read_text(encoding="utf-8")

    seen_carry: list[list[dict[str, str]]] = []

    def fail_day1(payload):
        if payload["date"] == day1.isoformat():
            return {"bad": True}
        seen_carry.append(payload["referenceOnly"]["previousCarryovers"])
        return response(payload)

    write_transcript(tmp_path, S2, [
        record("user", "前日の作業", S2, "C:/demo", "2026-11-03T01:00:00Z"),
        record("user", "追記された依頼", S2, "C:/demo", "2026-11-03T02:00:00Z"),
    ])
    offline(monkeypatch, fail_day1)
    rerun = build_ai_dailies(config, end=DAY, days=2, dry_run=False, no_cache=True, now=NOW + timedelta(hours=1))
    assert rerun["days"][0]["note"] == "error" and "metricsKept" in rerun["days"][0]
    assert persisted_metrics.read_text(encoding="utf-8") == before_metrics
    assert seen_carry and any("前日の未解決タスク" in c["text"] for c in seen_carry[0])


def test_same_repo_name_different_cwd_not_merged_and_actions_scoped_by_group(tmp_path, monkeypatch):
    from test_ai_dailies import result, use

    path, note_folder = setup(tmp_path)
    # Same folder basename `app`, different parent directories and no shared Action: do not merge.
    write_transcript(
        tmp_path, S1, [record("user", "Work A の調査 " * 40, S1, "C:/workspace-a/app", "2026-11-04T01:00:00Z")]
    )
    write_transcript(tmp_path, S2, [
        use("t1", "Read", {"file_path": "C:/workspace-b/app/m.txt"}, S2, "C:/workspace-b/app", "2026-11-04T01:05:00Z"),
        result("t1", "File does not exist.", S2, "C:/workspace-b/app", "2026-11-04T01:05:01Z", error=True),
    ])
    write_transcript(
        tmp_path, S3, [record("user", "Unrelated work C " * 40, S3, "C:/other-c", "2026-11-04T02:00:00Z")]
    )
    config = load_app_config(explicit_path=path, cwd=tmp_path)

    def answer(payload):
        # S1 (workspace-a/app), S2 (workspace-b/app subcall), S3 (other-c) must stay 3 separate groups.
        assert len(payload["workGroups"]) == 3
        s3_group = next(g for g in payload["workGroups"] if g["folder"] == "other-c")
        s3_alias = s3_group["evidence"][0]["id"]
        val = response(payload)
        # Try linking S3's item to S1's Action (`20261101 Build the importer`): must be discarded.
        val["sections"][SECTIONS[0]] = [entry(s3_alias, "別の作業Cを進めた", actions=["20261101 Build the importer"])]
        return val

    offline(monkeypatch, answer)
    res = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    _, body = Path(res["days"][0]["previewPath"]).read_text(encoding="utf-8").split("\n---\n", 1)
    assert "[[20261101 Build the importer]]" not in body


def test_truncated_append_only_marks_actually_appended_sessions_as_covered(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path, max_output_chars=260)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    note = note_folder / NOTE
    note.parent.mkdir(parents=True)
    # Person-edited note with room for only one appended line.
    note.write_text(
        "---\ntype: aiDaily\ntitle: \"20261104 AI\"\nupdated: \"2026-11-04T09:00:00+09:00\"\n"
        "created: \"2026-11-04T09:00:00+09:00\"\nnoteId: \"id-1\"\n---\n\n"
        + ("あ" * 160) + "\n",
        encoding="utf-8",
    )
    old = (NOW - timedelta(hours=2)).timestamp()
    import os
    os.utime(note, (old, old))
    write_transcript(tmp_path, S2, [record("user", "遅れて届いた作業2", S2, "C:/other2", "2026-11-04T05:00:00Z")])

    def answer(payload):
        val = response(payload)
        g_ids = [g["evidence"][0]["id"] for g in payload["workGroups"]]
        val["sections"][SECTIONS[0]] = [
            entry(g_ids[0], "最初に収まった作業テーマの要約です"),
            entry(g_ids[1], "文字数制限で溢れる2件目の作業テーマの要約です"),
        ]
        return val

    offline(monkeypatch, answer)
    res = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    assert res["days"][0]["note"] == "appended"
    assert res["days"][0]["omittedAdditions"] == 1
    assert res["complete"] is False
    state = read(tmp_path / "work/state/ai-dailies/notes.json")["notes"][NOTE]
    assert len(state["coveredSessions"]) == 1


def test_prefixed_env_api_keys_are_redacted_without_masking_env_var_name():
    from tkn_genai_chat_note.safety import redact

    raw = (
        'AZURE_OPENAI_API_KEY="dummysecretvalue1234567890" '
        '$env:OPENAI_API_KEY = "anotherdummyvalue123456" '
        'AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY '
        'api_key_env: AZURE_OPENAI_API_KEY'
    )
    masked = redact(raw)
    assert "dummysecretvalue1234567890" not in masked
    assert "anotherdummyvalue123456" not in masked
    assert "wJalrXUtnFEMI" not in masked
    assert "api_key_env: AZURE_OPENAI_API_KEY" in masked


def test_kept_rerun_preserves_previously_confirmed_non_regex_correction(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    write_transcript(tmp_path, S1, [
        record("user", "表の並びを確認して", S1, "C:/demo", "2026-11-04T01:00:00Z"),
        record("assistant", "名前順で整理します", S1, "C:/demo", "2026-11-04T01:01:00Z"),
        record("user", "元の行順を保ってください", S1, "C:/demo", "2026-11-04T01:02:00Z"),
    ])
    config = load_app_config(explicit_path=path, cwd=tmp_path)

    def answer(payload):
        val = response(payload)
        assert val["correctionChecks"] == []
        ids = {e["text"]: e["id"] for g in payload["workGroups"] for e in g["evidence"]}
        val["correctionChecks"] = [{"evidenceId": ids["元の行順を保ってください"], "verdict": "confirmed"}]
        return val

    offline(monkeypatch, answer)
    first = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    assert first["days"][0]["note"] == "created"
    first_metrics = read(first["days"][0]["metricsPath"])
    assert first_metrics["totals"]["correctionCandidates"] == 0
    assert first_metrics["totals"]["confirmedCorrections"] == 1
    assert list(first_metrics["correctionChecks"].values()) == [True]

    # User edits the diary; rerun with no new conversations returns `kept` without re-extracting.
    note = note_folder / NOTE
    note.write_text(note.read_text(encoding="utf-8") + "\n本人の追記\n", encoding="utf-8")
    old = (NOW - timedelta(hours=2)).timestamp()
    os.utime(note, (old, old))
    second = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    assert second["days"][0]["note"] == "kept"
    second_metrics = read(second["days"][0]["metricsPath"])
    assert second_metrics["totals"]["confirmedCorrections"] == 1
    assert second_metrics["correctionChecks"] == first_metrics["correctionChecks"]
    assert second_metrics["correctionVerdicts"] == first_metrics["correctionVerdicts"]


def test_changelog_only_day_allows_statistics_only_diary_but_rejects_unexplained_empty(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    write_transcript(tmp_path, S1, [
        record("user", "リリース完了報告だけ確認した", S1, "C:/demo", "2026-11-04T01:00:00Z"),
    ])
    config = load_app_config(explicit_path=path, cwd=tmp_path)

    def changelog_only(payload):
        eid = payload["workGroups"][0]["evidence"][0]["id"]
        return {
            "description": "当日はリリース完了報告のみで掲載対象の作業テーマはなく、統計だけを記録した。",
            "sections": {name: [] for name in SECTIONS},
            "correctionChecks": [],
            "discardedAsChangelog": [{"evidenceIds": [eid], "reason": "リリース完了報告のみ"}],
            "falsePositiveCorrections": [],
            "carryoverStatuses": [],
            "descriptionSources": [],
        }

    offline(monkeypatch, changelog_only)
    res = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    assert res["complete"] is True
    assert res["modelCalls"] == 1
    assert res["days"][0]["note"] == "would-create"
    preview = Path(res["days"][0]["previewPath"]).read_text(encoding="utf-8")
    assert "## 今日やったこと\n\nなし" in preview
    assert "- 統計：" in preview

    def unexplained_empty(payload):
        return {
            "description": "特に何もなかった。",
            "sections": {name: [] for name in SECTIONS},
            "correctionChecks": [],
            "discardedAsChangelog": [],
            "falsePositiveCorrections": [],
            "carryoverStatuses": [],
            "descriptionSources": [],
        }

    offline(monkeypatch, unexplained_empty)
    bad = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW, no_cache=True)
    assert bad["complete"] is False
    assert bad["days"][0]["note"] == "error"


def test_multiday_run_keeps_saved_previous_note_when_previous_day_has_no_conversations(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    # Day 1 (2026-11-03) has a saved diary with a carryover, but no conversations in input.
    prev_note = note_folder / "ai-dailies/2026/20261103 AI.md"
    prev_note.parent.mkdir(parents=True, exist_ok=True)
    prev_note.write_text(
        "## 持ち越し\n\n- 前日の未完了タスクを確認する（Claude Code prev-1）\n",
        encoding="utf-8",
    )
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    seen_carry: list[list[dict[str, str]]] = []

    def answer(payload):
        seen_carry.append(payload["referenceOnly"]["previousCarryovers"])
        return response(payload)

    offline(monkeypatch, answer)
    res = build_ai_dailies(config, end=DAY, days=2, dry_run=True, now=NOW)
    assert [d["note"] for d in res["days"]] == ["no-conversations", "would-create"]
    assert seen_carry == [[{"id": "C1", "text": "前日の未完了タスクを確認する"}]]


def test_retroactive_diary_excludes_same_week_dreams_and_future_action_logs(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["notes"]["ai_memories"] = {"dir": "memories"}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    dreams = note_folder / "ai-dreams/2026"
    dreams.mkdir(parents=True)
    # DAY is 2026-11-04 (Wednesday of 2026-W45). W44 closed 2026-11-01; W45 closes 2026-11-08.
    (note_folder / "memories").mkdir()
    (note_folder / "memories/AI Memory Staging.md").write_text(
        "## candidate\n- [[a|候補44]] 概要（2026-W44）\n- [[b|候補45]] 概要（2026-W45）\n", encoding="utf-8")
    action = note_folder / "notes/actions/2026" / f"{ACTION}.md"
    with action.open("a", encoding="utf-8") as f:
        f.write(
            "## Log\n"
            "### 2026-11-03\n"
            "- DECIDED (user): 当日の前提方針\n"
            "### 2026-11-20\n"
            "- DONE (Codex): 後日の完了結果\n"
            "- 2026-11-21 決定（本人）：さらに後日の決定\n"
        )
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    seen_notes: list[str] = []

    def answer(payload):
        seen_notes.append(payload["referenceOnly"]["notes"])
        return response(payload)

    offline(monkeypatch, answer)
    res = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    assert res["complete"] is True
    notes = seen_notes[0]
    assert "候補44" in notes and "候補45" not in notes
    assert "当日の前提方針" in notes
    assert "後日の完了結果" not in notes
    assert "さらに後日の決定" not in notes


def test_review3_regressions(tmp_path, monkeypatch):
    from tkn_genai_chat_note.ai_daily_render import item_line
    from tkn_genai_chat_note.safety import redact

    # P1: Credentials containing symbols (quoted and unquoted) are completely redacted.
    raw_secret = (
        'password="P@ss!w0rd#2026" '
        "token='abc!def@12345' "
        "DB_PASSWORD=P@ss!w0rd#2026xyz"
    )
    masked = redact(raw_secret)
    for leaked in ("P@ss", "w0rd", "#2026", "abc!def", "12345", "2026xyz"):
        assert leaked not in masked

    # P3: Shortening two long citations keeps the parent citation when it is also direct evidence.
    parent = f"Claude Code {S1}"
    child = f"Codex {S2}"
    rendered = item_line({
        "text": "親作業と子レビューをまとめた", "userQuote": "", "actions": [],
        "citations": [parent, child], "evidenceCitations": [child, parent],
    })
    assert parent in rendered and child not in rendered

    # P2: Non-confirmed correction claim in trouble section & whitespace-collapsed userQuote are rejected.
    path, note_folder = setup(tmp_path)
    write_transcript(tmp_path, S1, [
        record("user", "行1の前提。\n\n行2で基準を明示した", S1, "C:/demo", "2026-11-04T01:00:00Z"),
        record("assistant", "承知しました", S1, "C:/demo", "2026-11-04T01:01:00Z"),
        record("user", "別の見方もありますか", S1, "C:/demo", "2026-11-04T01:02:00Z"),
    ])
    config = load_app_config(explicit_path=path, cwd=tmp_path)

    def answer_checks(payload):
        val = response(payload)
        ids = {e["line"]: e["id"] for g in payload["workGroups"] for e in g["evidence"]}
        val["correctionChecks"] = [{"evidenceId": ids[3], "verdict": "false_positive"}]
        val["falsePositiveCorrections"] = [{"evidenceIds": [ids[3]], "reason": "通常の質問"}]
        val["sections"][SECTIONS[2]] = [entry(ids[3], "本人が直前の提案を訂正した")]
        val["sections"][SECTIONS[3]] = [
            entry(ids[1], "複数行にまたがる引用は弾く", userQuote="行1の前提。 行2で基準を明示した", basis="criterion"),
            entry(ids[1], "同一行の連続引用は残す", userQuote="行2で基準を明示した", basis="criterion"),
        ]
        return val

    offline(monkeypatch, answer_checks)
    res = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    body = Path(res["days"][0]["previewPath"]).read_text(encoding="utf-8")
    assert "本人が直前の提案を訂正した" not in body
    assert "「行1の前提。 行2で基準を明示した」" not in body
    assert "「行2で基準を明示した」" in body


def test_appended_session_hash_change_reevaluates_and_keeps_confirmed_correction(tmp_path, monkeypatch):
    path, note_folder = setup(tmp_path)
    turns = [
        record("user", "表の並びを確認して", S1, "C:/demo", "2026-11-04T01:00:00Z"),
        record("assistant", "名前順で整理します", S1, "C:/demo", "2026-11-04T01:01:00Z"),
        record("user", "元の行順を保ってください", S1, "C:/demo", "2026-11-04T01:02:00Z"),
    ]
    write_transcript(tmp_path, S1, turns)
    config = load_app_config(explicit_path=path, cwd=tmp_path)

    def answer(payload):
        val = response(payload)
        ids = {e["text"]: e["id"] for g in payload["workGroups"] for e in g["evidence"]}
        val["correctionChecks"] = [{"evidenceId": ids["元の行順を保ってください"], "verdict": "confirmed"}]
        return val

    offline(monkeypatch, answer)
    first = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    old_eid = next(iter(read(first["days"][0]["metricsPath"])["correctionChecks"]))

    # User edits diary, and the same session file receives an additional turn on the next day (hash changes).
    note = note_folder / NOTE
    note.write_text(note.read_text(encoding="utf-8") + "\n本人の追記\n", encoding="utf-8")
    old_ts = (NOW - timedelta(hours=2)).timestamp()
    os.utime(note, (old_ts, old_ts))
    write_transcript(tmp_path, S1, [
        *turns,
        record("user", "翌日の続き", S1, "C:/demo", "2026-11-05T01:00:00Z"),
    ])
    second = build_ai_dailies(config, end=DAY, dry_run=False, now=NOW)
    assert second["days"][0]["note"] == "kept"
    second_metrics = read(second["days"][0]["metricsPath"])
    assert second_metrics["totals"]["confirmedCorrections"] == 1
    new_eid = next(iter(second_metrics["correctionChecks"]))
    assert new_eid != old_eid and second_metrics["correctionChecks"][new_eid] is True


def test_single_day_undated_assistant_message_supplies_evidence(tmp_path, monkeypatch):
    from tests.test_ai_dailies import slash_command

    path, _ = setup(tmp_path)
    write_transcript(tmp_path, S1, [
        *slash_command(S1, "C:/demo", "2026-11-04T01:00:00Z"),
        record("assistant", [{"type": "text", "text": "日時のない作業応答"}], S1, "C:/demo", ""),
    ])
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    offline(monkeypatch)
    res = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW)
    assert res["complete"] is True
    assert res["days"][0]["note"] == "would-create"


def test_per_agent_dailies_split_files_profiles_and_carryover_chains(tmp_path, monkeypatch):
    from tkn_genai_chat_note.runtime import PipelineError

    path, note_folder = setup(tmp_path)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["schema_version"] = "13.0.0"
    doc["notes"]["ai_dailies"] = {
        "dir": "ai-dailies/{date:%Y}",
        "filename": "{date:%Y%m%d} {agent}.md",
    }
    doc["processes"]["ai_dailies"] = {
        "genai_profile": "claude-default",
        "agent_profiles": {"claude-code": "claude-default", "codex": "codex-default"},
    }
    doc["chat_sources"]["codex-win"] = {"app": "codex", "source_id": "pc-win", "root": str(tmp_path / "codex-win")}
    doc["chat_sources"]["codex-wsl"] = {"app": "codex", "source_id": "pc-wsl", "root": str(tmp_path / "codex-wsl")}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")

    # Day 1 (2026-11-03): Claude Code + Codex (Windows).
    c1 = str(UUID(int=201))
    x1 = str(UUID(int=202))
    x2 = str(UUID(int=203))
    write_transcript(tmp_path, c1, [record("user", "Claude側の1日目作業", c1, "C:/demo", "2026-11-03T01:00:00Z")])
    (tmp_path / "codex-win/sessions/2026/11/03").mkdir(parents=True)
    (tmp_path / "codex-win/sessions/2026/11/03" / f"rollout-2026-11-03T01-00-00-{x1}.jsonl").write_text(
        json.dumps({"type": "session_meta", "timestamp": "2026-11-03T01:00:00Z",
                    "payload": {"id": x1, "cwd": "C:/demo", "originator": "codex_cli_rs"}}) + "\n"
        + json.dumps({"type": "response_item", "timestamp": "2026-11-03T01:00:01Z",
                      "payload": {"type": "message", "role": "user",
                                  "content": [{"type": "input_text", "text": "Codex側の1日目作業"}]}}) + "\n",
        encoding="utf-8",
    )
    # Day 2 (2026-11-04): Claude Code (S1 from setup) + Codex (WSL) merged into Codex.
    (tmp_path / "codex-wsl/sessions/2026/11/04").mkdir(parents=True)
    (tmp_path / "codex-wsl/sessions/2026/11/04" / f"rollout-2026-11-04T02-00-00-{x2}.jsonl").write_text(
        json.dumps({"type": "session_meta", "timestamp": "2026-11-04T02:00:00Z",
                    "payload": {"id": x2, "cwd": "C:/demo", "originator": "codex_cli_rs"}}) + "\n"
        + json.dumps({"type": "response_item", "timestamp": "2026-11-04T02:00:01Z",
                      "payload": {"type": "message", "role": "user",
                                  "content": [{"type": "input_text", "text": "Codex側の2日目作業"}]}}) + "\n",
        encoding="utf-8",
    )

    def answer(payload):
        val = response(payload)
        eid = val["sections"][SECTIONS[0]][0]["evidenceIds"][0]
        agent = payload["agent"]
        if payload["date"] == "2026-11-03":
            val["sections"][SECTIONS[4]] = [entry(eid, f"{agent}側の未解決タスクが残っている")]
        return val

    calls = offline(monkeypatch, answer)
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    res = build_ai_dailies(config, end=DAY, days=2, dry_run=False, now=NOW)
    assert res["complete"] is True
    assert len(res["days"]) == 4
    assert all(d["note"] == "created" for d in res["days"])

    # Separate files and agent frontmatter.
    for day_str, label in (("20261103", "Codex"), ("20261103", "Claude Code"),
                           ("20261104", "Codex"), ("20261104", "Claude Code")):
        note_path = note_folder / "ai-dailies/2026" / f"{day_str} {label}.md"
        assert note_path.is_file()
        head = yaml.safe_load(note_path.read_text(encoding="utf-8").split("\n---\n", 1)[0][4:])
        assert head["title"] == f"{day_str} {label}"
        assert head["agent"] == label

    # Per-agent profile routing.
    by_agent_day = {(p["agent"], p["date"]): (prof.provider, p) for prof, _, p in calls}
    assert by_agent_day[("Codex", "2026-11-03")][0] == "codex"
    assert by_agent_day[("Codex", "2026-11-04")][0] == "codex"
    assert by_agent_day[("Claude Code", "2026-11-03")][0] == "claude-code"
    assert by_agent_day[("Claude Code", "2026-11-04")][0] == "claude-code"

    # Independent carryover chains per agent.
    assert by_agent_day[("Codex", "2026-11-04")][1]["referenceOnly"]["previousCarryovers"] == [
        {"id": "C1", "text": "Codex側の未解決タスクが残っている"}
    ]
    assert by_agent_day[("Claude Code", "2026-11-04")][1]["referenceOnly"]["previousCarryovers"] == [
        {"id": "C1", "text": "Claude Code側の未解決タスクが残っている"}
    ]

    # Per-agent metrics files.
    metrics_dir = tmp_path / "work/data/ai-dailies/metrics/2026"
    assert (metrics_dir / "2026-11-04-codex.json").is_file()
    assert (metrics_dir / "2026-11-04-claude-code.json").is_file()
    assert read(metrics_dir / "2026-11-04-codex.json")["agent"] == "Codex"

    # --agent filters to a single agent, and --profile overrides agent_profiles.
    calls.clear()
    override_cfg = load_app_config(
        explicit_path=path, cwd=tmp_path, overrides={"profile": "claude-default"}, ai_dailies=True
    )
    filtered = build_ai_dailies(override_cfg, end=DAY, dry_run=True, now=NOW, no_cache=True, agents=["codex"])
    assert len(filtered["days"]) == 1 and filtered["days"][0]["app"] == "codex"
    assert calls[0][0].provider == "claude-code"

    # --no-ai works per agent too.
    mech = build_ai_dailies(config, end=DAY, dry_run=True, now=NOW, no_ai=True, agents=["claude-code"])
    assert len(mech["days"]) == 1 and mech["days"][0]["agent"] == "Claude Code"

    # --agent without {agent} template fails loudly, and unsupported agents are rejected.
    with pytest.raises(PipelineError, match="unsupported --agent"):
        build_ai_dailies(config, end=DAY, dry_run=True, now=NOW, agents=["antigravity"])
    plain_path, _ = setup(tmp_path / "plain")
    plain_cfg = load_app_config(explicit_path=plain_path, cwd=tmp_path / "plain")
    with pytest.raises(PipelineError, match="\\{agent\\}"):
        build_ai_dailies(plain_cfg, end=DAY, dry_run=True, now=NOW, agents=["codex"])

    # Missing Claude Code source does not block Codex rebuilds, and marks Claude Code deferred (not stale).
    doc["chat_sources"]["claude"]["root"] = str(tmp_path / "missing-claude")
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    partial_cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    codex_rerun = build_ai_dailies(partial_cfg, end=DAY, dry_run=False, now=NOW, agents=["codex"])
    assert codex_rerun["incompleteInputs"] == ""
    assert codex_rerun["days"][0]["note"] == "unchanged"

    both_partial = build_ai_dailies(partial_cfg, end=DAY, dry_run=True, now=NOW)
    by_partial = {d["app"]: d for d in both_partial["days"]}
    assert by_partial["claude-code"]["note"] == "deferred"
    assert by_partial["codex"]["note"] == "unchanged"
    assert both_partial["complete"] is False

    # Disabling a source (not unreadable) reports existing note as stale.
    doc["chat_sources"]["claude"]["enabled"] = False
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    disabled_cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    stale_run = build_ai_dailies(disabled_cfg, end=DAY, dry_run=True, now=NOW)
    by_app = {d["app"]: d for d in stale_run["days"]}
    assert by_app["claude-code"]["note"] == "stale"
    assert by_app["codex"]["note"] == "unchanged"

    # Changing another agent's profile in agent_profiles does not invalidate Codex's cache.
    doc["processes"]["ai_dailies"]["agent_profiles"]["claude-code"] = "copilot-default"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    cache_cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    cached_codex = build_ai_dailies(cache_cfg, end=DAY, dry_run=True, now=NOW, agents=["codex"])
    assert cached_codex["cacheHits"] == 1 and cached_codex["modelCalls"] == 0

    # A codex_exec subcall in the same folder/window as a Claude Code parent folds into Claude Code's diary.
    sub_id = str(UUID(int=209))
    doc["chat_sources"]["claude"]["root"] = str(tmp_path / "claude")
    doc["chat_sources"]["claude"]["enabled"] = True
    doc["processes"]["ai_dailies"]["agent_profiles"]["claude-code"] = "claude-default"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    (tmp_path / "codex-win/sessions/2026/11/04").mkdir(parents=True, exist_ok=True)
    (tmp_path / "codex-win/sessions/2026/11/04" / f"rollout-2026-11-04T00-05-00-{sub_id}.jsonl").write_text(
        json.dumps({"type": "session_meta", "timestamp": "2026-11-04T00:05:00Z",
                    "payload": {"id": sub_id, "cwd": "C:/path/to/tkn_sample", "originator": "codex_exec"}}) + "\n"
        + json.dumps({"type": "response_item", "timestamp": "2026-11-04T00:05:01Z",
                      "payload": {"type": "message", "role": "user",
                                  "content": [{"type": "input_text", "text": "レビューを実行"}]}}) + "\n",
        encoding="utf-8",
    )
    fold_cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    fold_run = build_ai_dailies(fold_cfg, end=DAY, dry_run=False, now=NOW, no_cache=True)
    by_fold = {d["app"]: d for d in fold_run["days"]}
    assert by_fold["claude-code"]["conversations"] == 2
    assert by_fold["codex"]["conversations"] == 1

    # Missing Codex source must defer rebuilding Claude Code's diary so folded codex_exec subcalls are not lost.
    doc["chat_sources"]["codex-win"]["root"] = str(tmp_path / "missing-codex")
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    missing_codex_cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    claude_guard = build_ai_dailies(missing_codex_cfg, end=DAY, dry_run=False, now=NOW, agents=["claude-code"])
    assert claude_guard["days"][0]["note"] == "deferred"
    assert claude_guard["complete"] is False
