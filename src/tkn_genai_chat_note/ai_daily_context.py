"""Small, read-only context for diary generation. Context never receives evidence IDs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import TypedDict

from .action_notes import ActionNote, notes_lines
from .ai_daily_text import redact
from .process_settings import MEMORY_STAGING, NotesSettings

CARRY = re.compile(r"^##\s+持ち越し\s*$")
TROUBLE = re.compile(r"^##\s+うまくいかなかったこと\s*$")
OPEN = re.compile(r"未解決|未完了|未対応|未確認|未修正|持ち越|できていない|判断待ち|保留|解決していない")


CLOSED = re.compile(r"未解決(?:では|で)ない|解決済み|解消済み|解決した|解消した|対応済み|確認済み|修正済み")
CITATIONS = re.compile(r"（(?:\[\[|Codex |Claude Code ).*?）\s*$")


def _unresolved(line: str) -> bool:
    text = CITATIONS.sub("", line)
    last_open = max((m.start() for m in OPEN.finditer(text)), default=-1)
    last_closed = max((m.start() for m in CLOSED.finditer(text)), default=-1)
    return last_open > last_closed


def previous_carry_texts(body: str) -> list[str]:
    """Strip the diary's bullet and trailing citations before comparing a proposed verbatim carryover."""
    claims = []
    for line in notes_lines(body, CARRY):
        text = CITATIONS.sub("", line.strip()).removeprefix("- ").strip()
        if text and text != "なし":
            claims.append(redact(re.sub(r"\\([\\\[\]*_~<>|#'\x60])", r"\1", text)))
    return claims


def dream_headings(notes: NotesSettings, as_of: date) -> str:
    """Only read the generated staging note. A later observation cannot inform a backfilled day."""
    if not notes.ai_memories:
        return ""
    folder = notes.folder("ai_memories")
    path = folder / MEMORY_STAGING
    if not path.resolve().is_relative_to(folder.resolve()) or not path.is_file():
        return ""
    titles = []
    selected = False
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return ""
    for line in lines:
        if line.startswith("## "):
            selected = line in {"## candidate", "## tendency"}
        elif selected and (m := re.fullmatch(r"- \[\[[^|\]]+\|([^\]]+)\]\].*（(\d{4})-W(\d{2})）", line)):
            try:
                if date.fromisocalendar(int(m[2]), int(m[3]), 7) < as_of:
                    titles.append(m[1])
            except ValueError:
                continue
    return "\n".join(titles)


def _length(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


@dataclass
class ActionBrief:
    """What the diary may read about one linked Action, already redacted."""

    heading: str
    description: str = ""
    next_step: str = ""
    goal: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)

    @classmethod
    def of(cls, action: ActionNote, as_of: date | None) -> ActionBrief:
        def lines(values: list[str]) -> list[str]:
            return redact("\n".join(values)).split("\n") if values else []

        return cls(redact(f"{action.title} ({action.status})"), redact(action.description),
                   redact(action.next_step_as_of(as_of)), lines(action.goal_lines), lines(action.notes_as_of(as_of)))


ACTIONS_TITLE = "対応Action"


def _cost(text: str) -> int:
    """Characters the text takes inside a JSON string."""
    return _length(text) - 2


def _introduced(briefs: list[ActionBrief], budget: int) -> tuple[list[ActionBrief], int]:
    """The Actions whose title and status fit, and the room that is left."""
    gap = _cost("\n\n")
    left = budget - _cost(ACTIONS_TITLE + "\n") + gap
    shown = []
    for brief in briefs:
        if (needed := _cost(brief.heading) + gap) <= left:
            shown.append(brief)
            left -= needed
    return shown, left


