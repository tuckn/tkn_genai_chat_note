"""Exercise the weekly CLI, real daily artifacts and an offline Bridge provider."""

import json
import logging
import os
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from test_ai_dailies import ACTION, DAY, JST, NOW, S1, configure
from test_ai_daily_generation import offline
from tkn_genai_bridge import OutputValidationError

from tkn_genai_chat_note.ai_dailies import build_ai_dailies
from tkn_genai_chat_note.ai_daily_generation import DailyProfile
from tkn_genai_chat_note.ai_dream_generation import bound, validate
from tkn_genai_chat_note.ai_dream_history import adoption, baton
from tkn_genai_chat_note.ai_dream_input import matches
from tkn_genai_chat_note.ai_dreams import _weeks, body, build_ai_dreams
from tkn_genai_chat_note.cli import main
from tkn_genai_chat_note.config import load_app_config
from tkn_genai_chat_note.runtime import PipelineError
from tkn_genai_chat_note.usage_report import collect_usage

NEXT = datetime(2026, 11, 16, 5, tzinfo=JST)
WEEK = "2026-W45"


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def diary(note_folder, day, agent="Codex", body="同じ入口を探した"):
    path = note_folder / f"ai-dailies/{day:%Y}/{day:%Y%m%d} {agent}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: aiDaily\nagent: {agent}\n---\n\n{body}\n", encoding="utf-8")
    return path


def entry(text="資料の入口を二度探した", **extra):
    if "cause" in extra:
        fields = {"pattern": text, "mechanism": "同名の索引が二つあり、作業場所によって入口が変わる。"}
    elif "subject" in extra:
        fields = {"scope": "資料の準備", "inference": text}
    else:
        fields = {"changeSummary": text, "expectedEffect": "誤った索引を開く回数が減る。"}
    return {**fields, "priorId": None, "diaryIds": ["D1"], "evidenceIds": [], **extra}


def answer(payload):
    return {"description": "資料を探す手順を振り返る。",
            "frictions": [entry(cause="入口がない")],
            "userInsights": [entry("本人は最初に資料の置き場所を確かめたいようだ", subject="user")],
            "candidates": [entry("資料の場所を書く", targetKind="instruction", target="AGENTS.md")],
            "discardedAsOneOff": [], "discardedAsWeakInference": [], "discardedAsVagueCandidate": [],
            "priorVerdicts": [{"id": i["id"], "verdict": "untouched", "diaryIds": []}
                              for i in payload["baton"]["items"]], "drilldownRequests": []}


def setup(tmp_path, **settings):
    config_path, note_folder = configure(tmp_path)
    doc = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    doc["processes"]["ai_dreams"] = settings
    doc["notes"]["dreams"] = {"self_notes": ["profile/**/*.md"]}
    config_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return load_app_config(explicit_path=config_path, cwd=tmp_path), note_folder


def age(path, now=NEXT):
    t = (now - timedelta(hours=2)).timestamp()
    os.utime(path, (t, t))


def test_mixed_diaries_two_pass_redaction_and_dry_run_response_cache(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)
    other = diary(note_folder, DAY, body="参照した AGENTS.md と [[存在しない]] sk-abcdefghijklmnopqrstuvwxyz")
    (other.parent / f"{DAY:%Y%m%d} Person.md").write_text("---\ntype: Daily\n---\n", encoding="utf-8")
    own = note_folder / "profile/me.md"
    own.parent.mkdir()
    own.write_text("---\ntitle: 作業の好み\n---\n送信しない個人ノートの本文", encoding="utf-8")
    action = next(cfg.notes.actions_root.rglob("*.md"))
    age(action)
    before = action.read_bytes()
    metrics = cfg.processes.data_root / f"ai-dailies/metrics/{DAY:%Y}/{DAY}.json"
    saved = metrics.read_bytes()
    cache = {p: p.stat().st_mtime_ns for p in cfg.cache_root.rglob("*.json")}
    bad = "not-cited"
    def respond(payload):
        output = answer(payload)
        if "rawExcerpts" not in payload:
            output["drilldownRequests"] = [{"sessionId": sid, "reason": "why missing.md?"} for sid in (S1, bad)]
        else:
            ref = payload["rawExcerpts"][0]["events"][0]["evidenceId"]
            output["frictions"][0].update(evidenceIds=[ref, "fake"], diaryIds=["D1", "D9"])
        return output

    calls = offline(monkeypatch, respond)
    report = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT)
    week = report["weeks"][0]
    assert report["modelCalls"] == len(calls) == 2 and week["refusedDrilldownRequests"] == 1
    assert week["note"] == "would-create" and week["dailyCount"] == 2
    assert week["metrics"]["totals"]["lookups"] == 4
    assert week["metrics"]["agents"]["claude-code"]["readFailures"] == 1
    data = calls[0][2]
    assert [d["id"] for d in data["dailies"]] == ["D1", "D2"]
    assert {d["agent"] for d in data["dailies"]} == {"統合", "Codex"}
    assert data["catalog"]["selfNotes"] == [{"path": "profile/me.md", "title": "作業の好み"}]
    assert "AGENTS.md" in data["catalog"]["instructionFiles"]
    assert data["catalog"]["actions"][0]["stem"] == ACTION
    assert any(tool["errorSummary"] for tool in data["topConversations"][0]["tools"])
    assert not any("sk-abcdefgh" in prompt or "送信しない個人ノートの本文" in prompt for _, prompt, _ in calls)
    assert report["discardedEvidenceIds"] == 2
    run = Path(report["reportPath"]).parent
    assert not (run / "proposals-preview").exists()
    assert not (run / "notes/ai-memories").exists()
    note = Path(week["previewPath"]).read_text(encoding="utf-8")
    meta = yaml.safe_load(note.split("---")[1])
    assert meta["generator"] == "tkn-genai-chat-note (actual-model)" and len(meta["aiDailies"]) == 2
    assert meta["type"] == "aiDream" and "## 記憶に置いたこと" in note
    assert "資料の場所を書く" in note and "差分案" not in note
    assert len(note.split("---\n", 2)[2]) <= 1500
    assert metrics.read_bytes() == saved and before == action.read_bytes()
    assert not (cfg.processes.data_root / "ai-dreams").exists() and not (note_folder / "ai-dreams").exists()
    assert len([r for r in collect_usage(cfg)["records"] if r["command"] == "ai-dreams build"]) == 2
    weekly_cache = cfg.cache_root / "ai-dreams"
    assert len(list(weekly_cache.glob("*.json"))) == 2
    assert cache == {p: p.stat().st_mtime_ns for p in cfg.cache_root.rglob("*.json")
                     if not p.is_relative_to(weekly_cache)}
    cached = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT)
    assert cached["cacheHits"] == 2 and cached["modelCalls"] == 0
    assert read(Path(cached["reportPath"]).parent / WEEK / "drilldown/validation.json")["frictions"]


