"""Discover the dated diaries and aggregate the machine counts for a closed ISO week."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from glob import escape, glob, has_magic
from pathlib import Path
from string import Formatter
from typing import Any

from .action_notes import ActionNote, _frontmatter, notes_lines
from .ai_daily_text import redact, redact_value, without_archive_notice
from .config import AppConfig
from .process_settings import AGENT_DISPLAY_NAMES
from .runtime import PipelineError

Row = dict[str, Any]
# Stage 2a and 2b both place display-name/session pairs in a citation at the end of a bullet.
CITATION = re.compile(r"(?:[（(、,／]|\b根拠[：:])\s*(Codex|Claude Code)\s+"
                      r"([A-Za-z0-9][\w-]*)(?=\s*[,、）)／]|$)", re.M)
EVIDENCE = re.compile(r"\b(codex|claude-code)/([\w.-]+)/([\w-]+)@[0-9a-f]{12}#L\d+")
LINK = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
MD_PATH = re.compile(r"""(?:[A-Za-z]:)?[^\s"'「」：、（()\[\]<>|\x60]+?\.md\b""", re.I)
FIELDS = ("dailies", "conversations", "startedConversations", "lookups", "readFailures", "repeatedSearches",
          "rereadFiles", "broadScans", "rejections", "confirmedCorrections", "startedWithWork",
          "readActionBeforeWork", "recordedInNotes")


def week_name(monday: date) -> str:
    year, week, _ = monday.isocalendar()
    return f"{year:04}-W{week:02}"


def days(monday: date) -> Iterator[date]:
    return (monday + timedelta(days=i) for i in range(7))


def contained(root: Path, relative: str) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise PipelineError(f"path leaves its configured folder: {path}")
    return path


def _pattern(template: str, day: date) -> str:
    result = ""
    for literal, key, spec, _ in Formatter().parse(template):
        result += escape(literal)
        if key == "agent":
            result += "*"
        elif key == "date":
            result += escape(format(day, spec or ""))
    return result


def _dated_filename(template: str) -> bool:
    # A month/day or day-of-year alone can be unique in this week, but not across years.
    fields = {part for _, key, spec, _ in Formatter().parse(template) if key == "date"
              for part in re.findall(r"%[a-zA-Z]", (spec or "%Y%m%d").replace("%%", ""))}
    return ("%Y" in fields and ("%j" in fields or {"%m", "%d"} <= fields)
            or {"%G", "%V", "%u"} <= fields)


def cited_sources(citations: list[Row], app: str, session_id: str) -> set[str | None]:
    """Short and qualified citations often refer to the very same session."""
    sources = {c.get("sourceId") for c in citations if c["app"] == app and c["sessionId"] == session_id}
    return (sources - {None}) or sources


def display_path(key: str) -> str:
    """Portable, stable model labels even if two redacted file names coincide."""
    path = Path(key)
    if not path.is_absolute() and redact(key) == key:
        return key
    tail = "/".join(path.parts[1:][-3:]) if path.is_absolute() else key
    tail = redact(tail).replace("[REDACTED]", "redacted")
    tail = re.sub(r"[\[\]<>:\x22|?*\x00-\x1f]", "_", " ".join(tail.split()))
    if not portable_target(tail):
        tail = tail.rsplit("/", 1)[-1]
    suffix = hashlib.sha256(key.encode()).hexdigest()[:12]
    return f"external-{suffix}/{tail}"


