"""Build the AI's diary from source-cited extraction or stage 2a mechanical counts.

The note goes to `vault.ai_dailies` only for a finished day. A new note is created; a note still
exactly as this command last wrote it is rebuilt; a note the person changed is not rebuilt, and
conversations it does not name yet are appended under `## 追加（<日時>）`. A note changed in the
last 30 minutes is left for the next run, and the note is read again right before it is
replaced. `--dry-run` writes previews and a report below `processes.state_root` only.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import __version__
from .action_links import (
    Conversation,
    ConversationLoad,
    LinkResult,
    check_process_roots,
    digest_context,
    files_since,
    link_conversations,
    load_conversations,
    load_link_actions,
)
from .ai_daily_context import diary_context, dream_headings
from .ai_daily_generation import COUNTS, DailyGeneration, DailyProfile, Extraction
from .ai_daily_input import DailyContractError, _interactive, prepare_input, work_groups
from .ai_daily_metrics import activity_dates, day_metrics, score, start_date, start_metrics, totals, work_dates
from .ai_daily_render import diary_page, item_line
from .ai_daily_text import (
    SECTIONS,
    archive_notice,
    redact,
    redact_value,
    without_archive_notice,
    written_archive_notice,
)
from .api_inference import ApiClient
from .chat_sources import archive_warnings, unreadable_archives
from .config import AppConfig
from .digests import PASTED_BLOCK, DigestContext
from .generation_usage import usage_totals
from .locks import exclusive_lock
from .memory_changes import HEADING, MemoryHistory, memory_section
from .memory_sources import protect_memory
from .path_text import PathText
from .process_settings import AGENT_DISPLAY_NAMES, CHAT_APPS
from .runtime import InferenceConfig, PipelineError, atomic_write_bytes, atomic_write_json
from .vault_actions import ActionNote

PROCESSOR = "tkn-genai-chat-note"
METRICS_SCHEMA_VERSION = "1.0.0"
STATE_SCHEMA_VERSION = "1.0.0"
REPORT_SCHEMA_VERSION = "1.0.0"
QUIET_MINUTES = 30
MAX_ITEMS = 30
MAX_ACTIONS = 3
TOP_CONVERSATIONS = 3
TITLE_CHARS = 60
APP_NAMES = dict(AGENT_DISPLAY_NAMES)
FAILURE_LABELS = {"not-found": "ファイルがない", "permission": "権限", "encoding": "文字コード",
                  "timeout": "時間切れ", "too-large": "大きすぎる", "other": "その他"}
PLAIN = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
UPDATED_LINE = re.compile(r"^updated:[^\r\n]*", re.MULTILINE)


def _one_line(text: str, limit: int) -> str:
    single = " ".join(PASTED_BLOCK.sub(" ", text).replace("[[", "[ [").replace("]]", "] ]").split())
    single = redact(single)
    return single if len(single) <= limit else single[: limit - 1] + "…"


def _hhmm(value: str | None) -> str:
    return value[11:16] if value and len(value) >= 16 else "--:--"


def _stem(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name[:-3] if name.casefold().endswith(".md") else name


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class DiaryItem:
    """One conversation as the diary of one date sees it."""

    conversation: Conversation
    row: dict[str, Any] | None
    day: dict[str, Any]
    start: dict[str, Any] | None

    @property
    def app(self) -> str:
        return str(self.conversation.session["sessionRef"]["app"])

    @property
    def session_id(self) -> str:
        return str(self.conversation.session["sessionRef"]["sessionId"])

    @property
    def evidence(self) -> str:
        return f"{APP_NAMES.get(self.app, self.app)} {self.session_id}"

    def actions(self) -> list[str]:
        return [_stem(link["action"]) for link in (self.row or {}).get("links", [])]

    def title(self) -> str:
        session = self.conversation.session
        if session.get("title"):
            return _one_line(str(session["title"]), TITLE_CHARS)
        requests = session["userRequests"]
        if requests:
            return _one_line(requests[0]["text"], TITLE_CHARS)
        return "（codex exec）" if session.get("originator") == "codex_exec" else "（タイトルなし）"

    def line(self) -> str:
        session = self.conversation.session
        folder = f"作業フォルダ {session['repo']}" if session.get("repo") else "作業フォルダ不明"
        requests = self.day["humanRequests"]
        said = f"本人の発言 {requests}件" if requests else "本人の発言なし"
        actions = [f"[[{name}]]" for name in self.actions()]
        if len(actions) > MAX_ACTIONS:
            actions = [*actions[:MAX_ACTIONS], f"ほか{len(actions) - MAX_ACTIONS}件"]
        refs = "、".join([*actions, self.evidence])
        when = f"{_hhmm(self.day['firstLocalTime'])}〜{_hhmm(self.day['lastLocalTime'])}"
        return f"- {when} {APP_NAMES.get(self.app, self.app)}「{self.title()}」：{folder}、{said}（{refs}）"

    def record(self) -> dict[str, Any]:
        session = self.conversation.session
        return {
            "sessionRef": session["sessionRef"], "title": session.get("title"), "cwd": session["cwd"],
            "repo": session["repo"], "originator": session.get("originator", ""),
            "decision": (self.row or {}).get("decision"),
            "actions": [link["action"] for link in (self.row or {}).get("links", [])],
            "subagentFiles": len(self.conversation.subagents),
            "digest": {"relativePath": self.conversation.digest["file"]["relativePath"],
                       "contentSha256": self.conversation.digest["file"]["contentSha256"]},
            "day": self.day, "start": self.start,
        }


def diary_items(conversations: list[Conversation], day: date, links: LinkResult,
                context: DigestContext) -> tuple[list[DiaryItem], list[dict[str, Any]]]:
    """The day's conversations, and those that only had slash commands or lines the application
    wrote that day (no request, no answer, no tool execution), which the diary leaves out."""
    key = day.isoformat()
    rows = links.by_conversation()
    items = []
    idle = []
    for conversation in conversations:
        dates = work_dates(conversation, context)
        if key not in dates:
            if key in activity_dates(conversation, context):
                idle.append(conversation.session["sessionRef"])
            continue
        row = rows.get(conversation.key)
        started = start_date(conversation, context) == key
        items.append(DiaryItem(conversation, row, day_metrics(conversation, key, context),
                               start_metrics(conversation, row, context) if started else None))
    items.sort(key=lambda item: (item.day["firstLocalTime"] or "", item.session_id))
    return items, idle


def _trouble_lines(items: list[DiaryItem], summary: dict[str, Any], *, actions: bool = True) -> list[str]:
    failures = summary["readFailures"]
    failure_text = f"読み込みの失敗 {sum(failures.values())}件"
    if failures:
        failure_text += "（" + "、".join(f"{FAILURE_LABELS.get(kind, kind)} {count}件"
                                       for kind, count in sorted(failures.items(), key=lambda x: -x[1])) + "）"
    lines = [
        f"- 資料探し：読む・探す・一覧 {summary['lookups']}回。{failure_text}、"
        f"同じ検索の繰り返し {summary['repeatedSearches']}件、3回以上読んだファイル {summary['rereadFiles']}件、"
        f"広すぎる走査 {summary['broadScans']}件",
        f"- 本人の拒否 {summary['rejections']}件。本人の訂正らしい発言 {summary['correctionCandidates']}件"
        "（語句で拾った候補で、確かめていない）",
    ]
    rules = summary["actionRules"]
    if not actions:
        pass  # vault.actions.dir: null
    elif rules["startedWithWork"]:
        lines.append(f"- Actionの規則：この日に始まり作業（commit・ファイルの作成など）をした会話 "
                     f"{rules['startedWithWork']}件のうち、作業の前にActionを読んだ {rules['readActionBeforeWork']}件、"
                     f"ActionのLog・Notesにこの会話を根拠にした行がある {rules['recordedInNotes']}件")
    else:
        lines.append("- Actionの規則：この日に始まり作業（commit・ファイルの作成など）をした会話はない")
    ranked = sorted((item for item in items if score(item.day)), key=lambda item: -score(item.day))
    for item in ranked[:TOP_CONVERSATIONS]:
        day = item.day
        parts = [f"{label} {count}件" for label, count in (
            ("読み込みの失敗", sum(day["readFailures"].values())), ("同じ検索の繰り返し", day["repeatedSearches"]),
            ("3回以上読んだファイル", len(day["rereadFiles"])), ("広すぎる走査", len(day["broadScans"])),
            ("本人の拒否", day["rejections"])) if count]
        lines.append(f"- {APP_NAMES.get(item.app, item.app)}「{item.title()}」：{'、'.join(parts)}（{item.evidence}）")
    return lines


def _yaml(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


@dataclass(frozen=True)
class NoteIdentity:
    note_id: str
    created: str
    updated: str


def render_note(config: AppConfig, day: date, items: list[DiaryItem], summary: dict[str, Any],
                daily_stem: str | None, identity: NoteIdentity, extraction: Extraction | None = None,
                *, agent: str | None = None, notice: str = "") -> str:
    settings = config.vault.ai_dailies
    actions = list(dict.fromkeys(name for item in items for name in item.actions()))
    apps = agent or "・".join(APP_NAMES[app] for app in APP_NAMES if any(item.app == app for item in items))
    title = _stem(settings.relative_path(day, agent=agent))
    description = (f"{day.isoformat()}の{apps}の会話 {len(items)}件の一覧と、つまずきの数え上げ。"
                   "生成AIを使わずに作ったため、うまくいったこと・本人から学んだこと・持ち越しはまだ書いていない")
    generator = PROCESSOR
    if extraction:
        generator += f" ({extraction.model})"
        actions = [redact(a) for a in actions]
        title = redact(title)
        limit = config.processes.ai_dailies.max_output_chars - 1
        body, description = diary_page(extraction, summary, daily_stem, limit,
                                       actions=config.vault.actions.dir is not None)
    note_type = settings.type if PLAIN.fullmatch(settings.type) else _yaml(settings.type)
    lines = ["---", f"type: {note_type}", f"schemaVersion: {_yaml(settings.schema_version)}",
             f"title: {_yaml(title)}", f"description: {_yaml(description)}"]
    if agent:
        lines.append(f"agent: {_yaml(agent)}")
    lines += ["actions:", *(f"  - {_yaml(f'[[{name}]]')}" for name in actions)] if actions else ["actions: []"]
    lines += [f"generator: {_yaml(generator)}", "reviewStatus: unreviewed",
              f"created: {_yaml(identity.created)}", f"updated: {_yaml(identity.updated)}",
              f"noteId: {_yaml(identity.note_id)}", "---", ""]
    if notice:
        lines += [notice, ""]
    if extraction:
        return "\n".join(lines) + "\n" + body
    if daily_stem:
        lines += [f"本人のDaily：[[{daily_stem}]]", ""]
    done = [item.line() for item in items[:MAX_ITEMS]]
    if len(items) > MAX_ITEMS:
        done.append(f"- ほか {len(items) - MAX_ITEMS}件（数え上げのJSONにある）")
    bodies = {"今日やったこと": done, "うまくいかなかったこと": _trouble_lines(
            items, summary, actions=config.vault.actions.dir is not None)}
    for section in SECTIONS:
        lines += [f"## {section}", ""]
        if bodies.get(section):
            lines += [*bodies[section], ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def _frontmatter_value(text: str, key: str) -> str | None:
    match = re.match(r"\A---\r?\n(.*?)\r?\n---", text, re.DOTALL)
    if not match:
        return None
    found = re.search(rf"^{re.escape(key)}:\s*(.*)$", match.group(1), re.MULTILINE)
    return found.group(1).strip().strip("'\"") if found else None


def append_text(existing: bytes, additions: list[str], when: datetime) -> bytes:
    """Append the new conversation lines to the existing note.

    Only the `updated` line of the Frontmatter changes; the BOM and the line breaks stay as they were.
    """
    bom = existing.startswith(codecs.BOM_UTF8)
    text = existing.decode("utf-8-sig", errors="strict")
    newline = "\r\n" if "\r\n" in text else "\n"
    block = ["", f"## 追加（{when:%Y-%m-%d %H:%M}）", "", *additions]
    result = text.rstrip("\r\n") + newline + newline.join(block) + newline
    head = re.match(r"\A---\r?\n.*?\r?\n---", result, re.DOTALL)
    if head and UPDATED_LINE.search(head.group(0)):
        replaced = UPDATED_LINE.sub(f"updated: {_yaml(when.isoformat(timespec='seconds'))}", head.group(0), count=1)
        result = replaced + result[head.end():]
    return (codecs.BOM_UTF8 if bom else b"") + result.encode("utf-8")


@dataclass
class NotePlan:
    action: str  # create, rebuild, append, unchanged, kept, deferred
    content: bytes | None
    seen: bytes | None  # what the note held when planned; None when it did not exist
    identity: NoteIdentity | None = None
    reason: str = ""


def plan_note(path: Path, day: str, record: dict[str, Any] | None, render: Callable[[NoteIdentity], str],
              items: list[DiaryItem], now: datetime, *, incomplete: str = "",
              additions: Callable[[list[DiaryItem], int], list[str]] | None = None) -> NotePlan:
    """What to do with the diary note of one date (design 5.5).

    `incomplete` names the conversations or locations this run could not read; a note is then not
    rebuilt, since the rebuilt note could lose what the earlier one listed.
    """
    stamp = now.isoformat(timespec="seconds")
    existing = _read(path)
    if record and record.get("date", day) != day:
        return NotePlan("kept", None, existing, reason=f"this command wrote the note for {record['date']}; "
                                                       "not replaced")
    if existing is None:
        if record:
            return NotePlan("kept", None, None, reason="deleted or moved by the person; not written again")
        identity = NoteIdentity(str(uuid4()), stamp, stamp)
        return NotePlan("create", render(identity).encode("utf-8"), None, identity)
    if record and record.get("mode") == "built" and record.get("sha256") == _sha256(existing):
        kept = NoteIdentity(record["noteId"], record["created"], record["updated"])
        if incomplete and additions:
            return NotePlan("deferred", None, existing, reason=f"not rebuilt while {incomplete}")
        content = render(kept).encode("utf-8")
        if content == existing:
            return NotePlan("unchanged", None, existing, kept)
        if incomplete:
            return NotePlan("deferred", None, existing, reason=f"not rebuilt while {incomplete}")
        # Still exactly what this command wrote, so nobody is writing it now: no wait.
        identity = NoteIdentity(kept.note_id, kept.created, stamp)
        return NotePlan("rebuild", render(identity).encode("utf-8"), existing, identity)
    try:
        existing_text = existing.decode("utf-8-sig")
    except UnicodeDecodeError:
        return NotePlan("kept", None, existing, reason="the note is not UTF-8; left as it is")
    # Strip the section only from the accounting copy. Append to the untouched original bytes.
    original = existing_text.replace("\r\n", "\n")
    original = re.sub(rf"^{re.escape(HEADING)}[ \t]*$.*?(?=^#{{1,2}}[ \t]+|\Z)", "", original,
                      flags=re.MULTILINE | re.DOTALL)
    original = without_archive_notice(original)
    known_text = original.casefold()
    # A themed diary may only cite a few representative sessions. Its coverage survives a human edit.
    covered = set((record or {}).get("coveredSessions", []))
    new = [i for i in items if i.session_id.casefold() not in known_text and i.session_id not in covered]
    if not new:
        return NotePlan("kept", None, existing, reason="changed by the person; no conversation to add")
    modified = datetime.fromtimestamp(path.stat().st_mtime, now.tzinfo)
    if now - modified < timedelta(minutes=QUIET_MINUTES):
        return NotePlan("deferred", None, existing, reason=f"changed in the last {QUIET_MINUTES} minutes")
    existing_body = re.sub(r"\A---\n.*?\n---\n", "", original, count=1, flags=re.DOTALL)
    header = f"\n\n## 追加（{now:%Y-%m-%d %H:%M}）\n\n"
    used = len(existing_body.rstrip("\r\n") + header)
    lines = additions(new, used) if additions else [i.line() for i in new]
    if not lines:
        return NotePlan("deferred", None, existing, reason="no complete addition fits the diary length limit")
    appended = append_text(existing, lines, now)
    text = appended.decode("utf-8-sig")
    identity = NoteIdentity(_frontmatter_value(text, "noteId") or "", _frontmatter_value(text, "created") or "",
                            stamp)
    return NotePlan("append", appended, existing, identity,
                    reason="changed by the person or not written by this command; conversations appended")


def _read(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


class NoteState:
    """What this command last wrote to each diary note: decides between rebuilding and appending."""

    def __init__(self, path: Path, *, strict: bool = False) -> None:
        self.path = path
        try:
            value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, ValueError) as exc:
            if strict:
                raise PipelineError(f"unreadable note ownership state: {path}") from exc
            value = {}
        notes = value.get("notes") if isinstance(value, dict) else None
        if strict and path.exists() and not isinstance(notes, dict):
            raise PipelineError(f"invalid note ownership state: {path}")
        self.notes: dict[str, dict[str, Any]] = notes if isinstance(notes, dict) else {}

    def save(self) -> None:
        atomic_write_json(self.path, {"schemaVersion": STATE_SCHEMA_VERSION, "notes": self.notes})


def _target(config: AppConfig, day: date, *, agent: str | None = None) -> tuple[Path, str]:
    vault_root = config.vault.root
    assert vault_root is not None
    relative = config.vault.ai_dailies.relative_path(day, agent=agent)
    path = vault_root.joinpath(*relative.split("/"))
    if not path.resolve().is_relative_to(vault_root.resolve()):
        raise PipelineError(f"vault.ai_dailies leaves vault.root: {path}")
    return path, relative


def _ordered_apps(apps: list[str]) -> list[str]:
    order = {app: index for index, app in enumerate(APP_NAMES)}
    return sorted(dict.fromkeys(apps), key=lambda app: (order.get(app, len(order)), app))


def _resolve_requested_agents(config: AppConfig, agents: list[str] | None) -> list[str] | None:
    if not agents:
        return None
    if not config.vault.ai_dailies.per_agent:
        raise PipelineError("--agent requires {agent} in vault.ai_dailies.dir or vault.ai_dailies.filename")
    normalized = [value.strip().lower() for value in agents]
    unknown = [value for value in normalized if value not in CHAT_APPS]
    if unknown:
        known = ", ".join(CHAT_APPS)
        raise PipelineError(f"unknown or unsupported --agent value(s): {', '.join(unknown)} (expected {known})")
    return _ordered_apps(normalized)


def _daily_stem(config: AppConfig, day: date) -> str | None:
    vault_root = config.vault.root
    assert vault_root is not None
    relative = config.vault.dailies.relative_path(day)
    return _stem(relative) if vault_root.joinpath(*relative.split("/")).is_file() else None


def _dates(end: date | None, days: int, now: datetime, dry_run: bool) -> list[date]:
    today = now.date()
    last = end or today - timedelta(days=1)
    if last > today:
        raise PipelineError(f"--date {last.isoformat()} is in the future")
    if last >= today and not dry_run:
        raise PipelineError(f"{last.isoformat()} is not over yet; write it tomorrow, or look with --dry-run")
    return [last - timedelta(days=offset) for offset in range(days - 1, -1, -1)]


def build_ai_dailies(config: AppConfig, *, dry_run: bool, end: date | None = None, days: int = 1,
                  now: datetime | None = None, no_ai: bool = False, no_cache: bool = False,
                  agents: list[str] | None = None) -> dict[str, Any]:
    if config.vault.root is None:
        raise PipelineError("vault.root is not configured; ai-dailies build writes to vault.ai_dailies")
    if not 1 <= days <= 366:
        raise PipelineError("--days must be between 1 and 366")
    requested_agents = _resolve_requested_agents(config, agents)
    zone = timezone(timedelta(minutes=config.utc_offset_minutes))
    current = (now or datetime.now(zone)).astimezone(zone)
    dates = _dates(end, days, current, dry_run)
    paths = PathText(config.path_aliases)
    settings = config.processes.ai_dailies
    use_ai = settings.use_ai and not no_ai
    cache = config.cache_root / "ai-dailies" if use_ai and settings.cache and not no_cache else None
    extra = (("the diary cache (cache_root/ai-dailies)", cache),) if cache else ()
    check_process_roots(config, paths, extra=extra)
    if config.vault.ai_dailies.per_agent:
        selected_apps = requested_agents or list(CHAT_APPS)
        target_pairs = [_target(config, day, agent=APP_NAMES[app]) for day in dates for app in selected_apps]
        other_apps = [app for app in CHAT_APPS if app not in selected_apps]
        vault_root = config.vault.root
        assert vault_root is not None
        other_resolved = {
            str(
                vault_root.joinpath(
                    *config.vault.ai_dailies.relative_path(day, agent=APP_NAMES[app]).split("/")
                ).resolve()
            ).casefold()
            for day in dates
            for app in other_apps
        }
    else:
        target_pairs = [_target(config, day) for day in dates]
        other_resolved = set()
    state_root = config.processes.state_root / "ai-dailies"
    for source in config.memory_sources.values():
        # An existing child of a work root can itself be a junction. Resolve the actual
        # destinations as well, before creating the lock or scanning conversations.
        data = config.processes.data_root / "ai-dailies"
        protect_memory(source, [state_root, data / "memory", data / "metrics",
                                *(target for target, _ in target_pairs)], paths)
    relative_targets = [relative.casefold() for _, relative in target_pairs]
    resolved_targets = [str(target_path.resolve()).casefold() for target_path, _ in target_pairs]
    if (len(set(relative_targets)) != len(relative_targets)
            or len(set(resolved_targets)) != len(resolved_targets)
            or set(resolved_targets).intersection(other_resolved)):
        raise PipelineError("vault.ai_dailies names the same note path for two dates or agents")
    with ExitStack() as resources:
        lock = exclusive_lock(state_root / ".lock", f"another ai-dailies build is running: {state_root}",
                              create_parent=True)
        resources.enter_context(lock)
        history = None
        if config.memory_sources:
            observed = current if now is not None else datetime.now(zone)
            history = MemoryHistory(config, observed, dates, paths)
        return _build(config, dates, current, paths, dry_run=dry_run, use_ai=use_ai, cache=cache,
                      resources=resources, requested_agents=requested_agents, history=history)


def _build(config: AppConfig, dates: list[date], now: datetime, paths: PathText, *, dry_run: bool,
           use_ai: bool, cache: Path | None, resources: ExitStack,
           requested_agents: list[str] | None = None, history: MemoryHistory | None = None) -> dict[str, Any]:
    actions, action_issues, _without_status, index = load_link_actions(config, paths)
    context = digest_context(config, paths)
    source_apps = {name: src.app for name, src in config.chat_sources.items()}
    loaded = load_conversations(config, context, files_since(config, dates[0]))
    wanted = {day.isoformat() for day in dates}
    selected = [c for c in loaded.conversations.values() if wanted.intersection(activity_dates(c, context))]
    window_start = datetime.combine(dates[0], datetime.min.time(), now.tzinfo)
    # Past dates: clue D takes the Actions as they were on the conversation's dates, not as they are now.
    links = link_conversations(actions, index, selected, window_start, paths, context.vault_root,
                               dates_of=lambda conversation: activity_dates(conversation, context))
    run_id = now.strftime("%Y%m%dT%H%M%S%z") + "-" + uuid4().hex[:6]
    state_root = config.processes.state_root / "ai-dailies"
    run_root = state_root / run_id
    note_state = NoteState(state_root / "notes.json")
    incomplete = (
        "; ".join(filter(None, (incomplete_inputs(loaded, app=a, source_apps=source_apps) for a in requested_agents)))
        if requested_agents is not None else incomplete_inputs(loaded)
    )
    warnings = archive_warnings(loaded.sources, loaded.skipped)
    changes: dict[date, list[dict[str, Any]]] = {}
    memory_deferred = None
    if history:
        # A gap or a retry may need older Claude transcripts. Keep their failures, duplicate
        # selection and subagent grouping out of the diary's normal input window.
        evidence = loaded
        claude = {k: s for k, s in config.chat_sources.items() if s.enabled and s.app == "claude-code"}
        if claude and history.start < dates[0] and any(s.app == "claude-code" for s in history.sources.values()):
            evidence = load_conversations(config.model_copy(update={"chat_sources": claude}),
                                          context, files_since(config, history.start))
            # An archive can become unreadable between the two scans.
            warnings = list(dict.fromkeys([*warnings, *archive_warnings(evidence.sources, evidence.skipped)]))
        reason = incomplete_inputs(evidence, app="claude-code", source_apps=source_apps)
        changes = history.collect(
            evidence.conversations.values(), context, run_root if dry_run else None,
            claude_incomplete=bool(reason),
        )
        if history.deferred_dates:
            memory_deferred = {
                "app": "claude-code", "dates": history.deferred_dates, "reason": reason,
                "unreadableFiles": [item for item in evidence.unreadable if item["source"] in claude],
            }
    results: list[dict[str, Any]] = []
    profile = DailyProfile.load(config.processes.ai_dailies.language) if use_ai else None
    runners: dict[str, tuple[InferenceConfig, ApiClient | None]] = {}

    def runner_for(app: str | None) -> tuple[InferenceConfig, ApiClient | None] | None:
        if not use_ai:
            return None
        ai_settings = config.processes.ai_dailies
        mapped = ai_settings.agent_profiles.get(app) if app else None
        name = mapped or ai_settings.genai_profile or config.generation.genai_profile
        if name not in runners:
            selected_profile = config.generation.model_copy(update={"genai_profile": name})
            inf = config.model_copy(update={"generation": selected_profile}).inference_config()
            client: ApiClient | None = None
            if inf.inference_options.get("limits"):
                client = ApiClient(inf, schema_name="ai_daily")
                resources.callback(client.close)
            runners[name] = (inf, client)
        return runners[name]

    records: list[dict[str, Any]] = []
    per_agent = config.vault.ai_dailies.per_agent
    if per_agent:
        if requested_agents is not None:
            active_apps: list[str | None] = list(requested_agents)
        else:
            configured = [src.app for src in config.chat_sources.values() if src.enabled]
            observed = [str(c.session["sessionRef"]["app"]) for c in selected]
            recorded = [
                str(rec["app"]) for rec in note_state.notes.values()
                if isinstance(rec.get("app"), str) and rec.get("date") in wanted
            ]
            active_apps = list(_ordered_apps([*configured, *observed, *recorded]))
    else:
        active_apps = [None]

    previous_by_app: dict[str | None, str] = {}
    if use_ai and dates:
        for app in active_apps:
            agent_name = APP_NAMES.get(app, app) if app else None
            seed, _ = _target(config, dates[0] - timedelta(days=1), agent=agent_name)
            previous_by_app[app] = (_read(seed) or b"").decode("utf-8-sig", errors="replace")

    for day in dates:
        all_items, all_idle = diary_items(selected, day, links, context)
        if per_agent:
            # Assign subcalls attached to an interactive parent to that parent's agent;
            # orphan non-interactive sessions remain with their own agent.
            grouped_by_app: dict[str, list[DiaryItem]] = {}
            for group in work_groups(all_items):
                if _interactive(group[0]):
                    grouped_by_app.setdefault(group[0].app, []).extend(group)
                else:
                    for member in group:
                        grouped_by_app.setdefault(member.app, []).append(member)
            for members in grouped_by_app.values():
                members.sort(key=lambda item: (item.day["firstLocalTime"] or "", item.session_id))
        for app in active_apps:
            agent_name = APP_NAMES.get(app, app) if app else None
            path, relative = _target(config, day, agent=agent_name)
            if app is not None:
                items = grouped_by_app.get(app, [])
                idle = [ref for ref in all_idle if str(ref.get("app")) == app]
                contributing = {app}
                if app != "codex":
                    # Non-Codex diaries can fold codex_exec subcalls; missing Codex inputs must defer rebuilds.
                    contributing.add("codex")
                recorded_apps = note_state.notes.get(relative, {}).get("apps")
                if isinstance(recorded_apps, list):
                    contributing.update(str(value) for value in recorded_apps if isinstance(value, str))
                agent_incomplete = "; ".join(
                    dict.fromkeys(
                        reason for dep in sorted(contributing)
                        if (reason := incomplete_inputs(loaded, app=dep, source_apps=source_apps))
                    )
                )
            else:
                items, idle = all_items, all_idle
                agent_incomplete = incomplete
            if not items:
                empty: dict[str, Any] = {"date": day.isoformat(), "note": "no-conversations", "conversations": 0,
                                         "withoutAiWork": len(idle)}
                if app is not None and agent_name is not None:
                    empty.update(app=app, agent=agent_name)
                if agent_incomplete:
                    empty.update(note="deferred", reason=f"inputs incomplete: {agent_incomplete}")
                    if path.is_file():
                        empty.update(notePath=str(path), vaultPath=relative)
                elif relative in note_state.notes and path.is_file():
                    # An earlier version wrote a note for conversations that no longer count; notes are
                    # never deleted, so the person decides.
                    empty.update(note="stale", notePath=str(path), vaultPath=relative,
                                 reason="no conversation with AI work counts for this date any more; "
                                        "the note written earlier is left as it is")
                results.append(empty)
                previous_by_app[app] = (_read(path) or b"").decode("utf-8-sig", errors="replace") if use_ai else ""
                continue
            pair = runner_for(app)
            generation = (DailyGeneration(pair[0], run_root, cache, day, profile, config.processes.ai_dailies, pair[1],
                                          agent_slug=app)
                          if pair and profile else None)
            result, prev = _build_day(config, day, items, now, note_state, run_root, dry_run=dry_run,
                                      incomplete=agent_incomplete, idle=idle, context=context, actions=actions,
                                      previous=previous_by_app.get(app, ""), generation=generation,
                                      agent_app=app, agent_name=agent_name,
                                      memory=memory_section(changes.get(day, []), app),
                                      notice=archive_notice(
                                          unreadable_archives(loaded.sources, loaded.skipped, app)))
            previous_by_app[app] = prev
            if generation:
                result.update(generation.stats())
                records.extend(generation.records)
            results.append(result)
    counts: dict[str, int] = {}
    for item in results:
        counts[item["note"]] = counts.get(item["note"], 0) + 1
    complete = memory_deferred is None and not any(
        item["note"] in {"error", "deferred"} or item.get("omittedAdditions") for item in results
    )
    stats = {k: sum(item.get(k, 0) for item in results) for k in ("modelCalls", "cacheHits", *COUNTS)}
    report = {
        "schemaVersion": REPORT_SCHEMA_VERSION, "runId": run_id, "dryRun": dry_run,
        "dates": [day.isoformat() for day in dates], "complete": complete,
        "generativeAiUsed": bool(stats["modelCalls"] or stats["cacheHits"]), **stats, "usage": usage_totals(records),
        "vaultWritten": not dry_run and any(
            item["note"] in {"created", "rebuilt", "appended"} for item in results),
        "notes": counts, "days": results, "sources": loaded.sources, "skippedSources": loaded.skipped,
        "warnings": warnings,
        "digests": dict(loaded.digest_status),
        "readFrom": {location: loaded.read_from.get(location, 0) for location in ("app", "archive")},
        "unreadableFiles": loaded.unreadable, "incompleteInputs": incomplete,
        **({"memoryDeferred": memory_deferred} if memory_deferred else {}),
        "orphanSubagents": loaded.orphan_subagents, "actionCount": len(actions), "actionIssues": action_issues,
    }
    atomic_write_json(run_root / "report.json", report)
    atomic_write_json(state_root / "last-run.json", {"runId": run_id, "reportPath": str(run_root / "report.json")})
    return {**report, "ok": True, "reportPath": str(run_root / "report.json")}


def incomplete_inputs(
    loaded: ConversationLoad, *, app: str | None = None, source_apps: Mapping[str, str] | None = None,
) -> str:
    """What this run could not read; empty when every configured location and file was read."""
    reasons = []
    apps = source_apps or {}
    unreadable = (
        [item for item in loaded.unreadable if apps.get(item.get("source", "")) == app]
        if app is not None else loaded.unreadable
    )
    if unreadable:
        reasons.append(f"{len(unreadable)} conversation files could not be read")
    skipped = [
        item["source"] for item in loaded.skipped
        if item.get("reason") != "disabled" and (app is None or apps.get(item.get("source", "")) == app)
    ]
    if skipped:
        reasons.append("chat sources could not be read: " + ", ".join(skipped))
    partial = [
        source["name"] for source in loaded.sources
        if source.get("notes") and (app is None or source.get("app") == app)
    ]
    if partial:
        reasons.append("a location of these chat sources could not be read: " + ", ".join(partial))
    return "; ".join(reasons)


def _prior_corrections(
    metrics_path: Path, items: list[DiaryItem], day: date, context: DigestContext,
) -> tuple[dict[str, bool], dict[str, str], dict[str, tuple[str, str, str]], set[tuple[str, str, str]]]:
    """Load saved correction judgments for still-present day evidence and flag hash-changed sessions."""
    day_iso = day.isoformat()
    eid_to_key: dict[str, tuple[str, str, str]] = {}
    prefix_to_key: dict[str, tuple[str, str, str]] = {}
    for item in items:
        session = item.conversation.session
        only_day = len(activity_dates(item.conversation, context)) == 1
        for rec in session["userRequests"]:
            local = context.local(rec.get("timestamp") or "")
            on_day = local.date().isoformat() == day_iso if local else only_day
            if on_day and not rec.get("slashCommand"):
                eid = rec["evidenceId"]
                eid_to_key[eid] = item.conversation.key
                prefix_to_key[eid.partition("@")[0]] = item.conversation.key
    prior_checks: dict[str, bool] = {}
    prior_verdicts: dict[str, str] = {}
    stale_sessions: set[tuple[str, str, str]] = set()
    if metrics_path.is_file():
        try:
            saved = json.loads(metrics_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            saved = None
        if isinstance(saved, dict):
            raw_checks = saved.get("correctionChecks")
            if isinstance(raw_checks, dict):
                for k, v in raw_checks.items():
                    if not (isinstance(k, str) and isinstance(v, bool)):
                        continue
                    if k in eid_to_key:
                        prior_checks[k] = v
                    elif (key := prefix_to_key.get(k.partition("@")[0])) is not None:
                        stale_sessions.add(key)
            raw_verdicts = saved.get("correctionVerdicts")
            if isinstance(raw_verdicts, dict):
                prior_verdicts = {
                    k: v for k, v in raw_verdicts.items()
                    if isinstance(k, str) and isinstance(v, str) and k in eid_to_key
                }
    return prior_checks, prior_verdicts, eid_to_key, stale_sessions


def _build_day(config: AppConfig, day: date, items: list[DiaryItem], now: datetime, note_state: NoteState,
               run_root: Path, *, dry_run: bool, incomplete: str = "",
               idle: list[dict[str, Any]], context: DigestContext, actions: list[ActionNote],
               previous: str, generation: DailyGeneration | None,
               agent_app: str | None = None, agent_name: str | None = None,
               memory: str = "", notice: str = "") -> tuple[dict[str, Any], str]:
    summary = totals([{"day": item.day, "start": item.start} for item in items])
    path, relative = _target(config, day, agent=agent_name)
    daily_stem = _daily_stem(config, day)

    settings = config.processes.ai_dailies
    extractions: dict[tuple[str, tuple[tuple[str, str, str], ...]], Extraction] = {}
    appended_sessions: set[str] = set()
    omitted_additions = 0

    def extract(selected: list[DiaryItem], scope: str) -> Extraction:
        assert generation is not None
        key = (scope, tuple(i.conversation.key for i in selected))
        if key not in extractions:
            linked = {link["action"] for i in selected for link in (i.row or {}).get("links", [])}
            reference = diary_context(previous, dream_headings(config.vault, day),
                                      [a for a in actions if a.relative_path in linked], settings.max_context_chars,
                                      as_of=day)
            counts = totals([{"day": i.day, "start": i.start} for i in selected])
            limit = generation.profile.payload_limit(settings)
            request = prepare_input(day, selected, context, reference, counts, limit,
                                    scope=scope, prompt_chars=len(generation.profile.prompt("")), day_items=items,
                                    agent=agent_name)
            extractions[key] = generation.generate(request, scope)
        return extractions[key]

    def render(identity: NoteIdentity) -> str:
        seen = _read(path)
        shown = notice
        if seen is not None:
            # While inputs are incomplete an existing note is only compared: keep the notice it has, so that
            # a changed set of unreadable archives is not a difference. A complete run drops it.
            shown = written_archive_notice(seen.decode("utf-8-sig", errors="replace")) if incomplete else ""
        return render_note(config, day, items, summary, daily_stem, identity,
                           extract(items, "day") if generation else None, agent=agent_name, notice=shown) + memory

    def additions(new: list[DiaryItem], used: int) -> list[str]:
        nonlocal omitted_additions
        appended_sessions.clear()
        omitted_additions = 0
        if used >= settings.max_output_chars:
            return []
        entries = extract(new, "addition").sections[SECTIONS[0]]
        if not entries:
            raise DailyContractError("addition needs a cited work theme")
        lines = []
        cited_ids: set[str] = set()
        for entry in entries[:6]:
            line = item_line(entry)
            if used + len(line) + 1 <= settings.max_output_chars:
                lines.append(line)
                used += len(line) + 1
                for eid in entry["evidenceIds"]:
                    parts = eid.split("/", 2)
                    if len(parts) == 3:
                        cited_ids.add(parts[2].split("@", 1)[0].casefold())
            else:
                omitted_additions += 1
        new_by_id = {item.session_id.casefold(): item.session_id for item in new}
        appended_sessions.update(new_by_id[sid] for sid in cited_ids if sid in new_by_id)
        for group in work_groups(items):
            group_ids = {member.session_id.casefold() for member in group}
            if group_ids & cited_ids:
                appended_sessions.update(new_by_id[sid] for sid in group_ids if sid in new_by_id)
        return lines

    def plan() -> NotePlan:
        return plan_note(path, day.isoformat(), note_state.notes.get(relative), render, items, now,
                         incomplete=incomplete, additions=additions if generation else None)

    candidates = {eid for i in items for eid in i.day["correctionCandidates"]}
    metrics_filename = f"{day.isoformat()}-{agent_app}.json" if agent_app else f"{day.isoformat()}.json"
    persisted_metrics = config.processes.data_root / "ai-dailies" / "metrics" / f"{day:%Y}" / metrics_filename
    prior_checks, prior_verdicts, eid_to_key, stale_sessions = (
        _prior_corrections(persisted_metrics, items, day, context) if generation else ({}, {}, {}, set())
    )
    try:
        planned = plan()
        if generation and not incomplete:
            evaluated = {key for _, keys in extractions for key in keys}
            preserved = {k for k in prior_checks if eid_to_key[k] not in evaluated}
            checked = {eid for extraction in extractions.values() for eid in extraction.checks} | preserved
            if (candidates - checked) or (stale_sessions - evaluated):
                extract(items, "day")
        if not dry_run:
            planned = _write(path, planned, plan)
    except DailyContractError as exc:
        planned = NotePlan("error", None, _read(path), reason=str(exc))
    result: dict[str, Any] = {"date": day.isoformat(), "conversations": len(items), "notePath": str(path),
                              "vaultPath": relative, "withoutAiWork": len(idle or [])}
    if agent_app is not None and agent_name is not None:
        result.update(app=agent_app, agent=agent_name)
    metrics_value: dict[str, Any] = {
        "schemaVersion": METRICS_SCHEMA_VERSION, "date": day.isoformat(), "application": __version__,
        "generatedAt": now.isoformat(timespec="seconds"), "note": relative, "incompleteInputs": incomplete,
        "totals": summary, "conversations": [redact_value(item.record()) for item in items],
        # Conversations with only slash commands or lines the application wrote that day.
        "withoutAiWork": idle or [],
    }
    if agent_app is not None and agent_name is not None:
        metrics_value.update(app=agent_app, agent=agent_name)
    if generation:
        evaluated = {key for _, keys in extractions for key in keys}
        checks = {k: v for k, v in prior_checks.items() if eid_to_key[k] not in evaluated}
        verdicts = {k: v for k, v in prior_verdicts.items() if eid_to_key[k] not in evaluated}
        for extraction in extractions.values():
            checks.update(extraction.checks)
            verdicts.update(extraction.audit["correctionVerdicts"])
        metrics_value["correctionChecks"] = checks
        metrics_value["correctionVerdicts"] = verdicts
        result["extractions"] = [{"scope": scope, **e.audit} for (scope, _), e in extractions.items()]
        summary["confirmedCorrections"] = sum(checks.values())
        summary["uncheckedCorrectionCandidates"] = len(candidates - checks.keys())
    if dry_run:
        if planned.content is not None:
            preview = run_root.joinpath("notes", *relative.split("/"))
            atomic_write_bytes(preview, planned.content)
            result["previewPath"] = str(preview)
        metrics = run_root / "metrics" / metrics_filename
        atomic_write_json(metrics, metrics_value)
    else:
        if planned.action in {"create", "rebuild", "append"} and planned.content is not None and planned.identity:
            covered = (set(note_state.notes.get(relative, {}).get("coveredSessions", []))
                       if planned.action == "append" else set())
            if generation:
                covered.update(appended_sessions if planned.action == "append"
                               else (item.session_id for item in items))
            state_record: dict[str, Any] = {
                "date": day.isoformat(), "mode": "built" if planned.action in {"create", "rebuild"} else "appended",
                "sha256": _sha256(planned.content), "noteId": planned.identity.note_id,
                "created": planned.identity.created, "updated": planned.identity.updated,
                "coveredSessions": sorted(covered), "sessions": [item.session_id for item in items],
                "writtenAt": now.isoformat(timespec="seconds"),
            }
            if agent_app is not None and agent_name is not None:
                state_record.update(app=agent_app, agent=agent_name, apps=sorted({item.app for item in items}))
            note_state.notes[relative] = state_record
            note_state.save()
        elif generation and planned.action == "unchanged":
            record = note_state.notes[relative]
            sessions = sorted({item.session_id for item in items})
            if sessions != record.get("coveredSessions"):
                record["coveredSessions"] = sessions
                note_state.save()
        metrics = persisted_metrics
        if planned.action == "error":
            if metrics.is_file():
                result["metricsKept"] = f"not replaced after error: {planned.reason}"
            metrics = run_root / "metrics" / metrics_filename
            atomic_write_json(metrics, metrics_value)
        elif incomplete and metrics.is_file():
            result["metricsKept"] = f"not replaced while {incomplete}"
        else:
            atomic_write_json(metrics, metrics_value)
    result["metricsPath"] = str(metrics)
    written = {"create": "created", "rebuild": "rebuilt", "append": "appended"}
    if planned.action in written:
        result["note"] = f"would-{planned.action}" if dry_run else written[planned.action]
    else:
        result["note"] = planned.action
    if planned.reason:
        result["reason"] = planned.reason
    if planned.action == "append" and omitted_additions:
        result["omittedAdditions"] = omitted_additions
        note_reason = f"{omitted_additions} additional themes did not fit max_output_chars"
        result["reason"] = f"{result['reason']}; {note_reason}" if result.get("reason") else note_reason
    content = planned.content or planned.seen or b""
    return result, content.decode("utf-8-sig", errors="replace") if generation else ""


def _replace_if_unchanged(path: Path, content: bytes, seen: bytes | None) -> str:
    """Put `content` at `path` only while the note still holds `seen` (None: it does not exist).

    `written`, `changed` (the note is not what was planned on) or `busy` (another program holds it
    open on Windows). The note is compared right before the replacement, and a busy note is not
    retried: a retry after a delay could replace what the person saved meanwhile.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".tmp-{uuid4().hex[:12]}"
    try:
        temporary.write_bytes(content)
        if seen is None:
            try:
                os.link(temporary, path)  # Creates the note; never replaces one made meanwhile.
            except FileExistsError:
                return "changed"
            except OSError:  # A file system without hard links.
                try:
                    with path.open("xb") as handle:
                        handle.write(content)
                except FileExistsError:
                    return "changed"
            return "written"
        if _read(path) != seen:
            return "changed"
        try:
            os.replace(temporary, path)
        except PermissionError:
            return "busy"
        return "written"
    finally:
        temporary.unlink(missing_ok=True)


def _write(path: Path, plan: NotePlan, replan: Callable[[], NotePlan]) -> NotePlan:
    """Write a planned note after reading it again (design 4.8 5); plan once more when it changed."""
    for attempt in range(2):
        if plan.content is None:
            return plan
        outcome = _replace_if_unchanged(path, plan.content, plan.seen)
        if outcome == "written":
            return plan
        if outcome == "busy":
            return NotePlan("deferred", None, _read(path), reason="the note is open in another program")
        if attempt == 0:
            plan = replan()
    return NotePlan("deferred", None, _read(path), reason="the note changed while this run wrote it")
