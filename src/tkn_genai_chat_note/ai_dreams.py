"""Build weekly reflections in chronological order, with protected notes and independently maintained memories."""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .action_links import check_process_roots, load_link_actions
from .action_notes import ActionNote
from .ai_dailies import PLAIN, NoteIdentity, NoteState, _read, _replace_if_unchanged, _sha256, _yaml
from .ai_daily_generation import DailyProfile
from .ai_daily_render import _plain
from .ai_daily_text import redact, redact_value
from .ai_dream_evidence import WeekEvidence
from .ai_dream_generation import DreamContractError, Generation, drilldown_room
from .ai_dream_history import adoption, baton, change_summary
from .ai_dream_input import (
    Row,
    _dated_filename,
    catalog,
    contained,
    days,
    differences,
    discover,
    display_path,
    metrics,
    signals,
    week_name,
)
from .ai_dream_inventory import CATEGORIES, organize
from .ai_memories import MemoryPlan
from .api_inference import ApiClient
from .config import AppConfig
from .generation_usage import usage_totals
from .locks import exclusive_lock
from .note_paths import calendar_files, check_files, check_outputs, preview_path, safe_target
from .path_text import PathText
from .process_settings import MEMORY_STAGING, AiDreamsLocation, _has_field
from .runtime import PipelineError, atomic_write_bytes, atomic_write_json

LOGGER = logging.getLogger(__name__)
SECTIONS = {
    "frictions": "繰り返したつまずきとその原因",
    "userInsights": "本人について分かったこと（推測）",
    "candidates": "記憶に置いたこと",
}
# File names shared by many folders: the folder says which document is meant.
_COMMON_FILE = re.compile(r"(?:SKILL|README|AGENTS|CLAUDE|CHANGELOG)\.md(?![A-Za-z0-9_-]|\.\w)", re.IGNORECASE)


def _weeks(week: str | None, weeks: int, today: date, dry: bool) -> list[date]:
    if not 1 <= weeks <= 53:
        raise PipelineError("--weeks must be between 1 and 53")
    current = today - timedelta(days=today.weekday())
    last = current - timedelta(weeks=1)
    if week is not None:
        m = re.fullmatch(r"(\d{4})-W(\d{2})", week)
        if not m:
            raise PipelineError("--week must be YYYY-Www")
        try:
            last = date.fromisocalendar(int(m[1]), int(m[2]), 1)
        except ValueError as exc:
            raise PipelineError(f"invalid ISO week: {week}") from exc
    if last > current or last == current and not dry:
        raise PipelineError("future weeks cannot be built; the current week requires --dry-run")
    return [last - timedelta(weeks=i) for i in reversed(range(weeks))]


def statistic(notes: list[Row], t: Row, delta: Row, *, actions: bool = True) -> str:
    counts = Counter(n["agent"] for n in notes)
    agents = "・".join(f"{agent} {counts[agent]}" for agent in sorted(counts))
    work = t["startedWithWork"]
    line = (
        f"- 統計：対象日記 {len(notes)}件（{agents}）／資料探し {t['lookups']}回（前週比 {delta['lookups']:+d}）"
        f"・読込失敗 {t['readFailures']}件・再検索 {t['repeatedSearches']}件・再読 {t['rereadFiles']}件"
        f"・広走査 {t['broadScans']}件・拒否 {t['rejections']}件・確定訂正 {t['confirmedCorrections']}件"
    )
    if actions:
        line += f"／Action事前読込 {t['readActionBeforeWork']}/{work}・記録 {t['recordedInNotes']}/{work}"
    return line