def discover(
    config: AppConfig, monday: date, warnings: list[str], *, unreadable: list[str] | None = None
) -> list[Row]:
    root = config.notes.folder("ai_dailies")
    loc = config.notes.ai_dailies
    template = config.notes.path(loc.dir, "ai_dailies.dir").relative_to(root).as_posix()
    if template == ".":
        template = ""
    notes: list[Row] = []
    for day in days(monday):
        # Match the configured template plus both historical names in the configured date folder.
        folder = _pattern(template, day) + "/" if template else ""
        patterns = [folder + _pattern(loc.filename, day), f"{folder}{day:%Y%m%d} *.md"]
        if "{agent}" in template:
            legacy = "/".join(part for part in template.split("/") if part != "{agent}")
            patterns.append(f"{_pattern(legacy, day) + '/' if legacy else ''}{day:%Y%m%d} *.md")
        paths = sorted({p for pattern in patterns for p in root.glob(pattern)})
        for path in paths:
            if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                continue
            try:
                meta, body, error = _frontmatter(path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError) as exc:
                warnings.append(f"{path.name}: {exc}")
                if unreadable is not None:
                    unreadable.append(f"{path.name}: {exc}")
                continue
            if error:
                warnings.append(f"{path.name}: {error}")
                if unreadable is not None:
                    unreadable.append(f"{path.name}: {error}")
            if meta.get("type") != loc.type:
                continue
            agent = meta.get("agent") or path.stem.removeprefix(f"{day:%Y%m%d} ")
            if agent not in AGENT_DISPLAY_NAMES.values() and not meta.get("agent"):
                agent = "統合"
            links = meta.get("actions") or []
            relative = config.notes.key(path)
            link_name = path.name if Path(relative).is_absolute() else relative
            if redact(link_name) != link_name or any(c in link_name for c in "[]|#^"):
                warnings.append("diary file name cannot be used as an unambiguous redacted WikiLink")
                continue
            sources = [{"app": "codex" if a == "Codex" else "claude-code", "sessionId": sid}
                       for a, sid in CITATION.findall(body)]
            sources.extend({"app": a, "sourceId": s, "sessionId": sid} for a, s, sid in EVIDENCE.findall(body))
            sessions = sorted({s["sessionId"] for s in sources})
            notes.append(redact_value({"id": f"D{len(notes) + 1}", "date": day.isoformat(), "stem": path.stem,
                                       "agent": str(agent), "actions": links, "body": without_archive_notice(body),
                                       "sessionIds": sessions, "citations": sources}))
            notes[-1]["path"] = relative
    counts = Counter(d["stem"].casefold() for d in notes)
    filename_has_date = _dated_filename(loc.filename)
    for d in notes:
        duplicate = counts[d["stem"].casefold()] > 1
        if duplicate and Path(d["path"]).is_absolute():
            raise PipelineError(f"ambiguous diary WikiLink outside notes.root: {d['stem']}")
        qualified = not Path(d["path"]).is_absolute() and (not filename_has_date or duplicate)
        d["link"] = d["path"][:-3] if qualified else d["stem"]
    return notes


@lru_cache(maxsize=4096)
def matches(path: str, pattern: str) -> bool:
    """Component-wise glob with ** consuming zero or more folders on Python 3.11 too."""
    parts = path.replace("\\", "/").casefold().split("/")
    pats = pattern.replace("\\", "/").casefold().split("/")

    @lru_cache(None)
    def visit(i: int, j: int) -> bool:
        if j == len(pats):
            return i == len(parts)
        if pats[j] == "**":
            return visit(i, j + 1) or (i < len(parts) and visit(i + 1, j))
        return i < len(parts) and fnmatch.fnmatchcase(parts[i], pats[j]) and visit(i + 1, j + 1)

    return visit(0, 0)


def portable_target(path: str) -> bool:
    clean = path.replace("\\", "/")
    return bool(clean and not clean.startswith(("/", "~")) and not re.search(
        r"[<>:\"|?*\x00-\x1f]|//|(?:^|/)(?:\.\.?|\.claude|\.codex|\.gemini)(?:/|$)"
        r"|(?:~|%userprofile%|%homedrive%|%homepath%|\$(?:env:)?(?:home|userprofile)|\$\{(?:home|userprofile)\})/"
        r"|(?:^|\s)/(?:users|home|root)/",
        clean, re.I))


