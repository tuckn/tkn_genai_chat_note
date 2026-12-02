"""Group the day's digests into work themes and allocate a bounded, request-local evidence set."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from .action_links import PASTED_TAG
from .ai_daily_context import DiaryContext
from .ai_daily_metrics import LOOKUP, REREAD_TIMES, activity_dates, broad_reason, lookup_failure, read_target
from .ai_daily_text import redact
from .digests import DigestContext

if TYPE_CHECKING:
    from .ai_dailies import DiaryItem


class DailyContractError(ValueError):
    """The day's input or output cannot support a valid diary."""


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def normalized(text: str) -> str:
    return " ".join(PASTED_TAG.sub("", text).split())


def _interactive(item: DiaryItem) -> bool:
    session = item.conversation.session
    return (session.get("originator") != "codex_exec"
            and any(not r.get("slashCommand") for r in session["userRequests"]))


def _parent_rank(child: DiaryItem, parent: DiaryItem) -> tuple[int, int, float] | None:
    a, b = child.conversation.session, parent.conversation.session
    cwd_a, cwd_b = a["cwd"], b["cwd"]
    same_folder = bool(cwd_a and cwd_b and (
        cwd_a == cwd_b or cwd_a.startswith(cwd_b + "/") or cwd_b.startswith(cwd_a + "/")))
    same_repo = bool(a["repo"] and a["repo"] == b["repo"] and (not cwd_a or not cwd_b))
    same_action = bool(set(child.actions()).intersection(parent.actions()))
    if not (same_folder or same_repo or same_action):
        return None
    bounds = [i.day[k] for i in (child, parent) for k in ("firstLocalTime", "lastLocalTime")]
    if not all(bounds):
        if same_action and (same_folder or same_repo):
            return int(same_action), int(same_folder), float("-inf")
        return None
    start, end, other_start, other_end = map(datetime.fromisoformat, bounds)
    gap = max(0.0, (start - other_end).total_seconds(), (other_start - end).total_seconds())
    if gap > 3600:
        return None
    return int(same_action), int(same_folder), -gap


def work_groups(items: list[DiaryItem]) -> list[list[DiaryItem]]:
    parents = [item for item in items if _interactive(item)]
    groups = {p.conversation.key: [p] for p in parents}
    orphaned: dict[str, list[DiaryItem]] = {}
    for item in items:
        if _interactive(item):
            continue
        ranked = [(rank, p) for p in parents if (rank := _parent_rank(item, p)) is not None]
        if ranked:
            parent = max(ranked, key=lambda pair: pair[0])[1]
            groups[parent.conversation.key].append(item)
        else:
            session = item.conversation.session
            orphaned.setdefault(session["cwd"] or session["repo"] or "", []).append(item)
    return [*groups.values(), *orphaned.values()]


@dataclass(frozen=True, eq=False)
class Evidence:
    """One input record. Multiple tool executions can share a transcript line and its canonical ID."""
    id: str
    citation: str
    role: str
    text: str
    correction: bool
    priority: int
    app: str
    session: int
    line: int
    auxiliary: bool
    raw_text: str = ""


@dataclass
class DailyInput:
    payload: dict[str, Any]
    aliases: dict[str, Evidence]
    actions: set[str]
    prior_carry: dict[str, str]
    groups_by_alias: dict[str, int]
    subcall_aliases: set[str]
    parent_citations: dict[int, str]
    subcall_chars: int
    task_candidates: set[str]
    group_actions: dict[int, set[str]] = field(default_factory=dict)


@dataclass
class _Hotspot:
    kind: str
    target: str
    example: Evidence
    count: int
    detail: dict[str, Any]


def _lookup_hotspots(lookups: list[tuple[Evidence, dict[str, Any]]], context: DigestContext,
                     reads: dict[str, _Hotspot]) -> list[_Hotspot]:
    spots = []
    lines = [e.line for e, _ in lookups]
    for evidence, record in lookups:
        target = next(iter(record["targets"]), "")
        if kind := lookup_failure(record):
            detail: dict[str, Any] = {"failureKind": kind, "errorSummary": redact(record.get("errorSummary", ""))}
            # Calls issued alongside the failed one are not subsequent exploration.
            after = record.get("resultLine") or evidence.line
            following = bisect_right(lines, after)
            if following < len(lookups):
                next_record = lookups[following][1]
                if next_record["targets"]:
                    detail["nextLookup"] = redact(normalized(next_record["targets"][0]))[:200]
                    detail["nextLookupLine"] = next_record["line"]
            spots.append(_Hotspot("readFailure", target, evidence, 1, detail))
        if reason := broad_reason(record):
            spots.append(_Hotspot("broadScan", target, evidence, 1, {"reason": reason}))
        if path := read_target(record, context):
            if path not in reads:
                reads[path] = _Hotspot("reread", target, evidence, 0, {})
            reads[path].count += 1
    return spots


