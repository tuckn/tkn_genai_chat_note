"""Record lines of an Action's Notes and Log: the current form below date headings and the earlier dated form."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from tkn_genai_chat_note.action_notes import ActionNote, cited_sessions, goal_summary, load_actions, notes_lines
from tkn_genai_chat_note.ai_daily_context import diary_context
from tkn_genai_chat_note.path_text import PathText
from tkn_genai_chat_note.process_settings import (
    DEFAULT_RECORD_LINE,
    ActionFrontmatter,
    ActionSections,
    ActionSettings,
    NotesSettings,
)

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



def test_goal_labels_join_their_first_item_and_do_not_use_up_the_lines() -> None:
    goal = """
- **To-Be**:

- **End state**:
  - The diary names the work
  - The report is complete
- **Constraints：**
  - [ ] Read only
- **A goal in bold without a colon**
- **Note**: text on the same line
### Later
Plain text
""".splitlines()
    assert goal_summary(goal, 20) == [
        "- End state: The diary names the work", "- The report is complete", "- Constraints: [ ] Read only",
        "- **A goal in bold without a colon**", "- **Note**: text on the same line", "### Later", "Plain text"]
    assert goal_summary(goal, 2) == goal_summary(goal, 20)[:2]
    assert goal_summary(["- **To-Be**:", "### Later", "- item"]) == ["### Later", "- item"]
    assert goal_summary(["- **To-Be**:", "- **End state**:"]) == []
    # Only a nested item belongs to a bulleted label; a paragraph label takes the list below it.
    assert goal_summary(["- **To-Be**:", "- A goal of its own"]) == ["- A goal of its own"]
    assert goal_summary(["- **To-Be**:", " - Still the same level"]) == ["- Still the same level"]
    assert goal_summary(["- **To-Be**:", "  - ", "  - [ ]", "  - Filled"]) == ["- To-Be: Filled"]
    assert goal_summary(["- **To-Be**:", "\t- Nested"]) == ["- To-Be: Nested"]
    assert goal_summary(["**To-Be**:", "", "- Below"]) == ["- To-Be: Below"]
    assert goal_summary(["**To-Be**:", "**End state**:", "- Below"]) == ["- End state: Below"]


def test_nested_goal_labels_keep_the_labels_around_them() -> None:
    goal = """
- **As-Is**:
  - **Backup**:
    - by hand
    - weekly
  - **Restore**:
    - [x] tested
- **To-Be**:
  - **Backup**:
    - automatic
- Unrelated
""".splitlines()
    assert goal_summary(goal) == [
        "- As-Is / Backup: by hand", "- weekly", "- As-Is / Restore: [x] tested", "- To-Be / Backup: automatic",
        "- Unrelated"]
    assert goal_summary(["- **To-Be**:", "  - **Backup**:", "  - sibling"]) == ["- To-Be: sibling"]


def _load_one(tmp_path: Path, frontmatter: str, settings: ActionSettings | None = None) -> ActionNote:
    folder = tmp_path / "actions"
    folder.mkdir(exist_ok=True)
    (folder / "work.md").write_text(f"---\ntitle: Work\n{frontmatter}\n---\n\n## Goal\n\n- **To-Be**:\n  - Done\n",
                                    encoding="utf-8")
    notes, issues = load_actions(
        NotesSettings(root=tmp_path, actions=settings or ActionSettings(dir="actions")), PathText(), 540)
    assert issues == []
    return notes[0]


def test_the_next_step_is_used_only_for_days_it_already_held(tmp_path: Path) -> None:
    # 2026-12-18T16:00Z is 2026-12-19 in the configured offset.
    note = _load_one(tmp_path, 'status: InProgress\nnextStep: "Check  the\\nresult"\nupdated: "2026-12-18T16:00:00Z"')
    assert note.goal_lines == ["- To-Be: Done"]
    assert note.next_step_as_of(date(2026, 12, 18)) == ""
    assert note.next_step_as_of(date(2026, 12, 19)) == "Check the result"
    assert note.next_step_as_of(None) == "Check the result"
    shown = diary_context("", "", [note], 3000, date(2026, 12, 19)).notes
    assert shown == ["対応Action\nWork (InProgress)\n- To-Be: Done\n次に行うこと: Check the result"]
    assert "次に行うこと" not in diary_context("", "", [note], 3000, date(2026, 12, 18)).notes[0]


def test_the_next_step_needs_an_open_action_and_a_known_update_time(tmp_path: Path) -> None:
    day = date(2026, 12, 19)
    assert _load_one(tmp_path, "status: Done\nnextStep: x\nupdated: 2026-12-01").next_step_as_of(day) == ""
    assert _load_one(tmp_path, "status: InProgress\nnextStep: x").next_step_as_of(day) == ""
    assert _load_one(tmp_path, "status: InProgress\nnextStep:\nupdated: 2026-12-01").next_step_as_of(day) == ""
    off = ActionSettings(dir="actions", frontmatter=ActionFrontmatter(next_step=None))
    assert _load_one(tmp_path, "status: InProgress\nnextStep: x\nupdated: 2026-12-01", off).next_step == ""