def instruction(path: str, patterns: list[str]) -> bool:
    return portable_target(path) and path.lower().endswith(".md") and any(matches(path, p) for p in patterns)


def resolve_action(name: str | None, actions: list[ActionNote]) -> ActionNote | None:
    if not name:
        return None
    key = name.replace("\\", "/").casefold()
    hits = [a for a in actions if key in {a.stem.casefold(), a.path.name.casefold(), a.relative_path.casefold()}]
    return hits[0] if len(hits) == 1 else None


def matching_notes(config: AppConfig, field: str) -> Iterator[Path]:
    root = config.notes.root
    for pattern, full in zip(getattr(config.notes.dreams, field), config.notes.globs(field), strict=True):
        if Path(pattern).is_absolute():
            if field == "reference_files":
                yield from sorted(Path(name) for name in glob(str(full), recursive=True))
                continue
            # Even an exact filename can be a symlink. Trust only the fixed directory prefix.
            base = full.parent
            while base != base.parent and has_magic(str(base)):
                base = base.parent
            # Like a pattern below the root, `**` does not walk into linked folders.
            matches = base.glob(full.relative_to(base).as_posix())
            physical = base.resolve()
        else:
            assert root is not None
            # Keep the historical glob rules, including visibility of hidden files.
            matches = (root.glob(pattern) if field == "self_notes" else
                       (Path(name) for name in glob(str(full), recursive=True)))
            physical = root.resolve()
        yield from (p for p in sorted(matches) if p.resolve().is_relative_to(physical))


@dataclass
class Catalog:
    # Only the entries go to the model. Paths are the checked real files, for references and final rechecks.
    entries: Row
    paths: dict[str, Path]


def catalog(config: AppConfig, diaries: list[Row], rows: list[Row], actions: list[ActionNote],
            warnings: list[str], hidden: frozenset[Path] = frozenset()) -> Catalog:
    root = config.notes.root
    locations: dict[str, Path] = {}

    def register(path: Path, key: str | None = None) -> str:
        label = display_path(key or config.notes.key(path))
        resolved = path.resolve()
        if locations.setdefault(label, resolved) != resolved:
            raise PipelineError(f"ambiguous note label: {label}")
        return label

    self_notes = []
    # Memories a fresh build takes out must not be offered as destinations.
    excluded = {p.resolve() for p in hidden}
    for path in sorted(set(matching_notes(config, "self_notes"))):
        resolved = path.resolve()
        if path.is_file() and resolved not in excluded:
            try:
                meta, _, _ = _frontmatter(path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError) as exc:
                warnings.append(f"{path.name}: {exc}")
                continue
            excluded.add(resolved)
            self_notes.append({"path": register(path), "title": str(meta.get("title") or path.stem)})
    body = "\n".join(d["body"] for d in diaries)
    mentions = set(LINK.findall(body))
    for d in diaries:
        for link in d["actions"] if isinstance(d["actions"], list) else [d["actions"]]:
            mentions.update(LINK.findall(str(link)) or [str(link)])
    known = {a.relative_path for name in mentions if (a := resolve_action(name, actions))}
    for action in actions:
        aliases = [name for name in (action.title, *action.aliases) if len(name) >= config.notes.actions.min_name_chars]
        if action.stem in body or any(name in body for name in aliases):
            known.add(action.relative_path)
    texts = [body, *(event.get("target", "") for r in rows for event in [
        *(r.get("day") or {}).get("rereadFiles", []), *(r.get("day") or {}).get("broadScans", []),
        *(r.get("start") or {}).get("entrances", []),
    ])]
    paths = {"AGENTS.md"}
    quoted = re.compile(r"""[\x60「"']([^\x60」"'\n]+?\.md)[\x60」"']""", re.I)
    for i, t in enumerate(texts):
        if i and t.lower().endswith(".md") and (Path(t).is_absolute() or portable_target(t)):
            paths.add(t)
        else:
            paths.update(quoted.findall(t))
            paths.update(MD_PATH.findall(quoted.sub(" ", LINK.sub(" ", t))))
    paths.update(m if m.lower().endswith(".md") else m + ".md" for m in LINK.findall(body))
    files: dict[str, str] = {}
    physical_root = root.resolve() if root else None
    for mention in sorted(paths):
        if root is None or physical_root is None:
            break
        clean = mention.replace("\\", "/")
        candidate = Path(clean)
        if candidate.is_absolute():
            if candidate.is_relative_to(root):
                clean = candidate.relative_to(root).as_posix()
            elif candidate.is_relative_to(physical_root):
                clean = candidate.relative_to(physical_root).as_posix()
            elif not clean.startswith("//"):
                # A local drive may enter the same notes folder via a junction.
                try:
                    clean = candidate.resolve().relative_to(physical_root).as_posix()
                except (OSError, RuntimeError, ValueError):
                    continue
        if instruction(clean, config.notes.instruction_files):
            path = root / clean
            if path.resolve().is_relative_to(physical_root):
                files.setdefault(clean.casefold(), register(path))
    entries = {"selfNotes": self_notes, "instructionFiles": sorted(files.values()),
               "actions": [{"stem": a.stem, "path": register(a.path, a.relative_path), "status": a.status}
                           for a in actions if a.relative_path in known]}
    return Catalog(redact_value(entries), locations)