def _evidence(item: DiaryItem, day: str, context: DigestContext, session_number: int,
              hotspots: list[_Hotspot]) -> list[Evidence]:
    conversation = item.conversation
    only_day = activity_dates(conversation, context) == [day]
    candidates = set(item.day["correctionCandidates"])
    entries = []
    reads: dict[str, _Hotspot] = {}
    for digest in (conversation.digest, *conversation.subagents):
        lookups = []
        session = digest["session"]
        human = digest is conversation.digest and _interactive(item)
        replies = [*session["assistantFinals"], *session.get("assistantDayFinals", [])]
        candidate_lines = {r["line"] for r in session["userRequests"] if r["evidenceId"] in candidates}
        preceding = {max((r["line"] for r in replies if r["line"] < line), default=0) for line in candidate_lines}
        for role, records in (("user" if human else "task", session["userRequests"]),
                              ("assistant", replies), ("tool", session["toolEvents"])):
            for record in records:
                local = context.local(record.get("timestamp") or "")
                on_day = local.date().isoformat() == day if local else only_day
                if not on_day or record.get("slashCommand"):
                    continue
                eid = record["evidenceId"]
                correction = eid in candidates and role == "user"
                if role == "tool":
                    text = " ".join([record["tool"], *record["targets"], record.get("failureKind") or ""])
                    priority = 1 if record.get("failureKind") and not lookup_failure(record) else 5
                else:
                    text = record["text"]
                    priority = {"user": 2, "assistant": 3, "task": 4}[role]
                if role == "assistant" and record["line"] in preceding:
                    priority = 1
                raw = redact(PASTED_TAG.sub("", text))[:1000]
                evidence = Evidence(eid, item.evidence, role, redact(normalized(text))[:1000],
                                    correction, 0 if correction else priority, item.app, session_number,
                                    record["line"], not human, raw)
                entries.append(evidence)
                if role == "tool" and record["category"] in LOOKUP:
                    lookups.append((evidence, record))
        hotspots.extend(_lookup_hotspots(sorted(lookups, key=lambda pair: pair[0].line), context, reads))
    hotspots.extend(read for read in reads.values() if read.count >= REREAD_TIMES)
    return entries


def _rank_hotspots(
    groups: list[list[_Hotspot]], context: DigestContext,
) -> tuple[dict[Evidence, list[dict[str, Any]]], set[Evidence]]:
    # Aggregate within the parent work, then take the day's three largest examples per kind.
    # Keep distinct diagnostics separate even when a tool reported the same generic failure kind.
    ranked: list[_Hotspot] = []
    duplicates: set[Evidence] = set()
    for group in groups:
        merged: dict[tuple[str, str, str], _Hotspot] = {}
        for spot in group:
            diagnostic = spot.detail.get("failureKind", "")
            if not diagnostic or diagnostic == "other" or not spot.target:
                diagnostic = compact({k: v for k, v in spot.detail.items()
                                      if k not in {"nextLookup", "nextLookupLine"}})
            key = (spot.kind, context.paths.text(spot.target), diagnostic)
            if key in merged:
                merged[key].count += spot.count
                if spot.kind == "readFailure":
                    duplicates.add(spot.example)
            else:
                merged[key] = spot
        ranked.extend(merged.values())
    examples: dict[Evidence, list[dict[str, Any]]] = {}
    for kind in ("readFailure", "reread", "broadScan"):
        top = sorted((s for s in ranked if s.kind == kind), key=lambda s: -s.count)[:3]
        for spot in top:
            examples.setdefault(spot.example, []).append({
                "kind": kind, "target": redact(spot.target)[:200], "count": spot.count, **spot.detail,
            })
    return examples, duplicates.difference(examples)


def _ordered_evidence(candidates: list[list[Evidence]], examples: dict[Evidence, list[dict[str, Any]]],
                      duplicates: set[Evidence], *, auxiliary: bool) -> list[tuple[int, Evidence]]:
    """Reserve corrections and one anchor per parent, then share each priority level across groups."""
    levels: dict[int, list[tuple[int, deque[Evidence]]]] = {}
    for i, group in enumerate(candidates):
        rows = [e for e in group if e.auxiliary == auxiliary and e not in duplicates]
        if not rows:
            continue
        anchor = next((e for e in rows if e.role == "user"), rows[0])
        queues: dict[int, deque[Evidence]] = {}
        for e in rows:
            level = e.priority + 1
            if e.correction:
                level = -1
            elif e is anchor and not auxiliary:
                level = 0
            elif e in examples:
                level = 1
            queues.setdefault(level, deque()).append(e)
        for level, queue in queues.items():
            levels.setdefault(level, []).append((i, queue))
    result = []
    for level in sorted(levels):
        active = deque(levels[level])
        while active:
            i, queue = active.popleft()
            result.append((i, queue.popleft()))
            if queue:
                active.append((i, queue))
    return result


