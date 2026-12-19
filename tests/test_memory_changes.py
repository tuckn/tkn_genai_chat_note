"""Synthetic memory scans and the diary pipeline, including the offline model boundary."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from archive_fixtures import tree
from test_ai_dailies import DAY, NOTE, NOW, S1, S2, S3, configure, read_note, record, result, use, write_transcript
from test_ai_daily_generation import offline

from tkn_genai_chat_note import ai_dailies
from tkn_genai_chat_note.ai_dailies import build_ai_dailies
from tkn_genai_chat_note.ai_daily_context import previous_carry_texts
from tkn_genai_chat_note.ai_daily_text import ARCHIVE_NOTICE
from tkn_genai_chat_note.ai_dream_input import CITATION, discover
from tkn_genai_chat_note.chat_sources import OpenSource, SourceReadError
from tkn_genai_chat_note.cli import main
from tkn_genai_chat_note.config import load_app_config
from tkn_genai_chat_note.memory_changes import HEADING
from tkn_genai_chat_note.runtime import PipelineError

CLAUDE = "claude/projects/C--work/memory"
DATA = "work/data/ai-dailies/memory"
HEADER = "---\nname: UniqueName\ndescription: |\n  First line\n  next line\nmetadata:\n  type: user\n---\n"
BODY = "UniqueBodyContent"


def setup(root, *, separate=False, ai=False):
    path, note_folder = configure(root)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["memory_sources"] = {
        "project": {"app": "claude-code", "root": "claude/projects/*/memory"},
        "personal": {"app": "codex", "root": "~/personal", "include": ["*.md", "*.txt"], "exclude": [".git", "tmp*"]},
    }
    if separate:
        doc["notes"]["ai_dailies"] = {"filename": "{date:%Y%m%d} {agent}.md"}
    doc["processes"]["ai_dailies"] = {"use_ai": ai}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    config = load_app_config(explicit_path=path, cwd=root)
    (root / CLAUDE).mkdir()
    (Path.home() / "personal").mkdir()
    return config, note_folder


def write(path, text=BODY, when=NOW - timedelta(days=10)):
    # Keep synthetic files on the build's clock, independently of the machine's date.
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(text, encoding="utf8")
    os.utime(path, (when.timestamp(), when.timestamp()))


def changes(root, day=DAY, app="codex"):
    record = json.loads((root / DATA / f"changes/{day.year}/{day}-{app}.json").read_bytes())
    assert (record["date"], record["app"], record["schemaVersion"]) == (str(day), app, "1.0.0")
    return record["changes"]


def transcript(root, targets):
    cwd = "C:\\work"
    items = [record("user", "Please check the report", S1, cwd, "2026-11-04T00:00:00Z")]
    for n, (target, error) in enumerate(targets):
        stamp = f"2026-11-04T00:{n + 1:02}:00Z"
        items.extend([use(str(n), "Edit" if n else "Write", {"file_path": str(target), "content": BODY},
                          S1, cwd, stamp),
                      result(str(n), "done", S1, cwd, stamp, error=error)])
    write_transcript(root, S1, items)


def test_first_run_fallback_success_only_and_immutable_history(tmp_path):
    config, note_folder = setup(tmp_path)
    folder = tmp_path / CLAUDE
    memory = folder / "one.md"
    write(memory, HEADER + BODY)
    write(folder / "MEMORY.md")
    write(Path.home() / "personal/MEMORY.md")
    transcript(tmp_path, [(memory, False), (memory, False), (folder / "MEMORY.md", False),
                          (folder / "fail.md", True), (folder / "gone.md", False), (folder / "skip.txt", False)])
    before = tree(folder)
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert before == tree(folder)
    text = read_note(note_folder)
    section = text.split(HEADING)[1]
    assert f"- Claude Code 変えた「UniqueName」［work］：First line next line（Claude Code {S1}）" in section
    assert "変えた「gone.md」" in section
    assert CITATION.findall(section) == [("Claude Code", S1)] * 2
    assert not previous_carry_texts(text)
    assert len(section.strip().splitlines()) == 2
    assert changes(tmp_path) == []
    rows = changes(tmp_path, app="claude-code")
    assert len(rows) == 2 and rows[1]["type"] == "user"
    assert len({e["evidenceId"] for e in rows[1]["evidence"]}) == 2
    assert all(BODY not in p.read_text(encoding="utf8") for p in (tmp_path / DATA).rglob("*.json"))
    frozen = tree(tmp_path / DATA / "changes")
    write(memory, "other", NOW + timedelta(minutes=1))
    again = build_ai_dailies(config, dry_run=False, now=NOW + timedelta(hours=1))
    assert again["days"][0]["note"] == "unchanged" and read_note(note_folder) == text
    assert tree(tmp_path / DATA / "changes") == frozen
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    assert [r["kind"] for r in changes(tmp_path, DAY + timedelta(days=1), "claude-code")] == ["modified"]
    assert not (note_folder / NOTE.replace("1104", "1105")).exists()


def test_gap_mtime_deletion_and_dry_run(tmp_path):
    config, note_folder = setup(tmp_path)
    codex = Path.home() / "personal"
    assert config.memory_sources["personal"].root == codex
    write(codex / "MEMORY.md")
    write(codex / "gone.txt", HEADER + BODY)
    write(codex / ".git/hidden.md")
    write(codex / "tmp-scratch/note.md")
    write(codex / "ignore.json")
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=3))
    root = tmp_path / DATA
    snapshot = json.loads((root / "snapshot.json").read_bytes())
    assert len(snapshot["files"]) == 2
    write(codex / "sub/new.md", when=NOW - timedelta(days=2))
    write(codex / "MEMORY.md", "new text", NOW - timedelta(days=1))
    (codex / "gone.txt").unlink()
    before = tree(root)
    dry = build_ai_dailies(config, dry_run=True, now=NOW)
    assert tree(root) == before and not (note_folder / NOTE).exists()
    text = Path(dry["days"][0]["previewPath"]).read_text(encoding="utf8")
    assert "Codex 直した「MEMORY.md」" in text and "消した「UniqueName」" in text
    assert "new.md" not in text
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert text.split(HEADING)[1] == read_note(note_folder).split(HEADING)[1]
    assert changes(tmp_path, DAY - timedelta(days=2)) == []
    assert [r["kind"] for r in changes(tmp_path, DAY - timedelta(days=1))] == ["added"]
    assert sorted(r["kind"] for r in changes(tmp_path)) == ["deleted", "modified"]
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    assert changes(tmp_path, DAY + timedelta(days=1)) == []


def test_per_agent_limit_no_change_and_manual_append(tmp_path):
    config, note_folder = setup(tmp_path, separate=True)
    folder = tmp_path / CLAUDE
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=1))
    for i in range(13):
        write(folder / f"{i:02}.md", when=NOW - timedelta(hours=9))
    write(folder / "MEMORY.md")
    write(Path.home() / "personal/MEMORY.md")
    transcript(tmp_path, [(folder / "12.md", False)])
    build_ai_dailies(config, dry_run=False, now=NOW)
    path = note_folder / NOTE.replace(" AI.md", " Claude Code.md")
    text = path.read_text(encoding="utf8")
    section = text.split(HEADING)[1]
    assert section.count("- 足した") == 10 and section.endswith("- ほか3件\n")
    assert f"12.md」［work］（Claude Code {S1}）" in section
    assert "MEMORY.md" not in section and len(changes(tmp_path, app="claude-code")) == 13
    assert len(changes(tmp_path)) == 1
    write(path, text + "本人のメモ\n", NOW - timedelta(hours=1))
    write_transcript(tmp_path, S2, [record("user", "new", S2, "C:\\work", "2026-11-04T07:00:00Z")])
    build_ai_dailies(config, dry_run=False, now=NOW)
    appended = path.read_text(encoding="utf8")
    assert appended.count(HEADING) == 1 and appended.index(HEADING) < appended.index("## 追加")
    assert "本人のメモ" in appended and S2 in appended


def test_open_day_multiple_scans_and_historical_rebuild(tmp_path):
    config, _ = setup(tmp_path)
    first = NOW - timedelta(days=1)
    build_ai_dailies(config, dry_run=False, now=first)
    file = Path.home() / "personal/one.md"
    for n in [1, 2]:
        write(file, str(n), first + timedelta(hours=n))
        build_ai_dailies(config, dry_run=False, now=first + timedelta(hours=n, minutes=1),
                         end=DAY - timedelta(days=30))
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert [r["kind"] for r in changes(tmp_path)] == ["added"]
    assert not changes(tmp_path, DAY - timedelta(days=30))


def test_generation_is_identical_and_memory_is_outside_budget(tmp_path, monkeypatch):
    config, note_folder = setup(tmp_path, ai=True)
    file = tmp_path / CLAUDE / "one.md"
    write(file, HEADER.replace("First line", "PrivateDescription" * 160) + BODY)
    transcript(tmp_path, [(file, False)])
    calls = offline(monkeypatch)
    plain = config.model_copy(update={"memory_sources": {}})
    build_ai_dailies(plain, dry_run=False, now=NOW, no_cache=True)
    first = read_note(note_folder)
    assert HEADING not in first and not (tmp_path / DATA).exists()
    build_ai_dailies(config, dry_run=False, now=NOW, no_cache=True)
    text = read_note(note_folder)
    assert len(calls) == 2 and calls[0][1] == calls[1][1]
    assert all(token not in calls[1][1] for token in ("UniqueName", "PrivateDescription", BODY))
    assert text.split("\n" + HEADING)[0] == first
    assert len(text.split(HEADING)[1]) > 2000


def test_no_changes_and_read_only_roots(tmp_path):
    config, note_folder = setup(tmp_path)
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert HEADING not in read_note(note_folder)
    config.processes.data_root = tmp_path / CLAUDE / "data"
    with pytest.raises(PipelineError, match="memory source"):
        build_ai_dailies(config, dry_run=True, now=NOW)
    assert not config.processes.data_root.exists()


def test_multiple_edit_dates_across_gap_and_no_duplicate_on_backfill(tmp_path):
    config, note_folder = setup(tmp_path)
    file = tmp_path / CLAUDE / "work.md"
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=2))
    cwd = "C:\\work"
    transcript_rows = []
    for i, stamp in enumerate(["2026-11-03T01:00:00Z", "2026-11-04T00:00:00Z", "2026-11-04T03:00:00Z"]):
        transcript_rows.extend([use(str(i), "Write", {"file_path": str(file)}, S1, cwd, stamp),
                                result(str(i), "ok", S1, cwd, stamp)])
    write_transcript(tmp_path, S1, transcript_rows)
    write(file, HEADER + BODY, NOW - timedelta(hours=16))
    build_ai_dailies(config, dry_run=False, now=NOW)
    earlier = changes(tmp_path, DAY - timedelta(days=1), "claude-code")
    later = changes(tmp_path, DAY, "claude-code")
    assert len(earlier) == len(later) == 1
    assert earlier[0]["kind"] == "added" and later[0]["kind"] == "changed"
    assert len(earlier[0]["evidence"]) == 1 and len(later[0]["evidence"]) == 2
    frozen = tree(tmp_path / DATA / "changes")
    build_ai_dailies(config, dry_run=False, now=NOW, days=2)
    assert tree(tmp_path / DATA / "changes") == frozen
    assert "足した「UniqueName」" in (note_folder / NOTE.replace("1104", "1103")).read_text(encoding="utf8")


def test_first_scan_includes_early_morning_writes_only_on_their_date(tmp_path):
    config, _ = setup(tmp_path)
    file = tmp_path / CLAUDE / "first.md"
    write(file)
    stamp = "2026-11-04T16:00:00Z"  # 01:00 on Nov 5 JST, before the 04:00 build
    write_transcript(tmp_path, S1, [use("x", "Write", {"file_path": str(file)}, S1, "C:\\work", stamp),
                                    result("x", "ok", S1, "C:\\work", stamp)])
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert not changes(tmp_path, DAY, "claude-code")
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    assert [r["kind"] for r in changes(tmp_path, DAY + timedelta(days=1), "claude-code")] == ["changed"]


def test_unchanged_hash_invalid_header_and_overlapping_sources(tmp_path):
    config, _ = setup(tmp_path)
    file = tmp_path / CLAUDE / "one.md"
    write(file, "---\nname: [bad\n---\n" + BODY)
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=1))
    os.utime(file, (NOW.timestamp(), NOW.timestamp()))
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert not changes(tmp_path, DAY, "claude-code")
    config.memory_sources["another"] = config.memory_sources["project"]
    with pytest.raises(PipelineError, match="overlapping memory sources"):
        build_ai_dailies(config, dry_run=True, now=NOW)


def test_memory_settings_forbid_invalid_layers(tmp_path):
    for text in ["unknown: 1", "app: unsupported", "include: []", "root: ' '", "exclude: ['../secret']"]:
        path = tmp_path / "config.yaml"
        source = {"app": "codex", "root": "notes", **yaml.safe_load(text)}
        path.write_text(yaml.safe_dump({"schema_version": "13.0.0", "memory_sources": {"test": source}}),
                        encoding="utf-8")
        with pytest.raises(PipelineError):
            load_app_config(explicit_path=path, cwd=tmp_path)


def test_missing_claude_input_retries_first_scan_without_explicit_backfill(tmp_path):
    config, note_folder = setup(tmp_path)
    file = tmp_path / CLAUDE / "one.md"
    write(file, HEADER + BODY)
    transcript(tmp_path, [(file, False)])
    source = config.chat_sources["claude"]
    source.root = tmp_path / "offline"
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert changes(tmp_path) == []  # Codex has no dependency on the missing Claude transcripts.
    record_path = tmp_path / DATA / f"changes/2026/{DAY}-claude-code.json"
    assert not record_path.exists()
    source.root = tmp_path / "claude"
    build_ai_dailies(config, dry_run=True, now=NOW + timedelta(days=1))
    assert not record_path.exists()
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    recovered, = changes(tmp_path, DAY, "claude-code")
    assert recovered["kind"] == "changed" and recovered["evidence"][0]["sessionId"] == S1
    saved = record_path.read_bytes()
    build_ai_dailies(config, dry_run=False, end=DAY, now=NOW + timedelta(days=2))
    assert "変えた「UniqueName」" in read_note(note_folder)
    assert record_path.read_bytes() == saved


def test_recovery_replays_deltas_on_the_original_dates(tmp_path):
    config, _ = setup(tmp_path)
    folder = tmp_path / CLAUDE
    file = folder / "new.md"
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=2))
    # A later copy timestamp must not win over the actual successful edit after recovery.
    write(file, HEADER + BODY, NOW - timedelta(hours=2))
    transcript(tmp_path, [(file, False)])
    config.chat_sources["claude"].root = tmp_path / "offline"
    build_ai_dailies(config, dry_run=False, now=NOW)
    file.unlink()
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    assert not (tmp_path / DATA / f"changes/2026/{DAY}-claude-code.json").exists()
    config.chat_sources["claude"].root = tmp_path / "claude"
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=2))
    added, = changes(tmp_path, DAY, "claude-code")
    assert added["kind"] == "added" and added["name"] == "UniqueName"
    assert added["evidence"][0]["sessionId"] == S1
    deleted, = changes(tmp_path, DAY + timedelta(days=1), "claude-code")
    assert deleted["kind"] == "deleted" and deleted["name"] == "UniqueName"
    assert changes(tmp_path, DAY + timedelta(days=2), "claude-code") == []


@pytest.mark.parametrize("root", ["work/data/*/memory", "work/state/*/*/memory", "work/data/ai-*/mem*"])
def test_uncreated_memory_glob_blocks_outputs_before_first_write(tmp_path, root):
    config, _ = setup(tmp_path)
    config.memory_sources["project"].root = tmp_path / root
    with pytest.raises(PipelineError, match="memory source"):
        build_ai_dailies(config, dry_run="state" in root, now=NOW)
    assert not (tmp_path / "work").exists()


def test_edited_memory_section_does_not_consume_addition_budget(tmp_path, monkeypatch):
    config, note_folder = setup(tmp_path, ai=True)
    file = tmp_path / CLAUDE / "one.md"
    write(file, HEADER + BODY)
    transcript(tmp_path, [(file, False)])
    offline(monkeypatch)
    build_ai_dailies(config, dry_run=False, now=NOW)
    edited = read_note(note_folder).replace("UniqueName", "本人の訂正" * 550)
    write(note_folder / NOTE, edited, NOW - timedelta(hours=1))
    write_transcript(tmp_path, S2, [record("user", "new", S2, "C:\\work", "2026-11-04T05:00:00Z")])
    report = build_ai_dailies(config, dry_run=False, now=NOW)
    assert report["days"][0]["note"] == "appended"
    saved = read_note(note_folder)
    assert saved.split(HEADING)[1].startswith(edited.split(HEADING)[1])
    assert S2 in saved.split("## 追加")[1]
    # A later heading ends the exemption, including earlier manual additions.
    write(note_folder / NOTE, saved + "本人の追記" * 550, NOW - timedelta(hours=1))
    write_transcript(tmp_path, S3, [record("user", "late", S3, "C:\\work", "2026-11-04T06:00:00Z")])
    assert build_ai_dailies(config, dry_run=False, now=NOW)["days"][0]["note"] == "deferred"


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
def test_junction_skipped_without_python312_isjunction(tmp_path, monkeypatch):
    config, _ = setup(tmp_path)
    outside = tmp_path / "outside"
    write(outside / "private.md")
    link = tmp_path / CLAUDE / "junction"
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                   check=True, capture_output=True)
    monkeypatch.delattr(os.path, "isjunction", raising=False)
    try:
        build_ai_dailies(config, dry_run=False, now=NOW)
        assert json.loads((tmp_path / DATA / "snapshot.json").read_bytes())["files"] == {}
    finally:
        link.rmdir()
    assert (outside / "private.md").is_file()


def test_parent_reference_in_glob_matches_missing_historical_file(tmp_path):
    _, note_folder = setup(tmp_path)
    doc = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf8"))
    doc["memory_sources"]["project"]["root"] = "../claude/projects/*/memory"
    path = tmp_path / "settings/config.yaml"
    write(path, yaml.safe_dump(doc))
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    transcript(tmp_path, [(tmp_path / CLAUDE / "gone.md", False)])
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert "変えた「gone.md」" in read_note(note_folder)


@pytest.mark.parametrize("missing_at_first_scan", [True, False])
def test_open_day_edits_survive_missing_inputs(tmp_path, missing_at_first_scan):
    config, _ = setup(tmp_path)
    file = tmp_path / CLAUDE / "early.md"
    write(file)
    stamp = "2026-11-04T16:00:00Z"  # 01:00 JST before the first observation
    write_transcript(tmp_path, S1, [use("x", "Write", {"file_path": str(file)}, S1, "C:\\work", stamp),
                                    result("x", "ok", S1, "C:\\work", stamp)])
    source = config.chat_sources["claude"]
    if missing_at_first_scan:
        source.root = tmp_path / "offline"
    build_ai_dailies(config, dry_run=False, now=NOW)
    if not missing_at_first_scan:
        source.root = tmp_path / "offline"
        build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    source.root = tmp_path / "claude"
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1 if missing_at_first_scan else 2))
    row, = changes(tmp_path, DAY + timedelta(days=1), "claude-code")
    assert row["kind"] == "changed" and row["evidence"][0]["sessionId"] == S1
    assert "deferredClaude" not in json.loads((tmp_path / DATA / "snapshot.json").read_bytes())


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
def test_memory_destination_under_junction_is_protected(tmp_path):
    config, _ = setup(tmp_path)
    linked = tmp_path / "elsewhere" / "run"
    linked.mkdir(parents=True)
    config.memory_sources["personal"].root = linked.parent / "*" / "memory"
    config.processes.data_root.mkdir(parents=True)
    junction = config.processes.data_root / "ai-dailies"
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(linked)],
                   check=True, capture_output=True)
    try:
        with pytest.raises(PipelineError, match="memory source"):
            build_ai_dailies(config, dry_run=False, now=NOW)
    finally:
        junction.rmdir()
    assert not (linked / "memory").exists()


@pytest.mark.parametrize("during_load", [True, False])
def test_changes_after_scan_boundary_wait_for_next_build(tmp_path, monkeypatch, during_load):
    config, _ = setup(tmp_path)
    root = Path.home() / "personal"
    write(root / "existing.md")
    write(root / "deleted.md")
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=1))
    snapshot = tmp_path / DATA / "snapshot.json"
    before = json.loads(snapshot.read_bytes())["files"]

    def update():
        write(root / "existing.md", "new content", NOW + timedelta(seconds=1))
        write(root / "new.md", "new", NOW + timedelta(seconds=1))

    if during_load:
        load = ai_dailies.load_conversations

        def slow_load(*args, **kwargs):
            update()
            (root / "deleted.md").unlink()
            return load(*args, **kwargs)

        monkeypatch.setattr(ai_dailies, "load_conversations", slow_load)
    else:
        update()  # The scan itself sees files newer than its cutoff.
    build_ai_dailies(config, dry_run=False, now=NOW)
    assert changes(tmp_path) == []
    assert json.loads(snapshot.read_bytes())["files"] == before
    monkeypatch.undo()
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    expected = {"existing.md": "modified", "new.md": "added"}
    if during_load:
        expected["deleted.md"] = "deleted"
    assert {Path(r["path"]).name: r["kind"] for r in changes(tmp_path, DAY + timedelta(days=1))} == expected


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
@pytest.mark.parametrize("relative", ["changes", "changes/2026"])
def test_change_record_parent_cannot_point_to_memory(tmp_path, relative):
    config, _ = setup(tmp_path)
    target = Path.home() / "personal"
    junction = tmp_path / DATA / relative
    junction.parent.mkdir(parents=True)
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)],
                   check=True, capture_output=True)
    try:
        with pytest.raises(PipelineError, match="memory source"):
            build_ai_dailies(config, dry_run=False, now=NOW)
    finally:
        junction.rmdir()
    assert not list(target.iterdir())
    assert not (tmp_path / DATA / "snapshot.json").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
def test_literal_component_below_glob_must_not_follow_junction(tmp_path):
    config, _ = setup(tmp_path)
    outside = tmp_path / "elsewhere"
    write(outside / "private.md")
    junction = tmp_path / "claude/projects/other/memory"
    junction.parent.mkdir()
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                   check=True, capture_output=True)
    try:
        build_ai_dailies(config, dry_run=False, now=NOW)
        snapshot = tmp_path / DATA / "snapshot.json"
        assert json.loads(snapshot.read_bytes())["files"] == {}
        # An explicitly configured root may itself be a junction.
        config.memory_sources["project"].root = junction
        build_ai_dailies(config, dry_run=False, now=NOW)
        assert len(json.loads(snapshot.read_bytes())["files"]) == 1
    finally:
        junction.rmdir()


@pytest.mark.parametrize("claude_memory", [True, False])
def test_broken_older_log_does_not_block_diary_rebuild(tmp_path, monkeypatch, claude_memory):
    config, note_folder = setup(tmp_path)
    if not claude_memory:
        del config.memory_sources["project"]
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=5))
    build_ai_dailies(config.model_copy(update={"memory_sources": {}}), dry_run=False, now=NOW)
    write_transcript(tmp_path, S2, [record("user", "new", S2, "C:\\work", "2026-11-04T05:00:00Z")])
    write_transcript(tmp_path, S3, [record("user", "old", S3, "C:\\work", "2026-11-01T05:00:00Z")])
    old = tmp_path / "claude/projects/C--work" / f"{S3}.jsonl"
    stamp = (NOW - timedelta(days=4)).timestamp()
    os.utime(old, (stamp, stamp))
    reads = []
    original = OpenSource.read

    def broken(source, log):
        if S3 in log.relative_path:
            reads.append(log.relative_path)
            raise SourceReadError("older log unavailable")
        return original(source, log)

    monkeypatch.setattr(OpenSource, "read", broken)
    report = build_ai_dailies(config, dry_run=False, now=NOW)
    assert report["days"][0]["note"] == "rebuilt" and S2 in read_note(note_folder)
    assert not report["incompleteInputs"] and report["unreadableFiles"] == []
    metrics = json.loads(Path(report["days"][0]["metricsPath"]).read_bytes())
    assert len(metrics["conversations"]) == 2
    assert bool(reads) == claude_memory
    if claude_memory:
        assert not (tmp_path / DATA / f"changes/2026/{DAY}-claude-code.json").exists()
        assert "deferredClaude" in json.loads((tmp_path / DATA / "snapshot.json").read_bytes())
        assert not report["complete"]
        pending = report["memoryDeferred"]
        assert pending == json.loads(Path(report["reportPath"]).read_bytes())["memoryDeferred"]
        assert pending["app"] == "claude-code"
        assert pending["dates"] == [str(DAY - timedelta(days=i)) for i in reversed(range(5))]
        assert pending["reason"] == "1 conversation files could not be read"
        issue, = pending["unreadableFiles"]
        assert issue["source"] == "claude" and S3 in issue["relativePath"]
        assert "older log unavailable" in issue["detail"]
        monkeypatch.setattr(ai_dailies, "build_ai_dailies", lambda *a, **kw: build_ai_dailies(*a, now=NOW, **kw))
        assert main(["--config", str(tmp_path / "config.yaml"), "ai-dailies", "build", "--no-ai"]) == 2
        monkeypatch.setattr(OpenSource, "read", original)
        recovered = build_ai_dailies(config, dry_run=False, now=NOW)
        assert recovered["complete"] and "memoryDeferred" not in recovered
        assert changes(tmp_path, DAY, "claude-code") == []
    else:
        assert report["complete"] and "memoryDeferred" not in report
    assert changes(tmp_path) == []


@pytest.mark.parametrize("ai", [False, True])
def test_a_new_diary_names_the_unreadable_archive_until_it_is_back(tmp_path, monkeypatch, ai):
    config, note_folder = setup(tmp_path, separate=True, ai=ai)
    config.memory_sources = {}  # Their reconciliation is deferred too, which makes the run incomplete.
    calls = offline(monkeypatch)
    source = config.chat_sources["claude"]
    source.mode, source.archive = "auto", tmp_path / "moved-archive"
    note = note_folder / "ai-dailies/2026/20261104 Claude Code.md"

    created = build_ai_dailies(config, dry_run=False, now=NOW, agents=["claude-code"])
    text = note.read_text(encoding="utf-8")
    assert created["complete"] and created["notes"] == {"created": 1}
    line, = [row for row in text.splitlines() if ARCHIVE_NOTICE in row]
    assert "`chat_sources.claude.archive`" in line and str(tmp_path) not in line
    assert text.index(line) < text.index("## 今日やったこと")
    assert all(ARCHIVE_NOTICE not in call[1] for call in calls)
    # The weekly model receives the diary without the notice.
    weekly, = discover(config, DAY - timedelta(days=DAY.weekday()), [])
    assert ARCHIVE_NOTICE not in weekly["body"] and "## 今日やったこと" in weekly["body"]

    if not ai:
        again = build_ai_dailies(config, dry_run=False, now=NOW, agents=["claude-code"])
        assert again["notes"] == {"unchanged": 1}
    source.mode = "app"
    recovered = build_ai_dailies(config, dry_run=False, now=NOW, agents=["claude-code"])
    assert recovered["notes"] == {"rebuilt": 1}
    assert ARCHIVE_NOTICE not in note.read_text(encoding="utf-8")

    # A note that was complete when written does not get the notice later.
    before = note.read_bytes()
    source.mode = "auto"
    later = build_ai_dailies(config, dry_run=False, now=NOW, agents=["claude-code"])
    assert later["notes"] == ({"deferred": 1} if ai else {"unchanged": 1}) and note.read_bytes() == before


def test_partial_archive_recovery_does_not_change_the_note_decision(tmp_path):
    config, note_folder = setup(tmp_path, separate=True)
    config.memory_sources = {}
    first = config.chat_sources["claude"]
    first.mode, first.archive = "auto", tmp_path / "moved-archive"
    (tmp_path / "other").mkdir()
    second = first.model_copy(update={"source_id": "other", "root": tmp_path / "other"})
    config.chat_sources["other"] = second
    build_ai_dailies(config, dry_run=False, now=NOW, agents=["claude-code"])
    note = note_folder / "ai-dailies/2026/20261104 Claude Code.md"
    before = note.read_bytes()
    assert before.count(ARCHIVE_NOTICE.encode()) == 1 and b"chat_sources.other.archive" in before
    second.mode = "app"
    report = build_ai_dailies(config, dry_run=False, now=NOW, agents=["claude-code"])
    assert report["complete"] and report["notes"] == {"unchanged": 1} and note.read_bytes() == before


def test_only_the_diary_of_the_affected_agent_gets_the_notice(tmp_path):
    config, note_folder = setup(tmp_path, separate=True)
    codex = config.chat_sources["claude"].model_copy(update={
        "app": "codex", "root": tmp_path / "codex", "mode": "auto", "archive": tmp_path / "moved-archive"})
    (tmp_path / "codex").mkdir()
    config.chat_sources["codex"] = codex
    report = build_ai_dailies(config, dry_run=False, now=NOW, agents=["claude-code"])
    assert len(report["warnings"]) == 1
    assert ARCHIVE_NOTICE not in (note_folder / "ai-dailies/2026/20261104 Claude Code.md").read_text(encoding="utf-8")


def test_archive_lost_before_the_memory_rescan_is_warned_once(tmp_path, monkeypatch):
    config, _notes = setup(tmp_path)
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=5))
    load, calls = ai_dailies.load_conversations, []

    def lost_on_rescan(*args):
        loaded = load(*args)
        calls.append(loaded)
        if len(calls) == 2:
            source = next(s for s in loaded.sources if s["app"] == "claude-code")
            source["notes"].append({"location": "archive", "reason": "unreadable", "detail": "disconnected"})
        return loaded

    monkeypatch.setattr(ai_dailies, "load_conversations", lost_on_rescan)
    report = build_ai_dailies(config, dry_run=False, now=NOW)
    assert len(calls) == 2
    warning, = report["warnings"]
    assert "disconnected" in warning


@pytest.mark.parametrize("disabled", [False, True])
def test_gap_without_enabled_claude_chat_source(tmp_path, disabled, monkeypatch):
    _, note_folder = setup(tmp_path)
    path = tmp_path / "config.yaml"
    doc = yaml.safe_load(path.read_bytes())
    doc["chat_sources"] = {"local": {"app": "codex", "source_id": "pc", "root": str(tmp_path / "codex")}}
    if disabled:
        doc["chat_sources"]["claude"] = {"app": "claude-code", "source_id": "pc", "enabled": False}
    write(path, yaml.safe_dump(doc))
    config = load_app_config(explicit_path=path, cwd=tmp_path)
    write(tmp_path / "codex/sessions/2026/11/04" / f"rollout-2026-11-04T02-00-00-{S2}.jsonl",
          json.dumps({"type": "session_meta", "timestamp": "2026-11-04T02:00:00Z",
                      "payload": {"id": S2, "cwd": "C:/demo", "originator": "codex_cli_rs"}}) + "\n"
          + json.dumps({"type": "response_item", "timestamp": "2026-11-04T02:00:01Z",
                        "payload": {"type": "message", "role": "user",
                                    "content": [{"type": "input_text", "text": "Check the report"}]}}) + "\n",
          NOW - timedelta(hours=10))
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=3))
    write(tmp_path / CLAUDE / "one.md", HEADER + BODY, NOW - timedelta(hours=10))
    load = ai_dailies.load_conversations

    def diary_only(cfg, *args):
        assert "local" in cfg.chat_sources
        return load(cfg, *args)

    monkeypatch.setattr(ai_dailies, "load_conversations", diary_only)
    report = build_ai_dailies(config, dry_run=False, now=NOW)
    assert report["complete"] and "memoryDeferred" not in report
    assert S2 in read_note(note_folder) and "Claude Code 足した「UniqueName」" in read_note(note_folder)
    row, = changes(tmp_path, DAY, "claude-code")
    assert row["kind"] == "added" and row["evidence"] == []
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    assert changes(tmp_path, DAY + timedelta(days=1), "claude-code") == []


@pytest.mark.parametrize("existing", [True, False])
def test_edit_before_cutoff_survives_later_sync_timestamp(tmp_path, existing):
    config, note_folder = setup(tmp_path)
    file = tmp_path / CLAUDE / "synced.md"
    if existing:
        write(file, "original")
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=1))
    transcript(tmp_path, [(file, False), (file, False)])
    write(file, HEADER + BODY, NOW + timedelta(hours=2))
    build_ai_dailies(config, dry_run=False, now=NOW)
    row, = changes(tmp_path, DAY, "claude-code")
    assert row["kind"] == "changed" and row["path"] == str(file)
    assert len({e["evidenceId"] for e in row["evidence"] if e["sessionId"] == S1}) == 2
    assert f"（Claude Code {S1}）" in read_note(note_folder).split(HEADING)[1]
    # Even another unstable scan and a rotated transcript must not move the edit to sync day.
    (tmp_path / "claude/projects/C--work" / f"{S1}.jsonl").unlink()
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(hours=1))
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=1))
    assert changes(tmp_path, DAY, "claude-code") == [row]
    assert changes(tmp_path, DAY + timedelta(days=1), "claude-code") == []
    write(file, "later change", NOW + timedelta(days=1, hours=1))
    build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=2))
    later, = changes(tmp_path, DAY + timedelta(days=2), "claude-code")
    assert later["kind"] == "modified" and later["evidence"] == []


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
def test_pending_edit_under_linked_root_keeps_evidence_until_hash_is_stable(tmp_path):
    config, _ = setup(tmp_path)
    junction = tmp_path / "linked"
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(tmp_path / CLAUDE)],
                   check=True, capture_output=True)
    try:
        config.memory_sources["project"].root = junction
        build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=1))
        file = junction / "early.md"
        stamp = "2026-11-04T16:00:00Z"  # 01:00 local time, still an open date at the scan.
        write_transcript(tmp_path, S1, [use("x", "Write", {"file_path": str(file)}, S1, "C:\\work", stamp),
                                        result("x", "ok", S1, "C:\\work", stamp)])
        write(file, HEADER + BODY, NOW + timedelta(days=1, minutes=1))
        build_ai_dailies(config, dry_run=False, now=NOW)
        (tmp_path / "claude/projects/C--work" / f"{S1}.jsonl").unlink()
        build_ai_dailies(config, dry_run=False, now=NOW + timedelta(days=2))
        row, = changes(tmp_path, DAY + timedelta(days=1), "claude-code")
        assert row["kind"] == "added" and row["name"] == "UniqueName"
        assert row["evidence"][0]["sessionId"] == S1
        assert changes(tmp_path, DAY + timedelta(days=2), "claude-code") == []
        assert "unobservedWrites" not in json.loads((tmp_path / DATA / "snapshot.json").read_bytes())
    finally:
        junction.rmdir()


def test_invalid_yaml_calendar_date_keeps_hash_and_falls_back_to_file_name(tmp_path):
    config, note_folder = setup(tmp_path)
    build_ai_dailies(config, dry_run=False, now=NOW - timedelta(days=1))
    file = Path.home() / "personal/calendar.md"
    write(file, "---\nname: ignored\ndescription: 2026-02-30\n---\n" + BODY, NOW - timedelta(hours=9))
    build_ai_dailies(config, dry_run=False, now=NOW)
    item, = json.loads((tmp_path / DATA / "snapshot.json").read_bytes())["files"].values()
    assert item["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
    assert item["name"] == item["description"] == item["type"] == ""
    assert "足した「calendar.md」" in read_note(note_folder)