def count(value: Any) -> int:
    if isinstance(value, list):
        return len(value)
    return int(value or 0)


def _sum_document(summary: Row, data: Row) -> None:
    rules = data.get("actionRules") or {}
    for k in FIELDS:
        if k not in ("dailies", "readFailures"):
            summary[k] += count(data.get(k, rules.get(k)))
    failures = data.get("readFailures") or {}
    summary["readFailures"] += sum(failures.values())
    summary["failureKinds"].update(failures)
    entrances = data.get("entranceKinds") or {}
    if isinstance(entrances, dict):
        summary["entranceKinds"].update(entrances)


def _summary() -> Row:
    return {
        **dict.fromkeys(FIELDS, 0),
        "failureKinds": Counter(),
        "entranceKinds": Counter(),
        "stepsToArriveSum": 0,
        "stepsToArriveCount": 0,
    }


def _per_conversation(row: Row, checks: Row) -> Row:
    day = row["day"]
    start = row.get("start")
    rules = (start or {}).get("actionRules") or {}
    entrances = Counter(
        str(e["kind"]) for e in (start or {}).get("entrances", [])
        if isinstance(e, dict) and e.get("kind")
    )
    ref = row["sessionRef"]
    prefix = f"{ref['app']}/{ref['sourceId']}/{ref['sessionId']}@"
    return {**day, "conversations": 1, "startedConversations": int(start is not None),
            "confirmedCorrections": sum(v is True for k, v in checks.items() if k.startswith(prefix)),
            "entranceKinds": dict(entrances),
            "actionRules": {**rules, "startedWithWork": int(bool(rules.get("work")))}}


@dataclass
class WeekMetrics:
    overall: Row = field(default_factory=_summary)
    agents: dict[str, Row] = field(default_factory=dict)
    conversations: list[Row] = field(default_factory=list)
    scores: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    daily_failures: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    def public(self) -> Row:
        return {"totals": self.overall, "agents": self.agents}


def _without_actions(doc: Row) -> None:
    """Drop what an earlier setting counted about Actions, so that both compared weeks leave it out."""
    doc["totals"].pop("actionRules", None)
    for row in doc.get("conversations", []):
        row.pop("actions", None)
        (row.get("start") or {}).pop("actionRules", None)