def overview_cost(briefs: list[ActionBrief], budget: int) -> int:
    """Room to hold for the introductions: up to two thirds of the budget, or the titles when they need more."""
    shown, left = _introduced(briefs, budget)
    if not shown:
        return 0
    titles = budget - left
    return max(titles, min(titles + sum(_cost(f": {b.description}") for b in shown if b.description), budget * 2 // 3))


def action_text(briefs: list[ActionBrief], budget: int) -> str:
    """Every Action's title, status and description first; what else fits follows in the order next step,
    Goal (Actions without a description first), record lines. Descriptions share one shorter length on a day
    with too many Actions."""
    def head(brief: ActionBrief, limit: int) -> str:
        text = brief.description
        if len(text) > limit:
            text = text[:limit - 1].rstrip("、, ") + "…" if limit > 1 else ""
        return f"{brief.heading}: {text}" if text else brief.heading

    shown, left = _introduced(briefs, budget)
    if not shown:
        return ""

    def extra(limit: int) -> int:
        return sum(_cost(head(b, limit)) - _cost(b.heading) for b in shown)

    low, high = 0, max(len(b.description) for b in shown)
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if extra(middle) <= left else (low, middle - 1)
    left -= extra(low)

    def admit(line: str) -> bool:
        nonlocal left
        if (needed := _cost(line) + _cost("\n")) > left:
            return False
        left -= needed
        return True

    steps = [[text] if b.next_step and admit(text := f"次に行うこと: {b.next_step}") else [] for b in shown]
    goals: list[list[str]] = [[] for _ in shown]
    for i in sorted(range(len(shown)), key=lambda i: bool(shown[i].description)):
        for line in shown[i].goal:
            if not admit(line):
                break
            goals[i].append(line)
    # The newest record lines of every Action come before the older ones of any.
    logs: list[list[str]] = [[] for _ in shown]
    waiting = {i: list(b.log) for i, b in enumerate(shown) if b.log}
    while waiting:
        for i in list(waiting):
            if admit(waiting[i][-1]):
                logs[i].insert(0, waiting[i].pop())
                if waiting[i]:
                    continue
            del waiting[i]
    return ACTIONS_TITLE + "\n" + "\n\n".join(
        "\n".join([head(b, low), *goals[i], *steps[i], *logs[i]]) for i, b in enumerate(shown))


class Reference(TypedDict):
    previousCarryovers: list[dict[str, str]]
    notes: str


@dataclass
class DiaryContext:
    carryovers: list[str]
    notes: list[str]
    limit: int
    actions: list[ActionBrief] = field(default_factory=list)

    def bounded(self, available: int) -> Reference:
        carry: list[dict[str, str]] = []
        result: Reference = {"previousCarryovers": carry, "notes": ""}
        remaining = max(0, min(available, self.limit) - _length(result))
        for n, text in enumerate(self.carryovers, 1):
            row = {"id": f"C{n}", "text": text}
            cost = _length(row) + bool(carry)
            if cost <= remaining:
                carry.append(row)
                remaining -= cost
        parts = []
        # The other notes leave room for the introductions of the Actions.
        needed = overview_cost(self.actions, remaining)
        reserved = max(needed, remaining // (len(self.notes) + 1)) if needed else 0
        for i, note in enumerate(self.notes):
            separators = 4 * (len(self.notes) - i)
            budget = max(0, remaining - reserved - separators) // (len(self.notes) - i)
            part = note[:budget]
            while part and _cost(part) > budget:
                part = part[:max(0, len(part) - (_cost(part) - budget))]
            parts.append(part)
            remaining = max(0, remaining - _cost(part) - 4) if part else remaining
        parts.append(action_text(self.actions, remaining))
        result["notes"] = "\n\n".join(p for p in parts if p)
        return result


def diary_context(previous: str, dreams: str, actions: list[ActionNote], limit: int,
                  as_of: date | None = None) -> DiaryContext:
    parts = [redact(f"{label}\n{value}") for label, value in (
        ("前日の未解決のつまずき", "\n".join(line for line in notes_lines(previous, TROUBLE) if _unresolved(line))),
        ("記憶の候補・観察中の傾向", dreams),
    ) if value]
    return DiaryContext(previous_carry_texts(previous), parts, limit, [ActionBrief.of(a, as_of) for a in actions])
