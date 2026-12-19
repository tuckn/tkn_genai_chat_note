"""Record lines of an Action's Notes and Log: the current form below date headings and the earlier dated form."""

from __future__ import annotations

import re
from pathlib import Path

from tkn_genai_chat_note.action_notes import cited_sessions, load_actions, notes_lines
from tkn_genai_chat_note.path_text import PathText
from tkn_genai_chat_note.process_settings import DEFAULT_RECORD_LINE, ActionSections, ActionSettings, NotesSettings

S1 = "11111111-1111-4111-8111-111111111111"
S2 = "22222222-2222-4222-8222-222222222222"
S3 = "33333333-3333-4333-8333-333333333333"
S4 = "44444444-4444-4444-8444-444444444444"
S5 = "55555555-5555-4555-8555-555555555555"

BODY = f"""## 3. Gaps & Actions

- DECIDED (user): Not in Notes. 根拠: Claude Code {S5}

## 4. Notes

- 2026-11-08 決定（本人）：Earlier form. 根拠：Claude Code {S1}
- 2026-11-08 実施（Codex）：Same evidence. 根拠：同上

### 2026-11-09

- CHECKED (Claude Code): Looked at the folder。根拠: Claude Code {S2}（[開く](claude://claude.ai/epitaxy/local_x)）
- DONE (Claude Code): Made the Action。根拠: 同上
- DECIDED (user, via tkn-genai-chat-note): Keep it。根拠: Codex {S3}
- DECIDED(user):Without spaces。根拠:Codex {S4}
- A free note (draft): not a record. 根拠: Claude Code {S5}
- TODO (later): not a record either. 根拠: Claude Code {S5}

### Visible output

- https://example.com
"""


def test_both_record_forms_are_read_and_free_notes_are_not() -> None:
    heading = re.compile(ActionSections().notes)
    lines = notes_lines(BODY, heading)
    found, count = cited_sessions(lines, re.compile(DEFAULT_RECORD_LINE), ["同上"])
    assert found == {S1, S2, S3, S4}
    assert count == 6


def test_record_groups() -> None:
    record = re.compile(DEFAULT_RECORD_LINE)
    current = record.match(f"- DECIDED (user, via tkn-genai-chat-note): Keep it。根拠: Codex {S3}")
    assert current is not None
    assert current.group("date") is None
    assert (current.group("kind"), current.group("actor"), current.group("conclusion")) == (
        "DECIDED", "user, via tkn-genai-chat-note", "Keep it")
    assert current.group("evidence") == f"Codex {S3}"
    earlier = record.match(
        f"- 2026-11-08 決定（本人。tkn-genai-chat-noteが抽出）：Earlier form。根拠：Claude Code {S1}")
    assert earlier is not None
    assert (earlier.group("date"), earlier.group("kind"), earlier.group("actor")) == (
        "2026-11-08", "決定", "本人。tkn-genai-chat-noteが抽出")
    assert earlier.group("evidence") == f"Claude Code {S1}"


LOG_BODY = f"""## 4. Notes

- 本人のメモ（記録の行ではない）。根拠: Claude Code {S5}
- 2026-11-08 決定（本人）：Earlier form in Notes. 根拠：Claude Code {S1}

### Visible output

- https://example.com

## 5. Log

### 2026-11-13

- DECIDED (user): Moved the record lines to Log。根拠: Claude Code {S2}
- DONE (Claude Code): Same evidence。根拠: 同上

## 6. Changelog

- DONE (Claude Code): Not in a record section。根拠: Claude Code {S3}

## Log book

- CHECKED (Codex): A heading that starts with Log counts。根拠: Codex {S4}
"""


def test_notes_and_log_sections_are_both_read() -> None:
    heading = re.compile(ActionSections().notes)
    lines = notes_lines(LOG_BODY, heading)
    assert "- 本人のメモ（記録の行ではない）。根拠: Claude Code " + S5 in lines
    assert not any(S3 in line for line in lines)
    found, count = cited_sessions(lines, re.compile(DEFAULT_RECORD_LINE), ["同上"])
    assert found == {S1, S2, S4}
    assert count == 4


def test_a_log_heading_inside_notes_stays_part_of_notes() -> None:
    body = f"## 4. Notes\n\n### Log\n\n- DONE (Codex): Nested。根拠: Codex {S1}\n\n## 5. Other\n\n" \
           f"- DONE (Codex): Outside。根拠: Codex {S2}\n"
    lines = notes_lines(body, re.compile(ActionSections().notes))
    found, _ = cited_sessions(lines, re.compile(DEFAULT_RECORD_LINE), ["同上"])
    assert found == {S1}


def test_a_log_without_notes_and_an_empty_notes_before_a_log_are_read() -> None:
    record = re.compile(DEFAULT_RECORD_LINE)
    heading = re.compile(ActionSections().notes)
    log_only = f"## 1. Context\n\n- x\n\n## 5. Log\n\n### 2026-11-13\n\n- DONE (Codex): Only Log。根拠: Codex {S1}\n"
    assert cited_sessions(notes_lines(log_only, heading), record, ["同上"]) == ({S1}, 1)
    empty_notes = f"## 4. Notes\n\n## 5. Log\n\n### 2026-11-13\n\n- DONE (Codex): After empty Notes。根拠: Codex {S2}\n"
    assert cited_sessions(notes_lines(empty_notes, heading), record, ["同上"]) == ({S2}, 1)


def test_load_actions_cites_a_session_once_from_notes_and_log(tmp_path: Path) -> None:
    folder = tmp_path / "actions"
    folder.mkdir()
    (folder / "20261113 Split the record lines.md").write_text(
        "---\ntype: action\ntitle: Split the record lines\nstatus: InProgress\n---\n\n"
        f"## 4. Notes\n\n- 2026-11-12 決定（本人）：In Notes. 根拠：Claude Code {S1}\n\n"
        f"## 5. Log\n\n### 2026-11-13\n\n- DONE (Claude Code): In Log。根拠: Claude Code {S1}\n"
        f"- CHECKED (Codex): Another session。根拠: Codex {S2}\n",
        encoding="utf-8")
    note_folder = NotesSettings(root=tmp_path, actions=ActionSettings(dir="actions"))
    notes, issues = load_actions(note_folder, PathText(), 540)
    assert issues == []
    assert [(note.notes_session_ids, note.record_count) for note in notes] == [({S1, S2}, 3)]