def metrics(config: AppConfig, monday: date, diaries: list[Row]) -> WeekMetrics:
    result = WeekMetrics()
    names = {v: k for k, v in AGENT_DISPLAY_NAMES.items()}
    for d in diaries:
        agent = names.get(str(d["agent"]), str(d["agent"]))
        result.overall["dailies"] += 1
        result.agents.setdefault(agent, _summary())["dailies"] += 1
    root = config.processes.data_root / "ai-dailies" / "metrics"
    for day in days(monday):
        docs = []
        for path in sorted((root / str(day.year)).glob(f"{day}*.json")):
            if not re.fullmatch(rf"{day}(?:-[\w-]+)?\.json", path.name):
                continue
            try:
                doc = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(doc.get("totals"), dict) or not isinstance(doc.get("conversations", []), list):
                    raise ValueError("expected a totals mapping and a conversation list")
                if doc.get("date", str(day)) != str(day):
                    raise ValueError("metric date differs from file name")
                if config.notes.actions.dir is None:
                    _without_actions(doc)
                docs.append((doc.get("app") or path.stem[11:], doc))
            except (OSError, ValueError, AttributeError) as exc:
                raise ValueError(f"{path.name}: {exc}") from exc
        # A split diary can include another app's subcalls. Deduplicate by source/session
        # within each date, giving split files precedence over leftover combined metrics.
        seen: set[tuple[str, str, str]] = set()
        for app, doc in sorted(docs, key=lambda pair: not pair[0]):
            checks = doc.get("correctionChecks", {})
            rows = doc.get("conversations", [])
            unique = []
            for row in rows:
                ref = row["sessionRef"]
                key = (ref["app"], ref["sourceId"], ref["sessionId"])
                if key not in seen:
                    unique.append((key, row))
                    seen.add(key)
            whole = len(unique) == len(rows) and bool(app or rows or len(docs) == 1)
            if whole:
                _sum_document(result.overall, doc["totals"])
                if app or not rows:
                    failures = doc["totals"].get("readFailures") or {}
                    result.daily_failures[str(day), app or "統合"] = {k for k, n in failures.items() if n}
                if app:
                    _sum_document(result.agents.setdefault(app, _summary()), doc["totals"])
            for key, row in unique:
                values = _per_conversation(row, checks)
                if not whole:
                    _sum_document(result.overall, values)
                agent_summary = result.agents.setdefault(app or key[0], _summary())
                if not app or not whole:
                    _sum_document(agent_summary, values)
                steps = (row.get("start") or {}).get("stepsToArrive")
                if isinstance(steps, int) and not isinstance(steps, bool):
                    result.overall["stepsToArriveSum"] += steps
                    result.overall["stepsToArriveCount"] += 1
                    agent_summary["stepsToArriveSum"] += steps
                    agent_summary["stepsToArriveCount"] += 1
                result.conversations.append({**row, "metricDate": str(day), "metricApp": app or key[0]})
                score = (sum(values.get("readFailures", {}).values()) + 2 * values["confirmedCorrections"]
                         + sum(count(values.get(k)) for k in ("repeatedSearches", "rereadFiles",
                                                              "broadScans", "rejections"))
                         + int(((row.get("start") or {}).get("stepsToArrive") or 0) >= 10))
                result.scores[key] += score
    for summary in [result.overall, *result.agents.values()]:
        for rate, num in (("actionPrereadRate", "readActionBeforeWork"), ("actionRecordRate", "recordedInNotes")):
            summary[rate] = summary[num] / summary["startedWithWork"] if summary["startedWithWork"] else None
        summary["avgStepsToArrive"] = (
            round(summary["stepsToArriveSum"] / summary["stepsToArriveCount"], 2)
            if summary["stepsToArriveCount"] else None
        )
    return result