def test_chronological_chain_repair_and_citations(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    for d in (DAY, DAY + timedelta(weeks=1)):
        diary(note_folder, d)
    attempts = []
    def respond(payload):
        result = answer(payload)
        if payload["week"] == "2026-W46":
            attempts.append(payload)
            if len(attempts) == 1:
                result["priorVerdicts"] = []
            result["candidates"].append(entry(targetKind="self_note", target="../outside.md"))
            result["userInsights"].append(entry(subject="third_party"))
            result["frictions"].append(entry("根拠を捏造", diaryIds=["D9"], cause="環境"))
        return result
    offline(monkeypatch, respond)
    report = build_ai_dreams(cfg, dry_run=True, week="2026-W46", weeks=3, now=NEXT, no_proposals=True)
    assert [r["note"] for r in report["weeks"]] == ["no-dailies", "would-create", "would-create"]
    assert report["modelCalls"] == 3 and [p["id"] for p in attempts[0]["baton"]["items"]] == ["PF1", "PU1"]
    assert attempts[0]["baton"]["pending"]
    record = read(Path(report["reportPath"]).parent / "records/2026/2026-W46.json")
    assert all(not record[s] for s in ("frictions", "userInsights", "candidates"))
    assert not (cfg.processes.data_root / "ai-dreams").exists()


def test_week_selection_cache_and_protection(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    diary(note_folder, DAY)
    offline(monkeypatch, answer)
    def run(**kwargs):
        return build_ai_dreams(cfg, week=WEEK, now=NEXT, no_proposals=True, **kwargs)
    initial = run()
    path = Path(initial["weeks"][0]["notePath"])
    original = path.read_bytes()
    age(path)
    second = run()
    assert second["cacheHits"] == 1 and second["weeks"][0]["note"] == "unchanged"
    assert run(no_cache=True)["modelCalls"] == 1
    meta = yaml.safe_load(original.decode().split("---")[1])
    offline(monkeypatch, lambda p: {**answer(p), "description": "別の観点"})
    rebuilt = run(no_cache=True)
    assert rebuilt["weeks"][0]["note"] == "rebuilt"
    new = yaml.safe_load(path.read_text(encoding="utf-8").split("---")[1])
    assert all(new[k] == meta[k] for k in ("noteId", "created"))
    path.write_bytes(path.read_bytes() + b"Human edit")
    assert run()["weeks"][0]["note"] == "kept" and path.read_bytes().endswith(b"Human edit")
    path.unlink()
    assert run()["weeks"][0]["note"] == "kept" and not path.exists()
    assert _weeks(None, 2, date(2027, 1, 4), False) == [date(2026, 12, 21), date(2026, 12, 28)]
    assert _weeks("2026-W53", 1, date(2027, 1, 1), True) == [date(2026, 12, 28)]
    for week, n in [("2027-W01", 1), ("2026-W53", 1), ("2025-W53", 1), ("2026-W2", 1), (WEEK, 54)]:
        with pytest.raises(PipelineError):
            _weeks(week, n, date(2027, 1, 1), False)


def test_cli_settings_and_invalid_profile(tmp_path, monkeypatch, capsys):
    cfg, note_folder = setup(tmp_path, genai_profile="claude-default")
    diary(note_folder, DAY)
    calls = offline(monkeypatch, answer)
    opts = ["--config", str(tmp_path / "config.yaml"), "ai-dreams", "--model", "chosen", "build",
            "--week", WEEK, "--dry-run", "--no-raw-drilldown", "--no-proposals", "--json", "--full-output", "-q"]
    assert main(opts) == 0 and json.loads(capsys.readouterr().out)["command"] == "ai-dreams build"
    assert calls[0][0].provider == "claude-code" and calls[0][0].model == "chosen"
    assert main([*opts, "--profile", "codex-default", "--reasoning-effort", "high"]) == 0
    assert calls[-1][0].provider == "codex" and calls[-1][0].reasoning_effort == "high"
    with pytest.raises(PipelineError, match="unknown processes.ai_dreams.genai_profile"):
        load_app_config(cwd=tmp_path, overrides={"processes": {"ai_dreams": {"genai_profile": "missing"}}})
    assert matches("specs/spec.md", "specs/**/*.md") and matches("AGENTS.md", "**/AGENTS.md")
    assert not matches("outside/spec.md", "specs/**/*.md")
    assert cfg.notes.ai_dreams is None


def test_zero_adoption_window_and_one_week_accepted_baton():
    monday = date(2026, 11, 9)
    judgments = {str(i): {"id": str(i), "week": WEEK, "text": "資料の入口を書く", "target": "AGENTS.md",
                          "targetKind": "instruction", "status": s, "reason": "不要", "judgedAt": when}
                 for i, (s, when) in enumerate([("accepted", "2026-11-02"), ("accepted", "2026-10-20"),
                                                 ("rejected", "2026-09-20"), ("rejected", "2026-08-01")])}
    data = baton(monday, {}, judgments, [])
    assert [r["id"] for r in data["items"]] == ["PA1"] and len(data["rejected"]) == 1
    assert not baton(monday + timedelta(weeks=1), {}, judgments, [])["items"]
    # Missing intermediate weeks must not trigger a false 4-week consecutive alert.
    assert not adoption(monday + timedelta(weeks=4), judgments, 4, [WEEK], open_candidates=1)["zeroAdoptionAlert"]
    consecutive = ["2026-W47", "2026-W48", "2026-W49", "2026-W50"]
    zero = adoption(monday + timedelta(weeks=4), judgments, 4, consecutive, open_candidates=1)
    assert zero["zeroAdoptionAlert"]
    assert not adoption(monday + timedelta(weeks=4), {}, 4, consecutive, open_candidates=0)["zeroAdoptionAlert"]
    judgments["2"]["judgedAt"] = "2026-11-30"
    assert not adoption(monday + timedelta(weeks=4), judgments, 4, consecutive, open_candidates=1)["zeroAdoptionAlert"]
    assert not adoption(monday, judgments, 4, [WEEK], open_candidates=1)["zeroAdoptionAlert"]


def test_input_output_limits_and_overlap(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path, max_output_chars=1)
    diary(note_folder, DAY)
    offline(monkeypatch, answer)
    failed = build_ai_dreams(cfg, week=WEEK, now=NEXT)
    assert failed["weeks"][0]["note"] == "error" and not (note_folder / "ai-dreams").exists()
    data = {"topConversations": [{"tools": [{"tool": "read", "target": "x" * 500}]}],
            "dailies": [{"body": "x" * 3000}, {"body": "y" * 3000}]}
    bounded = bound(data, 400)
    assert all(d["body"] for d in bounded["dailies"]) and len(json.dumps(bounded)) < 415
    data["signals"] = {"agentComparison": {"Codex": {"dailies": 2}},
                       "repeated": [{"target": str(i) * 90} for i in range(8)]}
    bounded = bound(data, 650)
    kept = bounded["signals"]["repeated"]
    assert 0 < len(kept) < 8 and kept == data["signals"]["repeated"][:len(kept)]
    assert all(d["body"] for d in bounded["dailies"]) and bounded["signals"]["agentComparison"]
    cfg.processes.state_root = cfg.processes.data_root / "state"
    with pytest.raises(PipelineError, match="overlap"):
        build_ai_dreams(cfg, week=WEEK, dry_run=True, now=NEXT)


def test_split_metrics_replace_only_the_overlapping_agent(tmp_path):
    from tkn_genai_chat_note.ai_dream_input import differences, discover, metrics

    cfg, note_folder = setup(tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)
    root = cfg.processes.data_root / "ai-dailies/metrics/2026"
    merged = read(root / f"{DAY}.json")
    split = {**merged, "app": "claude-code", "totals": {**merged["totals"], "lookups": 9}}
    (root / f"{DAY}-claude-code.json").write_text(json.dumps(split), encoding="utf-8")
    other = {**merged["conversations"][0], "sessionRef": {"app": "codex", "sourceId": "pc", "sessionId": "other"}}
    merged["conversations"].extend([other, {**other, "sessionRef": {
        "app": "claude-code", "sourceId": "pc", "sessionId": "merged-only"}}])
    (root / f"{DAY}.json").write_text(json.dumps(merged), encoding="utf-8")
    monday = date.fromisocalendar(2026, 45, 1)
    diag = []
    week = metrics(cfg, monday, discover(cfg, monday, diag))
    assert week.overall["conversations"] == 3 and week.overall["lookups"] == 17
    assert week.agents["codex"]["lookups"] == 4 and week.agents["claude-code"]["lookups"] == 13
    assert week.overall["startedWithWork"] == 3 and week.overall["actionPrereadRate"] == 1
    assert differences(week.public(), {})["totals"]["failureKinds"]["not-found"] == 3


def test_uncited_sessions_unreadable_raw_and_no_drilldown(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)
    # Keep the measured conversation, but remove both possible sources of tool evidence.
    cfg.digests.cache = False
    (tmp_path / "claude/projects/C--work" / f"{S1}.jsonl").unlink()
    def respond(p):
        return {**answer(p), "drilldownRequests": [{"sessionId": S1, "reason": "診断"},
                                                   {"sessionId": "forged", "reason": "other"}]}
    calls = offline(monkeypatch, respond)
    report = build_ai_dreams(cfg, week=WEEK, now=NEXT, dry_run=True, no_proposals=True)
    assert len(calls) == 1 and report["weeks"][0]["refusedDrilldownRequests"] == 1
    assert any("no readable evidence" in w for w in report["warnings"])
    # Availability of a digest should not force a follow-up when explicitly disabled.
    cfg.digests.cache = True
    r = build_ai_dreams(cfg, week=WEEK, now=NEXT, dry_run=True, no_raw_drilldown=True, no_proposals=True)
    assert r["modelCalls"] == 1 and len(calls) == 2
    assert calls[-1][2]["topConversations"][0]["tools"]


def test_weekly_build_warns_once_when_an_archive_cannot_be_read(tmp_path, monkeypatch):
    cfg, _notes = setup(tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)
    source = next(s for s in cfg.chat_sources.values() if s.app == "claude-code")
    source.mode, source.archive = "auto", tmp_path / "moved-archive"
    cfg.digests.cache = False
    offline(monkeypatch, answer)
    report = build_ai_dreams(cfg, week=WEEK, now=NEXT, dry_run=True, no_proposals=True)
    assert sum("the archive is not readable" in w for w in report["warnings"]) == 1


def test_failed_contract_and_note_race_publish_no_proposals(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    diary(note_folder, DAY)
    calls = offline(monkeypatch, lambda _: {"wrong": "schema"})
    report = build_ai_dreams(cfg, week=WEEK, now=NEXT)
    assert len(calls) == 2 and not report["complete"] and report["notes"] == {"error": 1}
    assert not (cfg.processes.state_root / "ai-dreams/proposals.json").exists()
    assert not (cfg.processes.data_root / "ai-dreams").exists()
    def edit_during_inference(p):
        diary(note_folder, DAY, body="edited after loading")
        return answer(p)
    offline(monkeypatch, edit_during_inference)
    r = build_ai_dreams(cfg, week=WEEK, now=NEXT)
    assert r["notes"] == {"deferred": 1} and not (note_folder / "ai-dreams").exists()


def test_exclusive_lock_and_note_recovery(tmp_path, monkeypatch):
    from tkn_genai_chat_note.ai_dreams import WeeklyNotes
    from tkn_genai_chat_note.locks import exclusive_lock

    cfg, note_folder = setup(tmp_path)
    diary(note_folder, DAY)
    directory = cfg.processes.state_root / "ai-dreams"
    with exclusive_lock(directory / ".lock", "held", create_parent=True), pytest.raises(PipelineError, match="running"):
        build_ai_dreams(cfg, week=WEEK, now=NEXT)
    offline(monkeypatch, answer)
    original = WeeklyNotes._finish
    def crash(*args):
        raise OSError("interrupted after writing the note")
    monkeypatch.setattr(WeeklyNotes, "_finish", crash)
    with pytest.raises(OSError, match="interrupted"):
        build_ai_dreams(cfg, week=WEEK, now=NEXT, no_proposals=True)
    monkeypatch.setattr(WeeklyNotes, "_finish", original)
    assert (directory / "note-edit.json").exists()
    build_ai_dreams(cfg, week="2026-W44", now=NEXT, no_proposals=True)
    assert not (directory / "note-edit.json").exists()
    rel, = read(directory / "notes.json")["notes"]
    saved = yaml.safe_load((note_folder / rel).read_text(encoding="utf-8").split("---")[1])
    assert saved["noteId"] == read(directory / "notes.json")["notes"][rel]["noteId"]
    assert read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")["week"] == WEEK


def test_no_alert_for_four_weeks_without_memories(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="tkn_genai_chat_note.ai_dreams")
    cfg, note_folder = setup(tmp_path)
    for offset in range(4):
        diary(note_folder, DAY - timedelta(weeks=offset))
    offline(monkeypatch, answer)
    report = build_ai_dreams(cfg, week=WEEK, weeks=4, now=NEXT, dry_run=True, no_proposals=True)
    assert [w["zeroAdoptionAlert"] for w in report["weeks"]] == [False, False, False, False]
    assert not report["zeroAdoptionAlert"] and "without decisions" not in caplog.text


def test_bad_metrics_preserve_previously_generated_note(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    diary(note_folder, DAY)
    offline(monkeypatch, answer)
    first = build_ai_dreams(cfg, week=WEEK, now=NEXT, no_proposals=True)
    path = Path(first["weeks"][0]["notePath"])
    old = path.read_bytes()
    age(path)
    target = cfg.processes.data_root / "ai-dailies/metrics/2026/2026-11-04-codex.json"
    target.parent.mkdir(parents=True)
    target.write_text('{"truncated":', encoding="utf-8")
    second = build_ai_dreams(cfg, week=WEEK, now=NEXT, no_proposals=True)
    assert not second["complete"] and second["weeks"][0]["note"] == "error"
    assert target.name in second["weeks"][0]["reason"]
    assert second["modelCalls"] == 0 and path.read_bytes() == old


def test_signals_from_only_diaries_and_metrics(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    cfg.chat_sources.clear()
    root = cfg.processes.data_root / "ai-dailies/metrics/2026"
    root.mkdir(parents=True)
    for day, app, agent in ((DAY, "codex", "Codex"), (DAY, "claude-code", "Claude Code"),
                            (DAY + timedelta(days=1), "codex", "Codex")):
        learned = "- 件数を残す" if app == "codex" else "なし"
        diary(note_folder, day, agent, "## うまくいかなかったこと\n- 再探索\n- 統計：機械集計\n"
                                f"## 本人から学んだこと\n{learned}")
        numbers = {"lookups": 5, "readFailures": {"not-found": 3}, "repeatedSearches": 2,
                   "rereadFiles": [{"target": "入口.md", "reads": 3}], "broadScans": [{"target": "rg --files"}],
                   "rejections": 1}
        preread = int(app == "claude-code")
        totals = {**numbers, "conversations": 1, "rereadFiles": 1, "broadScans": 1, "confirmedCorrections": 1,
                  "actionRules": {"startedWithWork": 1, "readActionBeforeWork": preread}}
        row = {"sessionRef": {"app": app, "sourceId": "pc", "sessionId": "a"}, "day": numbers,
               "actions": ["notes/actions/a.md"], "repo": "sample" if day == DAY else "second",
               "start": {"actionRules": {"work": True, "readActionBeforeWork": preread}}}
        doc = {"app": app, "totals": totals, "conversations": [row]}
        (root / f"{day}-{app}.json").write_text(json.dumps(doc), encoding="utf-8")
        if app == "claude-code":
            (root / f"{day}.json").write_text(json.dumps({**doc, "app": ""}), encoding="utf-8")

    assert not cfg.cache_root.exists() and not cfg.processes.state_root.exists()
    calls = offline(monkeypatch, answer)
    result = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True)
    assert result["complete"] and not cfg.cache_root.exists()
    payload = calls[0][2]
    assert all(not c["tools"] for c in payload["topConversations"])
    repeated = payload["signals"]["repeated"]
    assert {r["kind"] for r in repeated} == {"action", "repo", "broadScans", "rereadFiles", "failureKind"}
    assert [r["count"] for r in repeated] == [3, 3, 3, 3, 2]
    assert repeated[-1] == {"kind": "repo", "target": "sample", "count": 2, "diaryIds": ["D1", "D2"],
                            "agents": ["Claude Code", "Codex"]}
    assert all(r["diaryIds"] == ["D1", "D2", "D3"] for r in repeated[:-1])
    agents = payload["signals"]["agentComparison"]
    expected = {"dailies": 2, "conversations": 2, "lookups": 10, "readFailures": 6, "repeatedSearches": 4,
                "rereadFiles": 2, "broadScans": 2, "rejections": 2, "confirmedCorrections": 2,
                "startedWithWork": 2, "readActionBeforeWork": 0, "actionPrereadRate": 0,
                "frictionItems": 2, "lessonItems": 2}
    assert expected.items() <= agents["Codex"].items()
    assert agents["Claude Code"]["actionPrereadRate"] == 1 and agents["Claude Code"]["lessonItems"] == 0


def test_rejection_sinks_and_structured_rendering(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    diary(note_folder, DAY, "Claude Code")
    sinks = {"discardedAsOneOff": "コマンドが一度時間切れになった", "discardedAsWeakInference": "今日だけCSVを選ぶ",
             "discardedAsVagueCandidate": "注意点を一覧に追加する"}
    def respond(p):
        out = answer(p)
        for name, observation in sinks.items():
            out[name] = [{"observation": observation, "reason": "根拠が足りない", "diaryIds": ["D1"]}]
        out["frictions"][0]["pattern"] += "。"
        out["frictions"].extend([entry(sinks["discardedAsOneOff"], cause="環境"),
                                 entry("入口を開けなかった。", mechanism="入口を開けなかった", cause="環境")])
        out["userInsights"][0]["scope"] += "。："
        out["userInsights"].append(entry(sinks["discardedAsWeakInference"], subject="user"))
        out["candidates"].extend(entry(t, targetKind="instruction", target="AGENTS.md") for t in (
            sinks["discardedAsVagueCandidate"], "実行時には十分に注意する", "事前の確認を意識する",
            "今後は特に気をつける", "作業の順番に気を配るよう心がける", "設定を読み込むときは注意する",
            "実行前に設定パスを確認する"))
        return out
    offline(monkeypatch, respond)
    report = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_proposals=True)
    assert (report["discardedSinkMatches"], report["discardedRestatements"], report["discardedVagueCandidates"]
            ) == (3, 1, 5)
    run = Path(report["reportPath"]).parent
    record = read(run / f"records/2026/{WEEK}.json")
    checked = read(run / WEEK / "extract/validation.json")
    note = Path(report["weeks"][0]["previewPath"]).read_text(encoding="utf-8")
    assert 'type: aiDream\n' in note and '\nreviewStatus: unreviewed\n' in note
    assert 'aiDailies:\n  - "[[20261104 Claude Code]]"\n' in note
    for name, observation in sinks.items():
        assert record[name] == checked[name] == [
            {"observation": observation, "reason": "根拠が足りない", "diaryIds": ["D1"]}]
        assert observation not in note
    assert "。：" not in note and "本人についての推測として" not in note
    assert "- 資料の入口を二度探した：入口がない。同名の索引" in note
    assert "- 資料の準備：本人は最初に" in note and "- AGENTS.md に 資料の場所を書く。効果：" in note
    assert [c["changeSummary"] for c in record["candidates"]] == ["資料の場所を書く", "実行前に設定パスを確認する"]


def test_instruction_catalog_and_validator_reject_local_targets(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    relative = "specs/Build Rules/Spec.md"
    unsafe = ["C:/Users/ExampleUser/.claude/CLAUDE.md", r"C:\project\AGENTS.md", "//server/share/AGENTS.md",
              "/home/example/AGENTS.md", "~/.codex/AGENTS.md", ".gemini/GEMINI.md", ".claude/CLAUDE.md",
              "%USERPROFILE%/AGENTS.md", "${HOME}/AGENTS.md", "../other/AGENTS.md"]
    diary(note_folder, DAY, body=" ".join(f"`{p}`" for p in [note_folder / relative, "project/AGENTS.md", *unsafe]))
    calls = offline(monkeypatch, answer)
    build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_proposals=True)
    payload = calls[0][2]
    assert set(payload["catalog"]["instructionFiles"]) == {"AGENTS.md", relative, "project/AGENTS.md"}
    # The validation boundary must also withstand stale or erroneous catalog data.
    payload["catalog"]["instructionFiles"].extend(unsafe)
    payload["catalog"]["selfNotes"].append({"path": unsafe[0]})
    payload["catalog"]["actions"].append({"stem": "Bad", "path": unsafe[0]})
    response = answer(payload)
    response["candidates"] += [entry(targetKind="instruction", target=p) for p in unsafe]
    response["candidates"] += [entry(targetKind="self_note", target=unsafe[0]),
                               entry(targetKind="action", target="Bad")]
    counts = Counter()
    result = validate(response, payload, cfg, DailyProfile.load("ja", "ai-dreams").schema, counts)
    assert [c["target"] for c in result["candidates"]] == ["AGENTS.md"]
    assert counts["discardedTargets"] == len(unsafe) + 2


def test_schema_requires_split_claims_and_bounds_rejection_sinks(tmp_path):
    cfg, _ = setup(tmp_path)
    schema = DailyProfile.load("ja", "ai-dreams").schema
    payload = {"baton": {"items": []}}
    for section in ("frictions", "userInsights", "candidates"):
        output = answer(payload)
        output[section][0] = {"text": "旧形式", "diaryIds": ["D1"]}
        with pytest.raises(OutputValidationError):
            validate(output, payload, cfg, schema, Counter())
    for sink, limit in (("discardedAsOneOff", 8), ("discardedAsWeakInference", 8), ("discardedAsVagueCandidate", 5)):
        output = answer(payload)
        del output[sink]
        with pytest.raises(OutputValidationError):
            validate(output, payload, cfg, schema, Counter())
        output[sink] = [{"observation": "観察", "reason": "単発", "diaryIds": ["D1"]}] * (limit + 1)
        with pytest.raises(OutputValidationError):
            validate(output, payload, cfg, schema, Counter())


def test_old_weekly_text_and_pending_still_suppress_unconfirmed_repeats(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    diary(note_folder, DAY)
    first = answer({"baton": {"items": []}})
    legacy = {"schemaVersion": "1.0.0", "statisticsLine": "- 統計：資料探し 1回",
              "frictions": [{"text": first["frictions"][0]["pattern"], "cause": "入口がない", "diaries": ["旧日記"]}],
              "userInsights": [{"text": first["userInsights"][0]["inference"], "diaries": ["旧日記"]}],
              "candidates": [{"text": first["candidates"][0]["changeSummary"], "targetKind": "instruction",
                              "target": "AGENTS.md", "diaries": ["旧日記"]}]}
    assert body(legacy).count("（[[旧日記]]）") == 3
    previous = cfg.processes.data_root / "ai-dreams/records/2026/2026-W44.json"
    previous.parent.mkdir(parents=True)
    previous.write_text(json.dumps(legacy), encoding="utf-8")
    calls = offline(monkeypatch, answer)
    report = build_ai_dreams(cfg, week=WEEK, dry_run=True, no_proposals=True, now=NEXT)
    assert report["complete"] and report["discardedDuplicates"] == 1
    items = calls[0][2]["baton"]["items"]
    assert [i["text"] for i in items] == [legacy["frictions"][0]["text"], legacy["userInsights"][0]["text"]]
    record = read(Path(report["reportPath"]).parent / f"records/2026/{WEEK}.json")
    assert all(not record[s] for s in ("frictions", "userInsights", "candidates"))


def test_raw_drilldown_gets_midturn_text_and_rejects_modified_sha(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    src = next(iter(cfg.chat_sources.values()))
    transcript = next(src.app_root.rglob("*.jsonl"))
    lines = transcript.read_text(encoding="utf-8").splitlines()
    midturn = json.dumps({
        "type": "assistant",
        "sessionId": S1,
        "cwd": "C:\\path\\to\\tkn_sample",
        "timestamp": "2026-11-04T00:01:30Z",
        "uuid": "mid-turn-assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "途中経過の独自フレーズ MIDTURN_ONLY_CLUE を確認した"}],
        },
        "turnOrigin": "human",
    }, ensure_ascii=False)
    lines.insert(2, midturn)
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)

    def respond_raw(payload):
        out = answer(payload)
        if "rawExcerpts" not in payload:
            out["drilldownRequests"] = [{"sessionId": S1, "reason": "MIDTURN_ONLY_CLUE"}]
        return out

    calls = offline(monkeypatch, respond_raw)
    res = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True)
    assert res["complete"] and len(calls) == 2
    excerpts_text = json.dumps(calls[1][2]["rawExcerpts"], ensure_ascii=False)
    assert "MIDTURN_ONLY_CLUE" in excerpts_text

    # Mutate the transcript after daily metrics were recorded and drop the digest cache:
    # the modified transcript must NOT be substituted for the recorded SHA-256.
    transcript.write_text(
        transcript.read_text(encoding="utf-8").replace("MIDTURN_ONLY_CLUE", "TAMPERED_CLUE"),
        encoding="utf-8",
    )
    for p in cfg.cache_root.rglob("*.json"):
        p.unlink()
    calls2 = offline(monkeypatch, respond_raw)
    res2 = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True)
    assert res2["complete"] and len(calls2) == 1
    assert any("contentSha256" in w for w in res2["warnings"])


def test_non_dated_daily_filename_uses_relative_path_link(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    cfg = cfg.model_copy(update={
        "notes": cfg.notes.model_copy(update={
            "ai_dailies": cfg.notes.ai_dailies.model_copy(
                update={"dir": "ai-dailies/{date:%Y%m%d}", "filename": "AI.md"}
            )
        })
    })
    p = note_folder / f"ai-dailies/{DAY:%Y%m%d}/AI.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\ntype: aiDaily\n---\n\n同じ入口を探した\n", encoding="utf-8")
    offline(monkeypatch, answer)
    res = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True)
    note = Path(res["weeks"][0]["previewPath"]).read_text(encoding="utf-8")
    assert f"[[ai-dailies/{DAY:%Y%m%d}/AI]]" in note


def test_raw_drilldown_masks_boundary_secrets_excludes_fork_and_cites_id(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    src = next(iter(cfg.chat_sources.values()))
    transcript = next(src.app_root.rglob("*.jsonl"))
    lines = transcript.read_text(encoding="utf-8").splitlines()
    secret = "sk-BoundarySecretToken1234567890ABCDEF"
    padded_arg = ("a" * 285) + " " + secret
    padded_err = ("e" * 185) + " " + secret
    secret_tool_use = json.dumps({
        "type": "assistant", "sessionId": S1, "cwd": "C:\\path\\to\\tkn_sample",
        "timestamp": "2026-11-04T00:01:20Z", "uuid": "sec-tool-use",
        "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "tsec", "name": "Bash", "input": {"command": padded_arg}}
        ]}, "turnOrigin": "human",
    }, ensure_ascii=False)
    secret_tool_res = json.dumps({
        "type": "user", "sessionId": S1, "cwd": "C:\\path\\to\\tkn_sample",
        "timestamp": "2026-11-04T00:01:21Z", "uuid": "sec-tool-res",
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tsec", "content": padded_err, "is_error": True}
        ]}, "turnOrigin": "human",
    }, ensure_ascii=False)
    copied_foreign = json.dumps({
        "type": "assistant", "sessionId": "00000000-0000-4000-8000-000000000000",
        "cwd": "C:\\path\\to\\tkn_sample", "timestamp": "2026-11-04T00:01:25Z", "uuid": "fork-copy",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "FORK_COPIED_CLUE_ONLY"}]},
        "turnOrigin": "human",
    }, ensure_ascii=False)
    lines[2:2] = [secret_tool_use, secret_tool_res, copied_foreign]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)

    def respond(payload):
        out = answer(payload)
        if "rawExcerpts" not in payload:
            out["drilldownRequests"] = [{"sessionId": S1, "reason": "FORK_COPIED_CLUE_ONLY Bash"}]
        else:
            raw_eid = payload["rawExcerpts"][0]["events"][0]["evidenceId"]
            out["frictions"][0]["evidenceIds"] = [raw_eid]
        return out

    calls = offline(monkeypatch, respond)
    res = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True)
    assert res["complete"] and len(calls) == 2
    events_dump = json.dumps(calls[1][2]["rawExcerpts"][0]["events"], ensure_ascii=False)
    assert "BoundarySecret" not in events_dump and "sk-Bound" not in events_dump
    assert "FORK_COPIED_CLUE_ONLY" not in events_dump
    note = Path(res["weeks"][0]["previewPath"]).read_text(encoding="utf-8")
    assert calls[1][2]["rawExcerpts"][0]["events"][0]["evidenceId"] in note