def _brief(item: Row, width: int) -> str:
    def flat(text: str) -> str:
        return " ".join(_plain(text).split())

    def shorten(text: str, size: int) -> str:
        line = flat(text)
        return line if len(line) <= size else line[: size - 1] + "…"

    text = shorten(item["description"], width)
    if width <= 32:
        text = text.removesuffix("。")
    target = item.get("destination")
    if not target:
        return text
    # Show the document or Skill before its section and folder.
    target_width = max(10, (width * 2 + 2) // 3)
    if width <= 32 or len(target) > target_width:
        # Backticks around a path would hide where it ends.
        cut = target.partition("「")[0].replace("`", "").strip()
        # A folder's trailing slash ends the path, whatever slashes the note after it holds.
        end = re.search(r"(?<=\S)/(?=[\s（(])", cut)
        if end:
            head, target = cut[: end.start()], cut[end.end() :]
        else:
            head, _, target = cut.rpartition("/")
        folder = head.rpartition("/")[2]
        common = _COMMON_FILE.match(target)
        named = f"{folder}/{target}"
        # The text after a folder's trailing slash names no document, and a bare README.md could be any.
        # A shared file name gets its folder only where the line has room and the name stays whole.
        # A slash after a space separates words and is no path.
        path = bool(folder.strip()) and not folder[-1].isspace()
        whole = common and (len(flat(named)) <= target_width or len(flat(f"{folder}/{common[0]}")) < target_width)
        if path and (end or not target or (width > 32 and whole)):
            target = named
        elif "Skill " in target:
            target = "Skill " + target.rsplit("Skill ", 1)[1]
    arrow = " → " if width > 32 else "→"
    return f"{text}{arrow}{shorten(target, target_width)}"


def body(record: Row) -> str:
    lines = []
    limit = record.get("citationLimit")
    uses = (
        Counter(link for section in SECTIONS for item in record[section] for link in item["diaries"])
        if limit
        else Counter()
    )
    for section, title in SECTIONS.items():
        lines.extend([f"## {title}", ""])
        if section == "candidates" and record.get("memoriesWritten"):
            # Group by all changes of the week: a count of unlisted ones under one action must be of that action.
            actions = {item["action"] for item in record["memoryChanges"]}
            changes = record["memoryChanges"][: record.get("memoryLines")]
            grouped = len(changes) > 2 and len(actions) == 1
            if grouped:
                lines.extend([changes[0]["action"], ""])
            for item in changes:
                prefix = "" if grouped else item["action"] + " "
                summary = _brief(item, record.get("brief", 60))
                lines.append(f"- {prefix}[[{item['link']}]] {summary}")
            if len(changes) < len(record["memoryChanges"]):
                lines.append(f"- ほか{len(record['memoryChanges']) - len(changes)}件")
            if record.get("inventoryEnabled"):
                lines.append(
                    "- 棚卸し " + "、".join(f"{k} {record['inventoryCounts'].get(k, 0)}件" for k in CATEGORIES)
                )
            elif not record["memoryChanges"]:
                lines.append("なし")
            lines.append("")
            continue
        if not record[section]:
            lines.append("なし")
        for e in record[section]:
            diaries = e["diaries"]
            raw_refs = [str(eid) for eid in (e.get("rawEvidenceIds") or []) if eid]
            if limit and len(diaries) > limit and not raw_refs:
                # Preserve sources unique to this observation before repeating
                # a link already available from several other paragraphs.
                keep = set(sorted(diaries, key=uses.__getitem__)[:limit])
                diaries = [d for d in diaries if d in keep]
            refs = [f"[[{stem}]]" for stem in diaries]
            refs.extend(raw_refs)
            if section == "frictions":
                pattern = e["pattern"] if "pattern" in e else e["text"]
                text = f"{_plain(pattern).rstrip('。')}：{e['cause']}"
                if "mechanism" in e:
                    text += f"。{_plain(e['mechanism'])}"
            elif section == "userInsights":
                text = (
                    f"{_plain(e['scope']).rstrip('。：')}：{_plain(e['inference'])}"
                    if "scope" in e
                    else _plain(e["text"])
                )
            else:
                text = f"{_plain(e['target'])} に {_plain(change_summary(e)).rstrip('。')}"
                if "expectedEffect" in e:
                    text += f"。効果：{_plain(e['expectedEffect'])}"
            lines.append(f"- {text}（{'、'.join(refs)}）")
        if section == "frictions":
            lines.append(record["statisticsLine"])
        lines.append("")
    return "\n".join(lines)


def fit(record: Row, limit: int) -> None:
    choices = {s: record[s] for s in SECTIONS}
    for s in SECTIONS:
        record[s] = []
    if record.get("memoriesWritten"):
        choices["candidates"] = []
        # Budget the first two observations per section together with every link.
        # Avoid spending the space on a third observation at the cost of broken sentences.
        for s, rows in choices.items():
            record[s] = rows[:2]
        for width, citations in (
            (40, None),
            (40, 2),
            (32, None),
            (32, 2),
            (32, 1),
            (24, 2),
            (24, 1),
            (16, 2),
            (16, 1),
            (12, 1),
        ):
            record["brief"] = width
            record["citationLimit"] = citations
            if len(body(record)) <= limit:
                break
        for s in choices:
            record[s] = []
        # A rebuild adds its changes to those the week already made. Before giving the week up,
        # list the memory notes that fit and count the others. The record keeps them all.
        if len(body(record)) > limit:
            low, high = 0, len(record["memoryChanges"]) - 1
            while low < high:
                record["memoryLines"] = middle = (low + high + 1) // 2
                if len(body(record)) <= limit:
                    low = middle
                else:
                    high = middle - 1
            record["memoryLines"] = low
    if len(body(record)) > limit:
        raise DreamContractError("max_output_chars cannot fit the fixed headings and statistics")
    for index in range(max(map(len, choices.values()), default=0)):
        for s, rows in choices.items():
            if index < len(rows):
                record[s].append(rows[index])
                if len(body(record)) > limit:
                    record[s].pop()
    if record.get("memoriesWritten"):
        for citations in (None, 2):
            previous = record["citationLimit"]
            record["citationLimit"] = citations
            if len(body(record)) <= limit:
                break
            record["citationLimit"] = previous
        for brief in range(record["brief"] + 1, 91):
            record["brief"] = brief
            if len(body(record)) > limit:
                record["brief"] -= 1
                break


def render(
    config: AppConfig, location: AiDreamsLocation, record: Row, notes: list[Row], title: str, identity: NoteIdentity
) -> bytes:
    review = config.notes.review_status
    fields = {
        "type": location.type,
        "schemaVersion": location.schema_version,
        "title": title,
        "description": record["description"],
        "aiDailies": [f"[[{d['link']}]]" for d in notes],
        "generator": f"tkn-genai-chat-note ({record['model']})",
        review.key: review.unreviewed,
        "created": identity.created,
        "updated": identity.updated,
        "noteId": identity.note_id,
    }
    header = []
    for key, value in redact_value(fields).items():
        if key == "aiDailies" and value:
            header.extend(["aiDailies:", *(f"  - {_yaml(link)}" for link in value)])
        elif key in ("type", review.key) and PLAIN.fullmatch(value):
            header.append(f"{key}: {value}")
        else:
            header.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    return ("\n".join(["---", *header, "---", "", body(record)])).encode()


def _record(root: Path, monday: date) -> Path:
    week = week_name(monday)
    return contained(root, f"records/{week[:4]}/{week}.json")


def _memory_history(path: Path) -> Row:
    """Keep only the last memory pass when regenerating the weekly narrative."""
    raw = _read(path)
    if raw is None:
        return {}
    previous = json.loads(raw)
    if not isinstance(previous, dict):
        raise DreamContractError("invalid weekly record")
    if not previous.get("memoriesWritten"):
        return {}
    fields = (
        "memoriesWritten",
        "memoryModel",
        "referenceLookup",
        "memoryChanges",
        "memoryOperations",
        "memoryInventory",
        "inventoryEnabled",
        "inventoryCounts",
        "inventorySignals",
    )
    return {k: previous[k] for k in fields if k in previous}


def _placed(path: Path, changes: list[Row], present: set[str]) -> list[Row]:
    """List what the week put into memory across its rebuilds.

    A rebuild finds the notes of the first run in place and adds none, so its own changes alone would
    drop them from the weekly note. Notes the person removed since are left out.
    """
    earlier = _memory_history(path).get("memoryChanges", [])
    merged = {c["link"]: c for c in earlier if isinstance(c, dict) and c.get("link") in present}
    for change in changes:
        first = merged.get(change["link"])
        # A note added this week is still an addition when the rebuild only refreshes it.
        if first and first.get("action") == "追加" and change["action"] == "更新":
            change = {**change, "action": "追加"}
        merged[change["link"]] = change
    return list(merged.values())


class WeeklyNotes(NoteState):
    """Recover the ownership hash and baton together after the Markdown replacement."""

    def __init__(self, config: AppConfig, state_root: Path, dry: bool, *, memories: bool) -> None:
        super().__init__(contained(state_root, "notes.json"), strict=True)
        self.config = config
        self.hashes = contained(state_root, "memory-ownership.json")
        self.overlay: dict[str, bytes] = {}
        self.removed: set[str] = set()
        self.data = contained(config.processes.data_root, "ai-dreams")
        self.intent = contained(state_root, "note-edit.json")
        if self.intent.is_file():
            intent = json.loads(self.intent.read_text(encoding="utf-8"))
            expected = _weekly_target(config, date.fromisoformat(intent["monday"]))
            if config.notes.key(expected) != intent["relative"]:
                raise PipelineError("pending note-edit.json does not match the configured weekly note")
            if intent.get("edits"):
                if not dry and not memories:
                    raise PipelineError("pending memory batch: resume with memory output enabled before publishing")
                if not dry:
                    if not self._resume(intent):
                        raise PipelineError("interrupted write conflicts with a subsequent edit; review note-edit.json")
            else:
                seen = _read(expected)
                sha = _sha256(seen) if seen is not None else None
                if sha == intent["ownership"]["sha256"]:
                    self._finish(intent, dry)
                elif sha != intent["before"]:
                    raise PipelineError("weekly note changed during an interrupted write; review note-edit.json")
                elif not dry:
                    self.intent.unlink()
        self.ownership = json.loads(self.hashes.read_bytes()) if memories and self.hashes.exists() else {}

    def check_destinations(self, relatives: list[str], monday: date) -> None:
        targets = [self.config.notes.path(name, "ai_dreams.dir") for name in relatives]
        folders = (path.parent for path in calendar_files(self.config, days(monday)))
        check_files(PathText(self.config.path_aliases), targets, folders)

    def _resume(self, intent: Row) -> bool:
        # Journal the complete batch before publishing its first file. A retry skips completed writes.
        location = self.config.notes.ai_memories
        if not location:
            return False
        self.check_destinations([item["relative"] for item in intent["edits"]], date.fromisoformat(intent["monday"]))
        ready = []
        for item in intent["edits"]:
            weekly = item["relative"] == intent["relative"]
            path = safe_target(self.config, "ai_dreams" if weekly else "ai_memories", item["relative"])
            if not weekly and path.parent.resolve() != self.config.notes.folder("ai_memories").resolve():
                return False
            current = _read(path)
            content = item["content"].encode() if item["content"] is not None else None
            if current == content:
                continue
            if (_sha256(current) if current is not None else None) != item["before"]:
                return False
            ready.append((path, content, current, item.get("backup")))
        for path, content, current, backup in ready:
            if content is None:
                # A fresh build takes out a note it owns: keep a copy, then remove it if still unchanged.
                assert current is not None and backup
                atomic_write_bytes(contained(self.intent.parent, backup), current)
                if _read(path) != current:
                    return False
                path.unlink()
            elif _replace_if_unchanged(path, content, current) != "written":
                return False
        atomic_write_json(self.hashes, intent["hashes"])
        self._finish(intent, False)
        return True

    def _finish(self, intent: Row, dry: bool) -> None:
        self.notes[intent["relative"]] = intent["ownership"]
        if not dry:
            self.save()
            atomic_write_json(_record(self.data, date.fromisoformat(intent["monday"])), intent["record"])
            self.intent.unlink()

    def publish(
        self,
        relative: str,
        monday: date,
        record: Row,
        identity: NoteIdentity,
        seen: bytes | None,
        content: bytes,
        plan: MemoryPlan | None,
    ) -> bool:
        target = safe_target(self.config, "ai_dreams", relative)
        intent: Row = {
            "relative": relative,
            "monday": monday.isoformat(),
            "record": record,
            "before": _sha256(seen) if seen is not None else None,
            "ownership": {
                "week": week_name(monday),
                "noteId": identity.note_id,
                "created": identity.created,
                "updated": identity.updated,
                "sha256": _sha256(content),
            },
        }
        if plan:
            if plan.snapshot() != plan.before or _read(target) != seen:
                return False
            edits: list[Row] = []
            for name, b in plan.files.items():
                old = plan.before.get(name)
                edits.append(
                    {
                        "relative": plan.dir + "/" + name,
                        "before": _sha256(old) if old is not None else None,
                        "content": b.decode(),
                    }
                )
            for name, old in plan.removed.items():
                edits.append(
                    {
                        "relative": plan.dir + "/" + name,
                        "before": _sha256(old),
                        "content": None,
                        "backup": f"removed/{_sha256(old)[:16]}/{name}",
                    }
                )
            edits.append({"relative": relative, "before": intent["before"], "content": content.decode()})
            self.check_destinations([item["relative"] for item in edits], monday)
            intent.update(edits=edits, hashes=plan.ownership)
            atomic_write_json(self.intent, intent)
            if not self._resume(intent):
                raise PipelineError("memory batch interrupted; review note-edit.json")
            self.ownership = plan.ownership
            return True
        atomic_write_json(self.intent, intent)
        if seen == content:
            outcome = "written" if _read(target) == seen else "changed"
        else:
            outcome = _replace_if_unchanged(target, content, seen)
        if outcome != "written":
            self.intent.unlink()
            return False
        self._finish(intent, False)
        return True


def _weekly_target(config: AppConfig, monday: date) -> Path:
    loc = config.notes.ai_dreams or AiDreamsLocation()
    return safe_target(config, "ai_dreams", loc.relative_path(*monday.isocalendar()[:2]))


def _build_week(
    config: AppConfig,
    monday: date,
    generation: Generation,
    now: datetime,
    dry: bool,
    *,
    apply: bool,
    raw: bool,
    actions: list[ActionNote],
    prior: Row,
    state: WeeklyNotes,
    observed: list[str],
    fresh: dict[str, Row] | None = None,
) -> tuple[Row, Row]:
    run = generation.run
    week = week_name(monday)
    loc = config.notes.ai_dreams or AiDreamsLocation()
    target = _weekly_target(config, monday)
    relative = config.notes.key(target)
    warnings: list[str] = []
    unreadable_dailies: list[str] = []
    notes = discover(config, monday, warnings, unreadable=unreadable_dailies)
    report: Row = {"week": week, "noteKey": relative, "dailyCount": len(notes), "warnings": warnings}
    report["zeroAdoptionAlert"] = False
    if unreadable_dailies:
        return {**report, "note": "error", "reason": f"unreadable daily note(s): {'; '.join(unreadable_dailies)}"}, {}
    if not notes:
        return {**report, "note": "no-dailies"}, {}
    seen = _read(target)
    saved = state.notes.get(relative)
    if saved and saved["week"] != week:
        return {**report, "note": "kept", "reason": "path belongs to a different ISO week"}, {}
    if (seen is not None and (not saved or saved.get("sha256") != _sha256(seen))) or (saved and seen is None):
        return {**report, "note": "kept", "reason": "edited, moved, deleted or not owned by this process"}, {}
    stamp = now.isoformat(timespec="seconds")
    identity = (
        NoteIdentity(saved["noteId"], saved["created"], saved["updated"])
        if saved
        else NoteIdentity(str(uuid4()), stamp, stamp)
    )
    if seen is not None and now.timestamp() - target.stat().st_mtime < 1800:
        return {**report, "note": "deferred", "reason": "modified within 30 minutes"}, {}
    previous = monday - timedelta(weeks=1)
    try:
        stats = metrics(config, monday, notes)
        old = metrics(config, previous, discover(config, previous, warnings))
    except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
        return {**report, "note": "error", "reason": f"invalid daily metrics: {exc}"}, {}
    delta = differences(stats.public(), old.public())
    report.update(metrics=stats.public(), delta=delta)
    evidence = WeekEvidence(config, monday, stats, warnings)
    settings = config.processes.ai_dreams
    requests_limit = min(5, settings.max_drilldown_requests) if raw and settings.max_drilldown_chars else 0
    plan = (
        MemoryPlan(
            config,
            monday,
            now,
            warnings,
            state.overlay,
            {k: dict(v) for k, v in state.ownership.items()},
            frozenset(state.removed),
        )
        if apply
        else None
    )
    removed = plan.drop_weeks(fresh) if plan and fresh else []
    judgments = plan.decisions() if plan else {}
    reference = baton(monday, prior, judgments, [], reviewed_on=now.date())
    # A fresh run hides what it takes out, also what an earlier week of the same dry run took out.
    hidden = (
        frozenset(
            contained(plan.root, name)
            # The staging note on disk still names what is taken out.
            for name in [*plan.removed, *plan.hidden, *([MEMORY_STAGING] if plan.removed else [])]
        )
        if plan
        else frozenset()
    )
    allowed = catalog(config, notes, stats.conversations, actions, warnings, hidden)
    payload = {
        "week": week,
        "dailies": [{**d, "path": display_path(d["path"])} for d in notes],
        "metrics": stats.public(),
        "previousMetrics": old.public(),
        "delta": delta,
        "memoryStage": apply,
        "maxCandidates": settings.max_candidates,
        "maxDrilldownRequests": requests_limit,
        "catalog": allowed.entries,
        "baton": reference,
        "signals": signals(notes, stats, actions, use_actions=config.notes.actions.dir is not None),
        "topConversations": evidence.top(stats),
    }
    try:
        record = generation.generate(payload, "extract")
        requests = record.pop("drilldownRequests")
        report["refusedDrilldownRequests"] = max(0, len(requests) - requests_limit) if requests_limit else 0
        if requests and requests_limit:
            room = settings.max_input_chars - len(generation.profile.prompt("", "x" * 160))
            budget = min(8000, settings.max_drilldown_chars, drilldown_room(payload, room))
            excerpts, refused = evidence.excerpts(requests[:requests_limit], notes, budget)
            report["refusedDrilldownRequests"] += refused
            if not excerpts and refused < min(len(requests), requests_limit):
                warnings.append("no dated raw excerpts fit the follow-up request")
            if excerpts:
                final_input = {**payload, "rawExcerpts": excerpts, "maxDrilldownRequests": 0}
                record = generation.generate(final_input, "drilldown")
                record.pop("drilldownRequests")
        checked_accepted = list(
            dict.fromkeys(
                [
                    *(str(i) for i in prior.get("checkedAcceptedIds", []) if isinstance(i, str)),
                    *(
                        item["memoryId"]
                        for item in reference["items"]
                        if item["id"].startswith("PA") and item.get("memoryId")
                    ),
                ]
            )
        )
        record.update(
            schemaVersion="3.0.0",
            week=week,
            statisticsLine=statistic(
                notes, stats.overall, delta["totals"], actions=config.notes.actions.dir is not None
            ),
            checkedAcceptedIds=checked_accepted,
        )
        record["aiDailies"] = [{k: n[k] for k in ("id", "agent", "date", "stem", "path")} for n in notes]
        if plan:
            rows, ops, chats, visible = organize(
                generation,
                monday,
                notes,
                record,
                allowed.entries,
                actions,
                plan.directory(),
                warnings,
                hidden,
                allowed.paths,
            )
            record["inventoryEnabled"] = bool(config.memory_sources)
            named_week = all(_has_field(loc.filename, field) for field in ("isoyear", "isoweek"))
            link = target.stem if named_week or Path(relative).is_absolute() else relative[:-3]
            plan.apply(record, link, notes, rows, ops, chats, visible)
            record["memoryChanges"] = _placed(
                _record(state.data, monday),
                record["memoryChanges"],
                {Path(n["name"]).stem for n in plan.notes.values()},
            )
            rates = adoption(
                monday,
                judgments,
                settings.zero_adoption_weeks_alert,
                [*observed, week],
                open_candidates=plan.pending(),
                reviewed_on=now.date(),
            )
            report.update(
                adoption=rates,
                zeroAdoptionAlert=rates["zeroAdoptionAlert"],
                inventoryCounts=record["inventoryCounts"],
                memoryCount=len(plan.changes),
            )
        fit(record, settings.max_output_chars - 1)
        history = {} if plan else _memory_history(_record(state.data, monday))
    except (DreamContractError, ValueError, OSError, KeyError) as exc:
        return {**report, "note": "error", "reason": redact(str(exc))}, {}
    recheck_unreadable: list[str] = []
    if discover(config, monday, warnings, unreadable=recheck_unreadable) != notes or recheck_unreadable:
        return {**report, "note": "deferred", "reason": "source diaries changed during generation"}, {}
    for c in record["candidates"]:
        if c["targetKind"] in {"self_note", "action"} and not allowed.paths[c["target"]].is_file():
            return {**report, "note": "deferred", "reason": "a proposed target moved during generation"}, {}
    if _read(target) != seen:
        return {**report, "note": "deferred", "reason": "weekly note changed during generation"}, {}
    if plan and plan.current() != plan.before:
        return {**report, "note": "deferred", "reason": "memory folder changed during generation"}, {}
    content = render(config, loc, record, notes, target.stem, identity)
    if seen and seen != content:
        identity = NoteIdentity(identity.note_id, identity.created, stamp)
        content = render(config, loc, record, notes, target.stem, identity)
    # Preserve the last memory run in the journal without rendering old operations as new ones.
    record.update(history)
    atomic_write_json(run / week / "candidates.json", record["candidates"])
    atomic_write_json(_record(run, monday), record)
    status = "unchanged" if seen == content else ("rebuild" if seen else "create")
    if dry:
        if plan:
            state.check_destinations([relative, *(f"{plan.dir}/{name}" for name in plan.files)], monday)
            state.overlay.update(plan.files)
            state.removed.update(plan.removed)
            state.ownership = plan.ownership
            for name, b in plan.files.items():
                atomic_write_bytes(preview_path(run, plan.dir + "/" + name), b)
        preview = preview_path(run, relative)
        atomic_write_bytes(preview, content)
        report.update(note=status if status == "unchanged" else "would-" + status, previewPath=str(preview))
        if removed:
            report["wouldRemoveMemories"] = removed
    else:
        if not state.publish(relative, monday, record, identity, seen, content, plan):
            return {**report, "note": "deferred", "reason": "weekly note changed before replacement"}, {}
        report.update(
            note={"create": "created", "rebuild": "rebuilt", "unchanged": "unchanged"}[status], notePath=str(target)
        )
        if removed:
            report["removedMemories"] = removed
    return report, record


def _check_link_names(config: AppConfig) -> None:
    """External WikiLinks have only the filename to distinguish different days and weeks."""
    notes = config.notes
    if Path(notes.key(notes.folder("ai_dailies"))).is_absolute() and not _dated_filename(notes.ai_dailies.filename):
        raise PipelineError(
            "notes.ai_dailies.filename outside notes.root must identify a date, e.g. {date:%Y%m%d} AI.md"
        )
    weekly = notes.ai_dreams or AiDreamsLocation()
    if Path(notes.key(notes.folder("ai_dreams"))).is_absolute() and not all(
        _has_field(weekly.filename, field) for field in ("isoyear", "isoweek")
    ):
        raise PipelineError(
            "notes.ai_dreams.filename outside notes.root must include {isoyear} and {isoweek}, "
            "e.g. {isoyear}-W{isoweek:02d} AI.md"
        )


def build_ai_dreams(
    config: AppConfig,
    *,
    dry_run: bool = False,
    week: str | None = None,
    weeks: int = 1,
    no_cache: bool = False,
    no_proposals: bool = False,
    no_raw_drilldown: bool = False,
    no_memories: bool = False,
    fresh: bool = False,
    profile: str | None = None,
    now: datetime | None = None,
) -> Row:
    zone = timezone(timedelta(minutes=config.utc_offset_minutes))
    now = (now or datetime.now(zone)).astimezone(zone)
    dates = _weeks(week, weeks, now.date(), dry_run)
    settings = config.processes.ai_dreams
    if profile is not None and profile not in config.genai_profiles:
        raise PipelineError(f"unknown GenAI profile: {profile!r}")
    if fresh and not (config.notes.ai_memories and not (no_memories or no_proposals)):
        raise PipelineError("--fresh needs memory output: set notes.ai_memories and drop --no-memories")
    if fresh and weeks != 1:
        # Weeks share links and the open candidate limit; rebuild them fresh one at a time.
        raise PipelineError("--fresh builds one week at a time: drop --weeks")
    cache = config.cache_root / "ai-dreams" if settings.cache and not no_cache else None
    paths = PathText(config.path_aliases)
    apply = bool(config.notes.ai_memories and not (no_memories or no_proposals))
    outputs = ("ai_dreams", "ai_memories") if apply else ("ai_dreams",)
    extra = (("weekly response cache", cache),) if cache else ()
    check_process_roots(config, paths, extra=extra)
    _check_link_names(config)
    check_outputs(config, paths, (day for monday in dates for day in days(monday)), *outputs)
    config.notes.globs("self_notes")
    if apply:
        config.notes.globs("reference_files")
    loaded, issues, _, _ = load_link_actions(config, paths)
    actions = [a for a in loaded if not a.issues]
    state_root = contained(config.processes.state_root, "ai-dreams")
    with ExitStack() as stack:
        stack.enter_context(
            exclusive_lock(state_root / ".lock", "another ai-dreams build is running", create_parent=True)
        )
        run = state_root / (now.strftime("%Y%m%dT%H%M%S%z") + "-" + uuid4().hex[:8])
        state = WeeklyNotes(config, state_root, dry_run, memories=apply)
        name = profile or settings.genai_profile or config.generation.genai_profile
        selected = config.generation.model_copy(update={"genai_profile": name})
        inference = config.model_copy(update={"generation": selected}).inference_config()
        api = ApiClient(inference, schema_name="ai_dream") if inference.inference_options.get("limits") else None
        if api:
            stack.callback(api.close)
        gen = Generation(config, inference, DailyProfile.load(settings.language, "ai-dreams"), run, cache, api)
        results = []
        chain: dict[date, Row] = {}
        fresh_links: dict[str, Row] = {}
        if fresh:
            for monday in dates:
                added = _memory_history(_record(state.data, monday)).get("memoryChanges", [])
                fresh_links.update(
                    (c["link"], {**c, "week": week_name(monday)})
                    for c in added
                    if isinstance(c, dict) and c.get("action") == "追加" and isinstance(c.get("link"), str)
                )
        data_root = state.data
        observed = []
        if apply:
            for p in (data_root / "records").glob("*/*.json"):
                if json.loads(p.read_bytes()).get("memoriesWritten"):
                    observed.append(p.stem)
        for monday in dates:
            previous = monday - timedelta(weeks=1)
            prior = chain.get(previous)
            if prior is None:
                path = _record(data_root, previous)
                prior = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            before = gen.counts.copy()
            result, record = _build_week(
                config,
                monday,
                gen,
                now,
                dry_run,
                apply=apply,
                raw=not no_raw_drilldown,
                actions=actions,
                prior=prior or {},
                state=state,
                observed=observed,
                fresh=fresh_links or None,
            )
            result.update(gen.counts - before)
            results.append(result)
            if record:
                if record.get("memoriesWritten"):
                    observed.append(week_name(monday))
                chain[monday] = record
            elif result["note"] == "no-dailies":
                chain[monday] = {}
        alert = any(r["zeroAdoptionAlert"] for r in results)
        if alert:
            LOGGER.warning("Open candidates without decisions over %s memory weeks", settings.zero_adoption_weeks_alert)
        warnings = redact_value(list(dict.fromkeys([*issues, *(w for r in results for w in r["warnings"])])))
        for warning in warnings:
            LOGGER.warning("%s", warning)
        report = {
            "ok": True,
            "schemaVersion": "2.0.0",
            "runId": run.name,
            "dryRun": dry_run,
            "weeks": results,
            "notes": dict(Counter(r["note"] for r in results)),
            "warnings": warnings,
            "zeroAdoptionAlert": alert,
            "complete": all(r["note"] not in ("deferred", "error") for r in results),
            "usage": usage_totals(gen.records),
            "modelCalls": 0,
            "cacheHits": 0,
            **gen.counts,
            "reportPath": str(run / "report.json"),
        }
        report = dict(redact_value(report))
        atomic_write_json(run / "report.json", report)
        return report
