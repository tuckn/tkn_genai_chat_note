"""Record lines of an Action's Notes and Log: the current form below date headings and the earlier dated form."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from tkn_genai_chat_note.action_notes import ActionNote, cited_sessions, goal_summary, load_actions, notes_lines
from tkn_genai_chat_note.ai_daily_context import ActionBrief, DiaryContext, action_text, diary_context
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
    shown = diary_context("", "", [note], 3000, date(2026, 12, 19)).bounded(3000)["notes"]
    assert shown == "対応Action\nWork (InProgress)\n- To-Be: Done\n次に行うこと: Check the result"
    assert "次に行うこと" not in diary_context("", "", [note], 3000, date(2026, 12, 18)).bounded(3000)["notes"]


def test_the_next_step_needs_an_open_action_and_a_known_update_time(tmp_path: Path) -> None:
    day = date(2026, 12, 19)
    assert _load_one(tmp_path, "status: Done\nnextStep: x\nupdated: 2026-12-01").next_step_as_of(day) == ""
    assert _load_one(tmp_path, "status: InProgress\nnextStep: x").next_step_as_of(day) == ""
    assert _load_one(tmp_path, "status: InProgress\nnextStep:\nupdated: 2026-12-01").next_step_as_of(day) == ""
    off = ActionSettings(dir="actions", frontmatter=ActionFrontmatter(next_step=None))
    assert _load_one(tmp_path, "status: InProgress\nnextStep: x\nupdated: 2026-12-01", off).next_step == ""


def _cost(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False)) - 2


def test_the_description_is_read_as_one_line(tmp_path: Path) -> None:
    assert _load_one(tmp_path, 'status: Done\ndescription: "Two\\n lines"').description == "Two lines"
    assert _load_one(tmp_path, "status: Done").description == ""
    off = ActionSettings(dir="actions", frontmatter=ActionFrontmatter(description=None))
    assert _load_one(tmp_path, "status: Done\ndescription: x", off).description == ""


def test_every_action_is_introduced_before_any_detail() -> None:
    # Every detail line has the same length, so each step of the budget adds the next line in the order of use.
    briefs = [ActionBrief(f"Action {n} (InProgress)", f"Purpose {n}", f"S{n}", [f"- Goal   {n}"],
                          [f"old      {n}", f"new      {n}"]) for n in range(3)]
    briefs[2].description = ""
    heads = "対応Action\nAction 0 (InProgress): Purpose 0\n\nAction 1 (InProgress): Purpose 1\n\nAction 2 (InProgress)"
    assert action_text(briefs, _cost(heads)) == heads
    step = _cost("\n次に行うこと: S0")
    order, text = [], heads
    for n in range(1, 13):
        after = action_text(briefs, _cost(heads) + n * step)
        order += [line for line in after.split("\n") if line and line not in text.split("\n")]
        assert action_text(briefs, _cost(heads) + n * step - 1) == text
        text = after
    assert order == ["次に行うこと: S0", "次に行うこと: S1", "次に行うこと: S2",
                     "- Goal   2", "- Goal   0", "- Goal   1",
                     "new      0", "new      1", "new      2", "old      0", "old      1", "old      2"]
    assert text.split("\n\n")[0].split("\n") == [
        "対応Action", "Action 0 (InProgress): Purpose 0", "- Goal   0", "次に行うこと: S0", "old      0", "new      0"]
    assert action_text(briefs, 10_000) == text


def test_a_day_with_too_many_actions_shortens_the_descriptions() -> None:
    briefs = [ActionBrief(f"Action {n} (Done)", '説明"' * 40 if n else "短い", "次", ["- 目標"]) for n in range(8)]
    text = action_text(briefs, 700)
    assert _cost(text) <= 700
    assert all(f"Action {n} (Done): " in text for n in range(8))
    assert "Action 0 (Done): 短い" in text and text.count("…") == 7
    for budget in range(0, 400):
        assert _cost(action_text(briefs, budget)) <= budget or not action_text(briefs, budget)
    assert action_text(briefs, 5) == ""


def test_the_linked_actions_share_the_reference_limit_with_the_other_notes() -> None:
    context = DiaryContext(["前日の項目"], ["記憶の候補\n" + "題" * 900], 1000,
                           [ActionBrief(f"Action {n} (InProgress)", "説明" * 30) for n in range(6)])
    result = context.bounded(5000)
    assert len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) <= 1000
    assert result["previousCarryovers"] and all(f"Action {n} (InProgress): 説明" in result["notes"] for n in range(6))


def test_long_notes_leave_room_for_every_action() -> None:
    others = ["前日のつまずき\n" + "長" * 3000, "記憶の候補\n" + "題" * 3000]
    short = [ActionBrief(f"Action {n} (InProgress)", "説明" * 20) for n in range(20)]
    notes = DiaryContext([], others, 3000, short).bounded(9000)["notes"]
    assert all(f"Action {n} (InProgress): {'説明' * 20}" in notes for n in range(20))
    assert "前日のつまずき" in notes and "記憶の候補" in notes
    # Long descriptions shrink before the other notes lose their third.
    long = [ActionBrief(f"Action {n} (InProgress)", "説明" * 200) for n in range(20)]
    notes = DiaryContext([], others, 3000, long).bounded(9000)["notes"]
    assert all(f"Action {n} (InProgress): 説明" in notes for n in range(20)) and notes.count("長") > 400
    # One short Action does not need its share, but its details may use it.
    one = [ActionBrief("Action (InProgress)", "説明", log=["記" * 600])]
    assert "記" * 600 in DiaryContext([], others, 3000, one).bounded(9000)["notes"]
    assert len(json.dumps(DiaryContext([], others, 300, long).bounded(9000), ensure_ascii=False)) <= 310


def test_an_action_that_cannot_fit_takes_no_room_from_the_other_notes() -> None:
    huge = [ActionBrief("題" * 200)]
    assert "候補" in DiaryContext([], ["記憶の候補"], 120, huge).bounded(9000)["notes"]
    # An empty note needs no separator, so titles that just fit are all shown.
    briefs = [ActionBrief(f"Action {n} (Done)") for n in range(5)]
    full = action_text(briefs, 1000)
    empty = len(json.dumps({"previousCarryovers": [], "notes": ""}, separators=(",", ":")))
    context = DiaryContext([], ["前日", "記憶"], empty + _cost(full), briefs)
    assert context.bounded(9000)["notes"] == full