def prepare_input(day: date, items: list[DiaryItem], context: DigestContext, reference: DiaryContext,
                  summary: dict[str, Any], limit: int, *, scope: str, prompt_chars: int,
                  day_items: list[DiaryItem], agent: str | None = None) -> DailyInput:
    groups: list[dict[str, Any]] = []
    candidates: list[list[Evidence]] = []
    hotspots: list[list[_Hotspot]] = []
    actions: set[str] = set()
    wanted = {item.conversation.key for item in items}
    parents: dict[int, str] = {}
    has_parent = any(_interactive(item) for item in day_items)
    for members in work_groups(day_items):
        # A late subcall may belong to a parent already covered by an edited note. Keep its
        # theme, but only newly arrived lines may supply the evidence for an addition.
        selected = [(index, member) for index, member in enumerate(members) if member.conversation.key in wanted]
        if not selected:
            continue
        first = members[0]
        stems = sorted({redact(name) for member in [first, *(m for _, m in selected)] for name in member.actions()})
        actions.update(stems)
        interactive = _interactive(first)
        if interactive:
            parents[len(groups)] = redact(first.evidence)
        groups.append({"interactive": interactive, "theme": first.title() if interactive else "関連するサブ呼び出し",
                       "folder": redact(first.conversation.session["repo"]), "actions": stems,
                       "subcalls": sum(1 for i, _ in selected if i or not interactive), "evidence": []})
        group_hotspots: list[_Hotspot] = []
        candidates.append([e for index, member in selected
                           for e in _evidence(member, day.isoformat(), context, index, group_hotspots)])
        hotspots.append(group_hotspots)
    examples, duplicates = _rank_hotspots(hotspots, context)

    visible = set(parents)
    payload: dict[str, Any] = {"date": day.isoformat(), "scope": scope, "metrics": summary,
                               "workGroups": [groups[i] for i in sorted(visible)], "referenceOnly": {}}
    if agent:
        payload["agent"] = agent
    ref = reference.bounded((limit - len(compact(payload))) // 3)
    payload["referenceOnly"] = ref
    size = len(compact(payload))
    if size >= limit:
        raise DailyContractError("day metadata exceeds max_input_chars")
    aliases: dict[str, Evidence] = {}
    groups_by_alias: dict[str, int] = {}
    subcall_aliases: set[str] = set()
    subcall_chars = 0
    # An append may contain only new subprocesses. In that case include the fixed prompt in
    # the 20% denominator; an orphan envelope alone could otherwise exhaust the entire share.
    primary_rows = _ordered_evidence(candidates, examples, duplicates, auxiliary=False)
    overhead = 0 if primary_rows else prompt_chars

    def admit(i: int, evidence: Evidence, ceiling: int) -> bool:
        nonlocal size, subcall_chars
        alias = f"e{len(aliases) + 1}"
        row: dict[str, Any] = {"id": alias, "role": evidence.role, "text": evidence.text, "app": evidence.app,
                               "session": evidence.session, "line": evidence.line}
        if evidence.correction:
            row["correctionCandidate"] = True
        if evidence.auxiliary:
            row["subcall"] = True
        if evidence in examples:
            row["hotspots"] = examples[evidence]
        added = len(compact(row)) + bool(groups[i]["evidence"])
        if i not in visible:
            added += len(compact(groups[i])) + bool(visible)
        room = ceiling - size
        if evidence.auxiliary and has_parent:
            room = min(room, (size + overhead - 5 * subcall_chars) // 4)
            if added > room:
                keep = len(evidence.text) - (added - room)
                if keep < 16:
                    return False
                shortened = evidence.text[:keep]
                added -= len(compact(evidence.text)) - len(compact(shortened))
                evidence = replace(evidence, text=shortened)
                row["text"] = shortened
        if added > room:
            return False
        if evidence.auxiliary:
            subcall_chars += added
            subcall_aliases.add(alias)
        visible.add(i)
        groups[i]["evidence"].append(row)
        groups_by_alias[alias] = i
        aliases[alias] = evidence
        size += added
        return True

    child_rows = _ordered_evidence(candidates, examples, duplicates, auxiliary=True)
    deferred = []
    for i, e in primary_rows:
        ceiling = limit if e.correction or not child_rows else limit * 4 // 5
        if not admit(i, e, ceiling):
            if e.correction:
                raise DailyContractError("correction candidates exceed max_input_chars")
            deferred.append((i, e))
    for i, e in child_rows:
        admit(i, e, limit)
    for i, e in deferred:
        admit(i, e, limit)
    if not aliases:
        raise DailyContractError("no dated evidence fits the diary input")
    indices = sorted(visible)
    payload["workGroups"] = [groups[i] for i in indices]
    index = {old: new for new, old in enumerate(indices)}
    return DailyInput(payload, aliases, actions, {r["id"]: r["text"] for r in ref["previousCarryovers"]},
                      {a: index[i] for a, i in groups_by_alias.items()}, subcall_aliases,
                      {index[i]: name for i, name in parents.items()}, subcall_chars,
                      {eid for item in items if not _interactive(item) for eid in item.day["correctionCandidates"]},
                      {index[i]: set(groups[i]["actions"]) for i in indices})
