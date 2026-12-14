"""Freeze daily memory changes independently of note ownership and AI generation."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .action_links import Conversation
from .ai_daily_render import _plain
from .config import AppConfig
from .digests import DigestContext
from .memory_sources import historical_file, protect_memory, scan
from .path_text import PathText
from .process_settings import AGENT_DISPLAY_NAMES
from .runtime import PipelineError, atomic_write_json

VERSION = "1.0.0"
HEADING = "## 記憶に残したこと"
LABELS = {"added": "足した", "modified": "直した", "deleted": "消した", "changed": "変えた"}
MAX_LINES = 10
Row = dict[str, Any]


def _read(path: Path) -> Row | None:
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise PipelineError(f"unreadable memory record: {path}") from exc
    if not isinstance(value, dict) or value.get("schemaVersion") != VERSION:
        raise PipelineError(f"invalid memory record: {path}")
    return value


def _project(path: Path, repo: str) -> str:
    directory = next((p.parent for p in path.parents if p.name.casefold() == "memory"), path.parent)
    name = directory.name
    # Claude flattens the working directory and replaces punctuation with hyphens.
    if repo and name.casefold().endswith(re.sub(r"[^a-z0-9]", "-", repo.casefold())):
        return repo
    return name if len(name) <= 40 else "…" + name[-39:]


def _change(file: Row, kind: str, edits: list[Row]) -> Row:
    path = Path(file["path"])
    repo = edits[-1]["repo"] if edits else ""
    return {"source": file["source"], "app": file["app"], "path": str(path), "kind": kind,
            "name": file.get("name", ""), "description": file.get("description", ""), "type": file.get("type", ""),
            "project": _project(path, repo) if file["app"] == "claude-code" else "",
            "evidence": _references(edits)}


def _references(edits: list[Row]) -> list[Row]:
    return [{"sessionId": e["sessionId"], "evidenceId": e["evidenceId"]} for e in edits]


def _merge(previous: Row | None, change: Row) -> Row:
    """Combine successive observations of a still-open date, keeping its original addition."""
    if previous:
        if not change["evidence"]:
            change["evidence"] = previous["evidence"]
        if previous["kind"] == "added" and change["kind"] == "modified":
            change["kind"] = "added"
        elif previous["kind"] == "deleted" and change["kind"] == "added":
            change["kind"] = "modified"
    return change


def _delta_date(delta: Row, edits: dict[date, list[Row]]) -> date:
    """Use the original observation interval, including when evidence arrived on a retry."""
    previous = datetime.fromisoformat(delta["previous"])
    observed = datetime.fromisoformat(delta["observedAt"])
    if delta["kind"] != "deleted":
        writes = {day for day, events in edits.items()
                  if any(previous < event["time"] <= observed for event in events)}
        writes.update(date.fromisoformat(day) for day in delta.get("writeDates", []))
        if writes:
            return min(writes) if delta["kind"] == "added" else max(writes)
        modified = datetime.fromisoformat(delta["file"]["modifiedAt"])
        if previous < modified <= observed:
            return modified.date()
    return max(observed.date() - timedelta(days=1), previous.date())


class MemoryHistory:
    """One scan per build under the diary lock. Advance across missed runs even for a backfill."""

    def __init__(self, config: AppConfig, now: datetime, dates: list[date], paths: PathText) -> None:
        self.root = config.processes.data_root / "ai-dailies" / "memory"
        self.sources = config.memory_sources
        self.now = now
        self.dates = set(dates)
        self.deferred_dates: list[str] = []
        self.snapshot = _read(self.root / "snapshot.json")
        self.retry = (self.snapshot or {}).get("deferredClaude", {})
        self.dates.update(date.fromisoformat(d) for d in self.retry.get("dates", []))
        self.previous = (datetime.fromisoformat(self.snapshot["observedAt"]).astimezone(now.tzinfo)
                         if self.snapshot else None)
        if self.previous:
            if self.previous > now:
                raise PipelineError("memory snapshot is newer than the build clock")
            first = self.previous.date()
            self.dates.update(first + timedelta(days=i) for i in range((now.date() - first).days))
        self.start = min(self.dates)
        # Freeze the observation before the potentially long Action and conversation reads.
        self.observation = scan(self.sources, paths, now)

    def _edits(self, conversations: Iterable[Conversation], context: DigestContext,
               files: dict[str, Row]) -> dict[str, dict[date, list[Row]]]:
        edits: dict[str, dict[date, list[Row]]] = defaultdict(lambda: defaultdict(list))
        if not any(s.app == "claude-code" for s in self.sources.values()):
            return edits
        by_path = {context.paths.text(f["path"]): k for k, f in files.items()}
        wanted = self.dates | {self.now.date()}
        for conversation in conversations:
            if conversation.key[0] != "claude-code":
                continue
            for digest in (conversation.digest, *conversation.subagents):
                session = digest["session"]
                for event in session["toolEvents"]:
                    if event["category"] != "edit" or event["succeeded"] is not True or not event["targets"]:
                        continue
                    when = context.local(event["timestamp"])
                    if not when or when > self.now or when.date() not in wanted:
                        continue
                    target = Path(event["targets"][0])
                    if not target.is_absolute() or target.name.casefold() == "memory.md":
                        continue
                    # Match log text without opening or resolving arbitrary transcript paths.
                    normalized = context.paths.text(str(target))
                    key = by_path.get(normalized, normalized)
                    if key not in files:
                        missing = historical_file(self.sources, context.paths, target)
                        if not missing:
                            continue
                        files[key] = missing
                    if files[key]["app"] == "claude-code":
                        edits[key][when.date()].append({"sessionId": conversation.session["sessionRef"]["sessionId"],
                                                        "evidenceId": event["evidenceId"], "time": when,
                                                        "repo": session.get("repo", "")})
        return edits

    def collect(self, conversations: Iterable[Conversation], context: DigestContext,
                preview: Path | None, *, claude_incomplete: bool = False) -> dict[date, list[Row]]:
        today = self.now.date()
        destination = preview / "memory" if preview else self.root
        prior = self.snapshot or {}
        settings = {name: source.model_dump(mode="json") for name, source in self.sources.items()}
        # Changing a filter or adding a source is not a mass edit of its contents.
        stable = {n for n, s in settings.items() if prior.get("sources", {}).get(n) == s}
        old = {k: f for k, f in prior.get("files", {}).items() if f["source"] in stable}
        unstable = {k for k, f in self.observation.items() if "sha256" not in f}
        current = {k: f for k, f in self.observation.items() if k not in unstable}
        current.update({k: old[k] for k in unstable if k in old})
        # A successful edit can be dated before a stable hash is available. Keep its
        # dates across repeated skips, even if the transcript rotates in the meantime.
        writes = {k: v for k, v in prior.get("unobservedWrites", {}).items() if v["source"] in stable}
        waiting = {k: writes[k] for k in unstable if k in writes}
        defer = claude_incomplete and any(s.app == "claude-code" for s in self.sources.values())
        # An initial scan can miss edits between midnight and the scheduler run. These
        # pre-baseline writes can only be recovered from the restored transcripts.
        baseline = self.retry.get("baseline", {})
        for name, source in self.sources.items():
            if source.app == "claude-code" and name not in stable:
                baseline[name] = self.now.isoformat()
        # Retain each observed delta until its conversation evidence can be dated. Simply
        # skipping the daily write would lose additions/deletions when the snapshot advances.
        deltas: dict[str, list[Row]] = defaultdict(list, self.retry.get("deltas", {}))
        files = {key: entries[-1]["file"] for key, entries in deltas.items()}
        files.update(old)
        files.update(self.observation)
        edits = self._edits(conversations, context, files)
        rows: dict[date, dict[str, Row]] = defaultdict(dict)
        for stamp, pending in self.retry.get("pending", {}).items():
            rows[date.fromisoformat(stamp)].update(pending)
        for key, row in prior.get("pending", {}).items():
            if self.previous and row["source"] in settings:
                rows[self.previous.date()][key] = row

        for key, file in files.items():
            if file["app"] == "claude-code" and Path(file["path"]).name.casefold() == "memory.md":
                continue
            by_day = edits.get(key, {})
            for evidence in by_day.values():
                evidence.sort(key=lambda e: (e["time"], e["evidenceId"]))
            if key in unstable:
                for day, events in by_day.items():
                    if self.previous and file["source"] in stable and events[-1]["time"] <= self.previous:
                        continue
                    # The transcript proves a write, but the old hash cannot establish
                    # addition vs modification. Publish the references on the edit day.
                    if key in rows[day]:
                        rows[day][key]["evidence"] = _references(events)
                    else:
                        rows[day][key] = _change(file, "changed", events)
                    held = waiting.setdefault(key, {"source": file["source"], "dates": []})
                    held["dates"] = sorted(set(held["dates"]) | {day.isoformat()})
            before, after = old.get(key), current.get(key)
            delta = (file["source"] in stable and
                     (before or {}).get("sha256") != (after or {}).get("sha256"))
            if delta:
                assert self.previous
                kind = "deleted" if not after else "added" if not before else "modified"
                # A later sync timestamp must not count an already cited write again.
                deltas[key].append({"file": file, "kind": kind, "previous": self.previous.isoformat(),
                                    "observedAt": self.now.isoformat(),
                                    "writeDates": writes.get(key, {}).get("dates", [])})
            if defer and file["app"] == "claude-code":
                continue
            for observation in deltas.get(key, []):
                day = _delta_date(observation, by_day)
                change = _change(observation["file"], observation["kind"], by_day.get(day, []))
                rows[day][key] = _merge(rows[day].get(key), change)

            for day, evidence in by_day.items():
                if key in rows[day]:
                    rows[day][key]["evidence"] = _references(evidence)
                elif (not self.previous or day < self.previous.date() or key in deltas
                      or (file["source"] in baseline and evidence[0]["time"] <=
                          datetime.fromisoformat(baseline[file["source"]]))):
                    # Before coverage, or multiple days of writes between two observations:
                    # an edit alone cannot distinguish a creation from an overwrite.
                    rows[day][key] = _change(file, "changed", evidence)

        # A junction at changes/ or <year>/ can redirect writes even under a safe data root.
        parents = {destination / "changes" / str(d.year) for d in self.dates}
        for source in self.sources.values():
            protect_memory(source, [destination, *parents], context.paths)
        result: dict[date, list[Row]] = defaultdict(list)
        for day in sorted(self.dates):
            for app in sorted({source.app for source in self.sources.values()}):
                relative = Path("changes") / str(day.year) / f"{day}-{app}.json"
                record = _read(self.root / relative)
                if defer and app == "claude-code" and record is None:
                    self.deferred_dates.append(day.isoformat())
                    continue
                frozen = record is not None
                if record is None:
                    changes = [row for _, row in sorted(rows[day].items()) if row["app"] == app]
                    record = {"schemaVersion": VERSION, "date": day.isoformat(), "app": app, "changes": changes}
                if preview or (not frozen and day < today):
                    atomic_write_json(destination / relative, record)
                result[day].extend(record["changes"])
        snapshot: Row = {
            "schemaVersion": VERSION, "observedAt": self.now.isoformat(), "sources": settings,
            "files": current, "pending": rows[today],
        }
        if waiting:
            snapshot["unobservedWrites"] = waiting
        if defer:
            snapshot["deferredClaude"] = {
                "dates": sorted(day.isoformat() for day in self.dates),
                "baseline": baseline,
                "deltas": {k: v for k, v in deltas.items() if v[-1]["file"]["app"] == "claude-code"},
                "pending": {d.isoformat(): held for d, values in rows.items() if d < today
                            and (held := {k: r for k, r in values.items() if r["app"] == "claude-code"})},
            }
        atomic_write_json(destination / "snapshot.json", snapshot)
        return result


def memory_section(changes: list[Row], app: str | None) -> str:
    selected = [r for r in changes if app is None or r["app"] == app]
    if not selected:
        return ""
    selected.sort(key=lambda r: (not r["evidence"], r["app"], r["path"].casefold()))
    lines = ["", HEADING, ""]
    for row in selected[:MAX_LINES]:
        agent = AGENT_DISPLAY_NAMES[row["app"]]
        prefix = "" if app else agent + " "
        name = _plain(row["name"] or Path(row["path"]).name)
        project = f"［{_plain(row['project'])}］" if row["project"] else ""
        description = f"：{_plain(row['description'])}" if row["description"] else ""
        ids = dict.fromkeys(e["sessionId"] for e in row["evidence"])
        refs = "".join(f"（{agent} {sid}）" for sid in ids)
        lines.append(f"- {prefix}{LABELS[row['kind']]}「{name}」{project}{description}{refs}")
    if len(selected) > MAX_LINES:
        lines.append(f"- ほか{len(selected) - MAX_LINES}件")
    return "\n".join(lines) + "\n"