def test_metrics_include_entrances_and_avg_steps_to_arrive(tmp_path):
    from tkn_genai_chat_note.ai_dream_input import differences, discover, metrics

    cfg, note_folder = setup(tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)
    monday = date.fromisocalendar(2026, 45, 1)
    week = metrics(cfg, monday, discover(cfg, monday, []))
    assert week.overall["entranceKinds"]["action"] >= 1
    assert week.overall["avgStepsToArrive"] is not None
    diff = differences(week.public(), {})
    assert diff["totals"]["entranceKinds"]["action"] >= 1
    assert diff["totals"]["avgStepsToArrive"] is None


def test_codex_rollout_raw_drilldown_and_sha256_verification(tmp_path, monkeypatch):
    thread = "0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee"
    codex_root = tmp_path / "codex"
    rollout = codex_root / "sessions" / "2026" / "11" / "04" / f"rollout-2026-11-04T00-00-00-{thread}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in (
        {"type": "session_meta", "timestamp": "2026-11-04T00:00:00Z",
         "payload": {"id": thread, "timestamp": "2026-11-04T00:00:00Z", "cwd": "C:\\path\\to\\tkn_sample"}},
        {"type": "response_item", "timestamp": "2026-11-04T00:01:00Z",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "Inspect CODEX_ROLLOUT_CLUE carefully"}]}},
        {"type": "response_item", "timestamp": "2026-11-04T00:02:00Z",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "Checked CODEX_ROLLOUT_CLUE and finished."}]}},
    )), encoding="utf-8")
    config_path, note_folder = configure(tmp_path)
    doc = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    doc["chat_sources"]["codex"] = {"app": "codex", "source_id": "pc-codex", "root": str(codex_root)}
    doc["notes"]["dreams"] = {}
    config_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    cfg = load_app_config(explicit_path=config_path, cwd=tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)

    def respond(payload):
        out = answer(payload)
        if "rawExcerpts" not in payload:
            out["drilldownRequests"] = [{"sessionId": thread, "reason": "CODEX_ROLLOUT_CLUE"}]
        return out

    calls = offline(monkeypatch, respond)
    res = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True)
    assert res["complete"] and len(calls) == 2
    assert "CODEX_ROLLOUT_CLUE" in json.dumps(calls[1][2]["rawExcerpts"], ensure_ascii=False)

    # Modifying the live Codex rollout invalidates the recorded SHA-256 and prevents unverified raw drill-down.
    rollout.write_text(rollout.read_text(encoding="utf-8") + json.dumps({
        "type": "response_item", "timestamp": "2026-11-04T00:03:00Z",
        "payload": {"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "TAMPERED_AFTER_METRICS"}]},
    }) + "\n", encoding="utf-8")
    calls2 = offline(monkeypatch, respond)
    res2 = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True)
    assert res2["complete"] and len(calls2) == 1
    assert "TAMPERED_AFTER_METRICS" not in json.dumps(calls2[0][2], ensure_ascii=False)
    assert any("contentSha256" in w for w in res2["weeks"][0]["warnings"])


