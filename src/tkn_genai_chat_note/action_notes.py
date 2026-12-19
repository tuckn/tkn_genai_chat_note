"""Read Action notes straight from Markdown (design 3.6); never writes.

Frontmatter keys, statuses, the Notes heading and the record-line format come from
`notes.actions` settings, so another layout only needs another configuration.
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from .digests import UUID
from .path_text import PathText
from .process_settings import NotesSettings
from .runtime import PipelineError

HEADING = re.compile(r"^(#{1,6})\s+")
DATE_HEADING = re.compile(r"^(#{1,6})\s+(\d{4}-\d{2}-\d{2})(?:\b|[:：]|\s|$)")
# A line that only labels the items below it: `- **To-Be**:`. The colon tells it from a goal in bold.
LABEL = re.compile(r"^\s*(?P<bullet>[-*+]\s+)?\*\*(?P<name>[^*]+?)(?:[:：]\s*\*\*|\*\*\s*[:：])\s*$")
BULLET = re.compile(r"^[-*+]\s+")
EMPTY_ITEM = re.compile(r"^[-*+](?:\s+\[.\])?$")
GOAL_LINES = 6
INLINE_DATE = re.compile(r"^\s*[-*]\s+(\d{4}-\d{2}-\d{2})(?:\b|[:：]|\s|$)")


@dataclass
class ActionNote:
    path: Path
    relative_path: str  # note key, absolute outside notes.root
    stem: str
    id: str | None
    title: str
    status: str
    updated: datetime | None
    aliases: list[str]
    repositories: list[str]
    in_progress: bool
    closed: bool
    created: date | None = None  # local dates; None when the Frontmatter does not say
    started: date | None = None
    completed: date | None = None
    notes_session_ids: set[str] = field(default_factory=set)
    record_count: int = 0
    issues: list[str] = field(default_factory=list)

    goal_lines: list[str] = field(default_factory=list)
    description: str = ""
    next_step: str = ""
    updated_on: date | None = None  # local date of `updated`
    recent_notes: list[str] = field(default_factory=list)
    dated_notes: list[tuple[date | None, str]] = field(default_factory=list)

    def key(self) -> str:
        return normalize_name(self.relative_path)

    def next_step_as_of(self, as_of: date | None) -> str:
        """The next step when it already held on that day; the Frontmatter keeps only the latest one."""
        if self.closed or (as_of is not None and (self.updated_on is None or self.updated_on > as_of)):
            return ""
        return self.next_step

    def notes_as_of(self, as_of: date | None, limit: int = 5) -> list[str]:
        if not self.dated_notes:
            return self.recent_notes[-limit:]
        selected = [
            text for entry_date, text in self.dated_notes
            if as_of is None or entry_date is None or entry_date <= as_of
        ]
        return selected[-limit:]


def normalize_name(value: str) -> str:
    return unicodedata.normalize("NFC", value).replace("\\", "/").casefold()


def _frontmatter(text: str) -> tuple[dict[str, Any], str, str | None]:
    if not text.startswith("---"):
        return {}, text, None
    match = re.match(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text, re.DOTALL)
    if not match:
        return {}, text, "frontmatter has no closing delimiter"
    try:
        value = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}, text[match.end():], "frontmatter is not valid YAML"
    return (value if isinstance(value, dict) else {}), text[match.end():], None


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [str(item) for item in value if isinstance(item, str | int | float) and str(item).strip()]
    return []


def _datetime(value: Any, utc_offset_minutes: int) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day)
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(timedelta(minutes=utc_offset_minutes)))
    return parsed


def _local_date(value: Any, utc_offset_minutes: int) -> date | None:
    parsed = _datetime(value, utc_offset_minutes)
    return parsed.astimezone(timezone(timedelta(minutes=utc_offset_minutes))).date() if parsed else None


def notes_lines(body: str, heading: re.Pattern[str]) -> list[str]:
    """Lines of every section that holds record lines (Notes, and Log since the 2026-11-13 rule).

    Each section runs from a heading that matches `heading` to the next heading of the same or higher
    level; that next heading may start another such section. The sections' lines are returned in order.
    """
    result: list[str] = []
    level: int | None = None
    for line in body.splitlines():
        match = HEADING.match(line)
        if level is not None and match and len(match.group(1)) <= level:
            level = None
        if level is None:
            if match and heading.search(line):
                level = len(match.group(1))
            continue
        result.append(line)
    return result


def goal_summary(lines: list[str], limit: int = GOAL_LINES) -> list[str]:
    """The first lines of a Goal. A label joins its first item, after the labels it is nested in;
    a label without items is left out."""
    result: list[str] = []
    labels: list[tuple[int, str]] = []  # (the least indent of an item below the label, its name)
    waiting = False  # The innermost label has no item yet.
    for line in lines:
        text = line.strip()
        if not text or EMPTY_ITEM.match(text):
            continue
        expanded = line.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip())
        match = LABEL.match(line)
        if HEADING.match(line):
            labels = []
        else:
            # A paragraph label holds the list below it, but not the next paragraph label.
            same_level = match is not None and not match.group("bullet")
            labels = [item for item in labels if item[0] < indent or (item[0] == indent and not same_level)]
        if match:
            labels.append((indent + len(match.group("bullet") or ""), match.group("name").strip()))
            waiting = True
            continue
        if waiting and labels:
            text = f"- {' / '.join(name for _, name in labels)}: {BULLET.sub('', text)}"
        waiting = False
        result.append(text)
    return result[:limit]


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _dated_notes(body: str, heading: re.Pattern[str], record: re.Pattern[str]) -> list[tuple[date | None, str]]:
    """Collect non-empty lines from Notes/Log sections with the date from their subheading or prefix."""
    result: list[tuple[date | None, str]] = []
    level: int | None = None
    current_date: date | None = None
    date_level: int | None = None
    last_inline_date: date | None = None
    for line in body.splitlines():
        match = HEADING.match(line)
        if level is not None and match and len(match.group(1)) <= level:
            level = None
            current_date = None
            date_level = None
            last_inline_date = None
        if level is None:
            if match and heading.search(line):
                level = len(match.group(1))
                current_date = None
                date_level = None
                last_inline_date = None
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if match:
            last_inline_date = None
            sub_level = len(match.group(1))
            dm = DATE_HEADING.match(line)
            parsed = _parse_iso_date(dm.group(2)) if dm else None
            if parsed is not None:
                current_date = parsed
                date_level = sub_level
            elif date_level is not None and sub_level <= date_level:
                current_date = None
                date_level = None
            result.append((current_date, stripped))
            continue
        rec = record.match(line)
        rec_date = _parse_iso_date(rec.group("date")) if rec and "date" in rec.groupdict() else None
        if rec_date is None:
            im = INLINE_DATE.match(line)
            rec_date = _parse_iso_date(im.group(1)) if im else None
        if rec_date is not None:
            line_date: date | None = rec_date
            last_inline_date = rec_date
        elif line[:1].isspace() and last_inline_date is not None:
            line_date = last_inline_date
        else:
            last_inline_date = None
            line_date = current_date
        result.append((line_date, stripped))
    return result


def cited_sessions(lines: list[str], record: re.Pattern[str], same: list[str]) -> tuple[set[str], int]:
    """Session IDs cited as evidence by record lines; `同上` (configurable) repeats the previous evidence."""
    found: set[str] = set()
    previous: set[str] = set()
    count = 0
    for line in lines:
        match = record.match(line)
        if not match:
            continue
        count += 1
        evidence = (match.group("evidence") or "").strip()
        ids = {value.casefold() for value in UUID.findall(evidence)}
        if not ids and any(evidence.startswith(marker) for marker in same):
            ids = previous
        found.update(ids)
        previous = ids
    return found, count


def load_actions(
    locations: NotesSettings, paths: PathText, utc_offset_minutes: int,
) -> tuple[list[ActionNote], list[str]]:
    locations.check_root()
    actions_root = locations.actions_root
    if actions_root is None:
        return [], []  # notes.actions.dir: null
    if not actions_root.is_dir():
        raise PipelineError(f"Action folder not found: {actions_root} (notes.actions.dir); "
                            "correct the setting, or set notes.actions.dir: null to disable Action notes")
    if locations.key(actions_root) == ".":
        raise PipelineError("notes.actions.dir is notes.root itself; use a folder below it, "
                            "or omit notes.root and write absolute paths")
    settings = locations.actions
    keys = settings.frontmatter
    heading = re.compile(settings.sections.notes)
    goal = re.compile(settings.sections.goal)
    record = re.compile(settings.record_line)
    in_progress = {value.casefold() for value in settings.statuses.in_progress}
    closed = {value.casefold() for value in settings.statuses.closed}
    notes: list[ActionNote] = []
    issues: list[str] = []
    prefix = Path(locations.key(actions_root))
    physical = actions_root.resolve()
    for folder, directories, files in os.walk(actions_root):
        if not Path(folder).resolve().is_relative_to(physical):
            directories.clear()
            continue
        directories[:] = sorted(name for name in directories if not name.startswith("."))
        for name in sorted(files):
            if not name.casefold().endswith(".md"):
                continue
            path = Path(folder) / name
            if path.is_symlink() and not path.resolve().is_relative_to(physical):
                continue
            try:
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                issues.append(f"{path}: {type(exc).__name__}")
                continue
            metadata, body, problem = _frontmatter(text)

            def value(key: str | None, metadata: dict[str, Any] = metadata) -> Any:
                return metadata.get(key) if key else None

            status = str(value(keys.status) or "").strip()
            stem = path.stem
            relative = (prefix / path.relative_to(actions_root)).as_posix()
            lines = notes_lines(body, heading)
            dated = _dated_notes(body, heading, record)
            session_ids, count = cited_sessions(lines, record, settings.same_evidence)
            note = ActionNote(
                path=path,
                relative_path=relative,
                stem=stem,
                id=str(value(keys.id)) if value(keys.id) else None,
                title=str(value(keys.title) or stem).strip(),
                status=status,
                updated=_datetime(value(keys.updated), utc_offset_minutes),
                aliases=_strings(value(keys.aliases)),
                repositories=_strings(value(keys.repositories)),
                in_progress=status.casefold() in in_progress,
                closed=status.casefold() in closed,
                created=_local_date(value(keys.created), utc_offset_minutes),
                started=_local_date(value(keys.started), utc_offset_minutes),
                completed=_local_date(value(keys.completed), utc_offset_minutes),
                notes_session_ids=session_ids,
                record_count=count,
                goal_lines=goal_summary(notes_lines(body, goal)),
                description=" ".join(" ".join(_strings(value(keys.description))).split()),
                next_step=" ".join(" ".join(_strings(value(keys.next_step))).split()),
                updated_on=_local_date(value(keys.updated), utc_offset_minutes),
                recent_notes=[text for _, text in dated][-5:],
                dated_notes=dated,
            )
            if problem:
                note.issues.append(problem)
                issues.append(f"{relative}: {problem}")
            notes.append(note)
    return notes, issues