def signals(diaries: list[Row], stats: WeekMetrics, actions: list[ActionNote], *, use_actions: bool = True) -> Row:
    # One observation per day and agent. Multiple reads or citations of the same
    # target on that day cannot turn a one-off incident into a weekly pattern.
    notes: dict[tuple[str, str], list[str]] = defaultdict(list)
    visits: dict[tuple[str, str], dict[tuple[str, str], set[str]]] = defaultdict(dict)
    comparison = {AGENT_DISPLAY_NAMES.get(app, app): {
        **{k: totals[k] for k in (*FIELDS, "actionPrereadRate")},
        "frictionItems": 0, "lessonItems": 0,
    } for app, totals in stats.agents.items()}

    def observe(kind: str, target: str, day: str, agent: str, ids: list[str]) -> None:
        if target and ids:
            visits[kind, target].setdefault((day, agent), set()).update(ids)

    for d in diaries:
        agent = AGENT_DISPLAY_NAMES.get(str(d["agent"]), str(d["agent"]))
        notes[d["date"], agent].append(d["id"])
        for field_name, heading in (("frictionItems", "うまくいかなかったこと"), ("lessonItems", "本人から学んだこと")):
            lines = notes_lines(d["body"], re.compile(rf"^##\s+{heading}\s*$"))
            comparison[agent][field_name] += sum(
                bool(re.match(r"^[-*+]\s+(?!統計[：:]|なし。?\s*$)\S", line)) for line in lines)

    def metric_observation(kind: str, target: str, day: str, app: str) -> None:
        agent = AGENT_DISPLAY_NAMES.get(app, app)
        ids = notes.get((day, agent)) or notes.get((day, "統合"), [])
        observe(kind, target, day, agent, ids)

    for (day, app), failure_kinds in stats.daily_failures.items():
        for kind in failure_kinds:
            metric_observation("failureKind", kind, day, app)
    for row in stats.conversations:
        day, app = row["metricDate"], row["metricApp"]
        values = row["day"]
        for kind in ("rereadFiles", "broadScans"):
            for event in values.get(kind, []):
                metric_observation(kind, event["target"].replace("\\", "/"), day, app)
        for failure, n in values.get("readFailures", {}).items():
            if n:
                metric_observation("failureKind", failure, day, app)
        for name in row.get("actions", []):
            metric_observation("action", name.replace("\\", "/"), day, app)
        metric_observation("repo", row.get("repo", ""), day, app)

    for d in sorted(diaries, key=lambda d: d["agent"] == "統合") if use_actions else ():
        links = d["actions"] if isinstance(d["actions"], list) else [d["actions"]]
        names = {n for link in links for n in (LINK.findall(str(link)) or [str(link)])}
        for name in names | set(LINK.findall(d["body"])):
            action = resolve_action(name, actions)
            if not action and name not in names:
                continue
            target = action.relative_path if action else name
            if d["agent"] == "統合" and any(day == d["date"] for day, _ in visits.get(("action", target), {})):
                continue
            agent = AGENT_DISPLAY_NAMES.get(str(d["agent"]), str(d["agent"]))
            observe("action", target, d["date"], agent, [d["id"]])

    repeated: list[Row] = [
        {"kind": kind, "target": display_path(target) if kind == "action" else target, "count": len(seen),
         "diaryIds": sorted(set.union(*seen.values()), key=lambda i: int(i[1:])),
         "agents": sorted({agent for _, agent in seen})}
        for (kind, target), seen in visits.items() if len(seen) > 1
    ]
    repeated.sort(key=lambda r: (-r["count"], r["kind"], r["target"]))
    return {"repeated": repeated[:40], "agentComparison": comparison}


RATE_FIELDS = frozenset({"actionPrereadRate", "actionRecordRate", "avgStepsToArrive"})


def differences(current: Row, previous: Row) -> Row:
    delta: Row = {}
    for key in sorted(current.keys() | previous.keys()):
        default = None if key in RATE_FIELDS else 0
        a, b = current.get(key, default), previous.get(key, default)
        if isinstance(a, dict) or isinstance(b, dict):
            delta[key] = differences(a or {}, b or {})
        else:
            delta[key] = a - b if a is not None and b is not None else None
    return delta