def test_digest_redacts_tool_error_before_200_char_truncation(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    transcript = tmp_path / "claude" / "projects" / "C--work" / f"{S1}.jsonl"
    lines = transcript.read_text(encoding="utf-8").splitlines()
    # Quoted secret crossing the 200-char boundary of error_preview.
    boundary_err = "x" * 180 + ' api_key="BoundaryQuotedSecretValue1234567890" failed'
    use_line = json.dumps({
        "type": "assistant", "sessionId": S1, "cwd": "C:\\path\\to\\tkn_sample",
        "timestamp": "2026-11-04T00:01:20Z", "uuid": "qsec-use",
        "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "tqsec", "name": "Bash", "input": {"command": "check"}}
        ]}, "turnOrigin": "human",
    }, ensure_ascii=False)
    res_line = json.dumps({
        "type": "user", "sessionId": S1, "cwd": "C:\\path\\to\\tkn_sample",
        "timestamp": "2026-11-04T00:01:21Z", "uuid": "qsec-res",
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tqsec", "content": boundary_err, "is_error": True}
        ]}, "turnOrigin": "human",
    }, ensure_ascii=False)
    lines[2:2] = [use_line, res_line]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)

    calls = offline(monkeypatch, answer)
    res = build_ai_dreams(
        cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True, no_raw_drilldown=True
    )
    assert res["complete"] and len(calls) == 1
    first_prompt_dump = json.dumps(calls[0][2], ensure_ascii=False)
    assert "BoundaryQuotedSecret" not in first_prompt_dump


