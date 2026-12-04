"""Resolve weekly tool evidence and bounded follow-up excerpts without writing digest caches."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from tkn_genai_chat_archiver.view import ArchiveError
from tkn_genai_chat_search.library import read_claude_code, read_codex

from .action_links import digest_context
from .ai_daily_input import compact
from .ai_daily_text import redact, redact_value
from .ai_dream_input import Row, WeekMetrics
from .chat_sources import LogFile, OpenSource, SourceReadError, conversation_files, open_sources
from .config import AppConfig
from .digests import DigestStore, _own_records, build_digest, evidence_id, raw_tool_error
from .path_text import PathText
from .vault_actions import normalize_name

Key = tuple[str, str, str]
RAW_EXCERPT_WINDOW = 1600


def active_action_paths(
    config: AppConfig, now: datetime, *, unreadable: list[str] | None = None
) -> set[str]:
    """Actions opened by a chat active in the last hour, irrespective of the reflection's week.

    When `unreadable` is passed, any unread chat source or recent log file is recorded there so
    callers can defer Action writes rather than assuming no active conversation opened the Action.
    """
    active: set[str] = set()
    if not config.chat_sources:
        return active
    context = digest_context(config, PathText(config.path_aliases))
    store = DigestStore(context, config.cache_root if config.digests.cache else None, read_only=True)
    since = now - timedelta(hours=1)
    try:
        scan = open_sources(config)
    except (OSError, ValueError, RuntimeError) as exc:
        if unreadable is not None:
            unreadable.append(f"chat_sources unreadable: {exc}")
        return active
    if unreadable is not None:
        for skipped in scan.skipped:
            if skipped.get("reason") != "disabled":
                unreadable.append(f"{skipped.get('source', 'source')}: {skipped.get('reason', 'unreadable')}")
    for source in scan.sources:
        try:
            logs = list(conversation_files(source, modified_since=since))
        except (OSError, ArchiveError, SourceReadError) as exc:
            if unreadable is not None:
                unreadable.append(f"{source.name}: {exc}")
            logs = []
        if unreadable is not None:
            for note in source.notes:
                unreadable.append(f"{source.name}: {note.get('reason', 'unreadable')}")
        for log in logs:
            digest, status = store.load(source, log)
            if status.startswith("unreadable"):
                if unreadable is not None:
                    unreadable.append(f"{source.name}/{log.relative_path}: {status}")
                continue
            session = (digest or {}).get("session") or {}
            times = [session.get("lastLocalTime"), session.get("updated"),
                     *(e["timestamp"] for e in session.get("toolEvents", []))]
            if any(since <= t <= now for value in times if value and (t := context.local(value))):
                active.update(normalize_name(t["path"]) for t in session["vaultTouches"]
                              if t["access"] in {"read", "edit"})
    return active


class WeekEvidence:
    def __init__(self, config: AppConfig, monday: date, stats: WeekMetrics, warnings: list[str]) -> None:
        self.config = config
        self.monday = monday
        self.warnings = warnings
        self.context = digest_context(config, PathText(config.path_aliases))
        self.cache = DigestStore(self.context, config.cache_root if config.digests.cache else None, read_only=True)
        self.locations: dict[Key, list[Row]] = defaultdict(list)
        self.open_sources_list: list[OpenSource] | None = None
        self.sources: list[tuple[OpenSource, LogFile]] | None = None
        self.events: dict[Key, list[Row]] = {}
        self.enabled = {(s.app, s.source_id) for s in config.chat_sources.values() if s.enabled}
        for row in stats.conversations:
            ref = row["sessionRef"]
            self.locations[ref["app"], ref["sourceId"], ref["sessionId"]].append(
                {**(row.get("digest") or {}), "subagents": row.get("subagentFiles", 0)})

    def _files(self) -> list[tuple[OpenSource, LogFile]]:
        if self.sources is None:
            scan = open_sources(self.config)
            self.warnings.extend(f"{s['source']}: {s['reason']}" for s in scan.skipped if s["reason"] != "disabled")
            self.open_sources_list = list(scan.sources)
            self.sources = [(s, log) for s in scan.sources for log in conversation_files(s)]
        return self.sources

    def _open_sources(self) -> list[OpenSource]:
        if self.open_sources_list is None:
            self._files()
        return self.open_sources_list or []

    def _cached(self, key: Key) -> Row | None:
        if not self.cache.root or key[:2] not in self.enabled:
            return None
        app, source_id, sid = key
        for rec in reversed(self.locations[key]):
            if not rec.get("relativePath"):
                continue
            log = LogFile("", app, source_id, rec["relativePath"], "main", "app", None)
            cached = self.cache.cached_version(log, rec.get("contentSha256", ""))
            session = (cached or {}).get("session")
            if isinstance(session, dict) and session.get("sessionRef", {}).get("sessionId") == sid:
                return session
        return None

    def _expected_shas(self, key: Key) -> set[str]:
        return {str(r["contentSha256"]) for r in self.locations[key] if r.get("contentSha256")}

    def _read_archived_by_sha(
        self,
        source: OpenSource,
        candidate_paths: list[str],
        expected_shas: set[str],
        session_id: str = "",
    ) -> tuple[bytes, str, str] | None:
        if not expected_shas or source.view is None:
            return None
        expanded: list[str] = []
        for path in candidate_paths:
            if not path:
                continue
            expanded.append(path)
            if path.endswith(".zst"):
                expanded.append(path[:-4])
            else:
                expanded.append(path + ".zst")
        if session_id:
            sid = session_id.casefold()
            for rel in source.view.relative_paths():
                if sid in rel.casefold() and "/subagents/" not in rel.casefold():
                    expanded.append(rel)
        for rel_path in dict.fromkeys(expanded):
            for version in reversed(source.view.versions(rel_path)):
                candidate_sha = version.content_sha256 or version.sha256
                if candidate_sha not in expected_shas:
                    continue
                try:
                    data = source.view.read_content(version)
                except ArchiveError as exc:
                    self.warnings.append(f"{rel_path}: unreadable archived version: {exc}")
                    continue
                sha = hashlib.sha256(data).hexdigest()
                if sha in expected_shas:
                    return data, sha, rel_path
        return None

    def _read_verified_bytes(
        self,
        source: OpenSource,
        log: LogFile,
        expected_shas: set[str],
        candidate_paths: set[str] | None = None,
        session_id: str = "",
    ) -> tuple[bytes, str, str] | None:
        """Read decoded transcript bytes matching the recorded SHA-256 when one is known."""
        if expected_shas and source.view is not None:
            archived = self._read_archived_by_sha(
                source, [log.relative_path, *sorted(candidate_paths or ())], expected_shas, session_id=session_id
            )
            if archived is not None:
                return archived
        try:
            data, sha = source.read(log)
        except (ArchiveError, SourceReadError) as exc:
            self.warnings.append(f"{log.relative_path}: unreadable: {exc}")
            return None
        if expected_shas and sha not in expected_shas:
            self.warnings.append(
                f"{log.relative_path}: recorded contentSha256 did not match current log; skipped"
            )
            return None
        return data, sha, log.relative_path

    def records(self, key: Key) -> list[Row]:
        if key in self.events:
            return self.events[key]
        rows: list[Row] = []
        expected_shas = self._expected_shas(key)
        try:
            session = self._cached(key)
            sessions = [session] if session else []
            sid = key[2].casefold()
            known_paths = {str(r["relativePath"]) for r in self.locations[key] if r.get("relativePath")}
            need_children = any(r.get("subagents") for r in self.locations[key])
            if not sessions or need_children:
                matched_main = bool(session)
                for source, log in self._files():
                    if (source.app, source.source_id) != key[:2]:
                        continue
                    if log.relative_path not in known_paths and sid not in log.relative_path.casefold():
                        continue
                    if session and log.kind != "subagent":
                        continue
                    digest: dict[str, Any] | None
                    if log.kind != "subagent" and expected_shas:
                        verified = self._read_verified_bytes(
                            source, log, expected_shas, known_paths, session_id=key[2]
                        )
                        if verified is None:
                            continue
                        data, sha, matched_path = verified
                        matched_log = LogFile(
                            log.source, log.app, log.source_id, matched_path, log.kind, log.location, log.modified_at
                        )
                        digest = build_digest(matched_log, data, sha, self.context, source.codex_titles)
                        matched_main = True
                    else:
                        digest, status = self.cache.load(source, log)
                        if status.startswith("unreadable"):
                            self.warnings.append(f"{sid}: {status}")
                    part = (digest or {}).get("session") or {}
                    if (part.get("sessionRef", {}).get("sessionId") == key[2]
                            or (log.kind == "subagent" and part.get("parentSessionId") == key[2])):
                        sessions.append(part)
                if not matched_main and expected_shas:
                    for source in self._open_sources():
                        if (source.app, source.source_id) != key[:2]:
                            continue
                        archived = self._read_archived_by_sha(
                            source, sorted(known_paths), expected_shas, session_id=key[2]
                        )
                        if archived is None:
                            continue
                        data, sha, matched_path = archived
                        kind = "rollout" if source.app == "codex" else "main"
                        matched_log = LogFile(
                            source.name, source.app, source.source_id, matched_path, kind, "archive", None
                        )
                        digest = build_digest(matched_log, data, sha, self.context, source.codex_titles)
                        part = (digest or {}).get("session") or {}
                        if part.get("sessionRef", {}).get("sessionId") == key[2]:
                            sessions.append(part)
                            break
            for part in sessions:
                rows.extend(self._dated(part))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            self.warnings.append(f"{key[2]}: {exc}")
        if not rows:
            self.warnings.append(f"{key[2]}: no readable evidence in this week")
        unique = {compact(row): row for row in rows}
        self.events[key] = sorted(unique.values(), key=lambda r: (r["time"], r["line"]))
        return self.events[key]

    def _raw_records(self, key: Key) -> tuple[list[Row], bool]:
        """Read un-truncated messages and tool events from verified source transcripts.

        Returns `(rows, had_mismatch)`: `had_mismatch` is True when the recorded SHA-256 could not
        be matched in a live/archived file, so callers must not substitute a modified transcript.
        """
        expected_shas = self._expected_shas(key)
        sid = key[2].casefold()
        known_paths = {str(r["relativePath"]) for r in self.locations[key] if r.get("relativePath")}
        rows: list[Row] = []
        matched_any_file = False
        verified_any_main = False

        def append_transcript(source: OpenSource, rel_path: str, data: bytes, sha: str) -> None:
            nonlocal verified_any_main
            parsed = (
                read_codex(data, rel_path, titles=source.codex_titles, detail=True)
                if source.app == "codex"
                else read_claude_code(data, rel_path, detail=True)
            )
            session = parsed.session
            if session is None or session.session_id != key[2]:
                return
            if source.app == "claude-code":
                session, _ = _own_records(session, source.app)
            verified_any_main = True
            raw_lines = re.split(rb"\r\n|\n", data)
            app, source_id, session_id = key
            for message in session.messages:
                stamp = self.context.local(message.timestamp or "")
                if not stamp or not self.monday <= stamp.date() < self.monday + timedelta(days=7):
                    continue
                text = redact(message.text or "")
                if not text.strip():
                    continue
                rows.append({
                    "role": message.role,
                    "evidenceId": evidence_id(app, source_id, session_id, sha, message.line_number),
                    "time": stamp.isoformat(),
                    "line": message.line_number,
                    "text": text,
                })
            for event in session.tool_events:
                stamp = self.context.local(event.timestamp or "")
                if not stamp or not self.monday <= stamp.date() < self.monday + timedelta(days=7):
                    continue
                succeeded = None if event.is_error is None else not event.is_error
                # Redact full strings BEFORE truncation so secrets crossing a length boundary never leak.
                args_text = redact(compact(event.arguments))[:300] if event.arguments is not None else ""
                full_error = raw_tool_error(raw_lines, event)
                error_text = redact(full_error)[:200] if full_error is not None else ""
                rows.append({
                    "role": "tool",
                    "evidenceId": evidence_id(app, source_id, session_id, sha, event.line_number),
                    "time": stamp.isoformat(),
                    "line": event.line_number,
                    "tool": redact(event.name),
                    "targets": [args_text] if args_text else [],
                    "succeeded": succeeded,
                    "errorSummary": error_text,
                })

        try:
            for source, log in self._files():
                if (source.app, source.source_id) != key[:2]:
                    continue
                if log.relative_path not in known_paths and sid not in log.relative_path.casefold():
                    continue
                if log.kind == "subagent":
                    continue
                matched_any_file = True
                verified = self._read_verified_bytes(
                    source, log, expected_shas, known_paths, session_id=key[2]
                )
                if verified is None:
                    continue
                data, sha, matched_path = verified
                append_transcript(source, matched_path, data, sha)
            if not verified_any_main and expected_shas:
                for source in self._open_sources():
                    if (source.app, source.source_id) != key[:2]:
                        continue
                    archived = self._read_archived_by_sha(
                        source, sorted(known_paths), expected_shas, session_id=key[2]
                    )
                    if archived is None:
                        continue
                    data, sha, matched_path = archived
                    append_transcript(source, matched_path, data, sha)
                    if verified_any_main:
                        break
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            self.warnings.append(f"{key[2]}: {exc}")
        if rows:
            unique = {compact(row): row for row in rows}
            return sorted(unique.values(), key=lambda r: (r["time"], r["line"])), False
        return [], bool(matched_any_file and expected_shas and not verified_any_main)

    def _dated(self, session: Row) -> list[Row]:
        rows = []
        for field, role in (("userRequests", "user"), ("assistantFinals", "assistant"),
                            ("assistantDayFinals", "assistant"), ("toolEvents", "tool")):
            for event in session.get(field, []):
                stamp = self.context.local(event.get("timestamp") or "")
                if not stamp or not self.monday <= stamp.date() < self.monday + timedelta(days=7):
                    continue
                row: Row = {"role": role, "evidenceId": event["evidenceId"], "time": stamp.isoformat(),
                            "line": event["line"]}
                if role == "tool":
                    row.update(tool=event["tool"], targets=event.get("targets", []), succeeded=event["succeeded"],
                               errorSummary=(event.get("errorPreview") or event.get("errorSummary", ""))[:200])
                else:
                    row["text"] = event["text"]
                rows.append(redact_value(row))
        return rows

    def top(self, stats: WeekMetrics) -> list[Row]:
        return [{"sessionId": key[2], "app": key[0], "sourceId": key[1], "score": score,
                 "tools": [r for r in self.records(key) if r["role"] == "tool"]}
                for key, score in stats.scores.most_common(5)]

    def excerpts(self, requests: list[Row], diaries: list[Row], limit: int) -> tuple[list[Row], int]:
        cited: dict[str, set[tuple[str, str | None]]] = defaultdict(set)
        for diary in diaries:
            for ref in diary["citations"]:
                cited[ref["sessionId"]].add((ref["app"], ref.get("sourceId")))
        excerpts: list[Row] = []
        refused = 0
        for req in requests:
            sid = req["sessionId"]
            if sid not in cited:
                refused += 1
                continue
            possible = {(app, src, sid) for app, src in self.enabled
                        if (app, src) in cited[sid] or (app, None) in cited[sid]}
            keys = sorted(possible.intersection(self.locations) or possible)
            if len(keys) != 1:
                self.warnings.append(f"{sid}: missing or ambiguous source for diary citation")
                refused += 1
                continue
            context = {"sessionId": sid, "reason": req["reason"]}
            terms = re.findall(r"[\w.-]{2,}", req["reason"].casefold())
            for key in keys:
                raw_rows, mismatched = self._raw_records(key)
                if mismatched:
                    continue
                rows = raw_rows or [r for r in self.records(key) if r["evidenceId"].startswith("/".join(key) + "@")]
                if not rows:
                    continue

                def relevance(index: int, rows: list[Row] = rows, terms: list[str] = terms) -> tuple[int, bool]:
                    row = rows[index]
                    material = compact(row).casefold()
                    return sum(term in material for term in terms), row.get("succeeded") is False

                def bounded_row(row: Row, terms: list[str] = terms) -> Row:
                    text = row.get("text")
                    if not isinstance(text, str) or len(text) <= RAW_EXCERPT_WINDOW:
                        return row
                    lower = text.casefold()
                    hit = next((pos for term in terms if (pos := lower.find(term)) >= 0), 0)
                    start = max(0, hit - RAW_EXCERPT_WINDOW // 3)
                    snippet = text[start : start + RAW_EXCERPT_WINDOW]
                    if start > 0:
                        snippet = "…" + snippet
                    if start + RAW_EXCERPT_WINDOW < len(text):
                        snippet = snippet + "…"
                    return {**row, "text": snippet}

                ranked = sorted(range(len(rows)), key=relevance, reverse=True)
                selected: dict[int, Any] = {}
                for index in ranked:
                    for i in (index, index - 1, index + 1):
                        if 0 <= i < len(rows) and i not in selected:
                            candidate = {**selected, i: bounded_row(rows[i])}
                            entry = {**context, "events": [candidate[j] for j in sorted(candidate)]}
                            if len(compact([*excerpts, entry])) <= limit:
                                selected[i] = candidate[i]
                    if len(selected) >= 12:
                        break
                if selected:
                    excerpts.append({**context, "events": [selected[j] for j in sorted(selected)]})
        return excerpts, refused