def test_deferred_prior_week_falls_back_to_saved_record_for_baton(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    diary(note_folder, DAY, "Codex", "W45の観察")
    diary(note_folder, DAY + timedelta(weeks=1), "Codex", "W46の観察")
    offline(monkeypatch, answer)
    w45 = build_ai_dreams(cfg, week="2026-W45", now=NEXT, no_proposals=True)
    assert w45["complete"]
    # Touch W45 weekly note so it is modified within 30 minutes and deferred during a 2-week run.
    note_w45 = Path(w45["weeks"][0]["notePath"])
    recent = (NEXT + timedelta(days=7) - timedelta(minutes=5)).timestamp()
    os.utime(note_w45, (recent, recent))

    calls = offline(monkeypatch, answer)
    both = build_ai_dreams(cfg, week="2026-W46", weeks=2, now=NEXT + timedelta(days=7), no_proposals=True)
    assert both["weeks"][0]["note"] == "deferred"
    assert both["weeks"][1]["note"] == "created"
    baton_ids = {item["id"] for item in calls[0][2]["baton"]["items"]}
    assert "PF1" in baton_ids and "PU1" in baton_ids


def test_unreadable_daily_does_not_overwrite_existing_weekly_note(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    diary(note_folder, DAY, "Codex", "正常な日記")
    offline(monkeypatch, answer)
    first = build_ai_dreams(cfg, week=WEEK, now=NEXT, no_proposals=True)
    assert first["complete"]
    weekly_note = Path(first["weeks"][0]["notePath"])
    age(weekly_note, NEXT + timedelta(hours=2))
    before = weekly_note.read_bytes()

    # Add a corrupted (invalid UTF-8) daily note in the same week.
    bad = note_folder / f"ai-dailies/{DAY:%Y}/{DAY:%Y%m%d} Claude Code.md"
    bad.write_bytes(b"\xff\xfe\x00broken")

    calls = offline(monkeypatch, answer)
    second = build_ai_dreams(cfg, week=WEEK, now=NEXT + timedelta(hours=2), no_proposals=True, no_cache=True)
    assert not second["complete"]
    assert second["weeks"][0]["note"] == "error"
    assert "unreadable daily" in second["weeks"][0]["reason"]
    assert weekly_note.read_bytes() == before
    assert calls == []


def test_dream_headings_ignore_old_weeks_without_memories(tmp_path):
    from tkn_genai_chat_note.ai_daily_context import dream_headings

    cfg, note_folder = setup(tmp_path)
    assert cfg.notes.ai_dreams is None
    default_dream = note_folder / "ai-dreams/2026/2026-W45 AI.md"
    default_dream.parent.mkdir(parents=True, exist_ok=True)
    default_dream.write_text(
        "---\ntype: aiDream\n---\n\n## 残すべき学びの候補\n\n- AGENTS.md に 入口を追記する\n",
        encoding="utf-8",
    )
    headings = dream_headings(cfg.notes, date(2026, 11, 10))
    assert headings == ""


def test_raw_drilldown_matches_archived_sha_after_live_file_moves_and_changes(tmp_path, monkeypatch):
    from archive_fixtures import ArchiveRun, write_marker

    thread = "0199bbbb-cccc-7ddd-8eee-ffffffffffff"
    old_rel = f"sessions/2026/11/04/rollout-2026-11-04T00-00-00-{thread}.jsonl"
    orig_bytes = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in (
        {"type": "session_meta", "timestamp": "2026-11-04T00:00:00Z",
         "payload": {"id": thread, "timestamp": "2026-11-04T00:00:00Z", "cwd": "C:\\path\\to\\tkn_sample"}},
        {"type": "response_item", "timestamp": "2026-11-04T00:01:00Z",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "Inspect ARCHIVED_ORIGINAL_CLUE"}]}},
        {"type": "response_item", "timestamp": "2026-11-04T00:02:00Z",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "Verified ARCHIVED_ORIGINAL_CLUE."}]}},
    )).encode("utf-8")

    codex_root = tmp_path / "codex"
    live_old = codex_root / old_rel
    live_old.parent.mkdir(parents=True)
    live_old.write_bytes(orig_bytes)

    archive = tmp_path / "archives" / "codex"
    write_marker(archive, "pc-codex")
    run_ar = ArchiveRun(archive, "pc-codex", "20261105T020000+0900", "2026-11-05T02:00:00+09:00")
    run_ar.version(old_rel + ".zst", orig_bytes, encoding="zstd")
    run_ar.commit()

    config_path, note_folder = configure(tmp_path)
    doc = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    doc["chat_sources"]["codex"] = {
        "app": "codex", "source_id": "pc-codex", "mode": "auto",
        "root": str(codex_root), "archive": str(archive),
    }
    doc["notes"]["dreams"] = {}
    config_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    cfg = load_app_config(explicit_path=config_path, cwd=tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)

    # Move the live rollout to archived_sessions/ and mutate it so the live copy no longer matches SHA-256.
    live_old.unlink()
    live_moved = codex_root / "archived_sessions" / f"rollout-2026-11-04T00-00-00-{thread}.jsonl"
    live_moved.parent.mkdir(parents=True)
    live_moved.write_bytes(orig_bytes + (json.dumps({
        "type": "response_item", "timestamp": "2026-11-04T00:03:00Z",
        "payload": {"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "MUTATED_MOVED_COPY"}]},
    }) + "\n").encode("utf-8"))

    def respond(payload):
        out = answer(payload)
        if "rawExcerpts" not in payload:
            out["drilldownRequests"] = [{"sessionId": thread, "reason": "ARCHIVED_ORIGINAL_CLUE"}]
        return out

    calls = offline(monkeypatch, respond)
    res = build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True, no_proposals=True)
    assert res["complete"] and len(calls) == 2
    excerpts_dump = json.dumps(calls[1][2]["rawExcerpts"], ensure_ascii=False)
    assert "ARCHIVED_ORIGINAL_CLUE" in excerpts_dump
    assert "MUTATED_MOVED_COPY" not in excerpts_dump


def test_action_counts_of_earlier_diaries_stay_out_once_actions_are_turned_off(tmp_path, monkeypatch):
    cfg, note_folder = setup(tmp_path)
    build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=False)
    diary(note_folder, DAY + timedelta(days=1), body=f"続けた [[{ACTION}]]")
    age(next((note_folder / "ai-dailies").rglob("*Codex.md")))
    calls = offline(monkeypatch, answer)

    def payload():
        assert build_ai_dreams(cfg, dry_run=True, week=WEEK, now=NEXT, no_cache=True)["complete"]
        data = calls[-1][2]
        kinds = {row["kind"] for row in data["signals"]["repeated"]}
        return data["metrics"]["totals"], "action" in kinds

    totals, repeated = payload()
    assert totals["startedWithWork"] == totals["readActionBeforeWork"] == 1 and repeated
    cfg.notes.actions.dir = None
    totals, repeated = payload()
    assert totals["startedWithWork"] == totals["readActionBeforeWork"] == 0 and not repeated
    assert totals["actionPrereadRate"] is None and totals["lookups"] == 4
