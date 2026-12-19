"""Small, read-only context for diary generation. Context never receives evidence IDs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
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


class Reference(TypedDict):
    previousCarryovers: list[dict[str, str]]
    notes: str


@dataclass
class DiaryContext:
    carryovers: list[str]
    notes: list[str]
    limit: int

    def bounded(self, available: int) -> Reference:
        def length(value: object) -> int:
            return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

        carry: list[dict[str, str]] = []
        result: Reference = {"previousCarryovers": carry, "notes": ""}
        remaining = max(0, min(available, self.limit) - length(result))
        for n, text in enumerate(self.carryovers, 1):
            row = {"id": f"C{n}", "text": text}
            cost = length(row) + bool(carry)
            if cost <= remaining:
                carry.append(row)
                remaining -= cost
        parts = []
        for i, note in enumerate(self.notes):
            budget = remaining // (len(self.notes) - i)
            part = note[:budget]
            while part and length(part) - 2 > budget:
                part = part[:max(0, len(part) - (length(part) - 2 - budget))]
            parts.append(part)
            remaining = max(0, remaining - (length(part) - 2) - 4)
        result["notes"] = "\n\n".join(p for p in parts if p)
        return result


def diary_context(previous: str, dreams: str, actions: list[ActionNote], limit: int,
                  as_of: date | None = None) -> DiaryContext:
    summaries = [
        "\n".join([f"{a.title} ({a.status})", *a.goal_lines,
                   *([f"次に行うこと: {step}"] if (step := a.next_step_as_of(as_of)) else []),
                   *a.notes_as_of(as_of)])
        for a in actions
    ]
    parts = [redact(f"{label}\n{value}") for label, value in (
        ("前日の未解決のつまずき", "\n".join(line for line in notes_lines(previous, TROUBLE) if _unresolved(line))),
        ("記憶の候補・観察中の傾向", dreams),
        ("対応Action", "\n\n".join(summaries)),
    ) if value]
    return DiaryContext(previous_carry_texts(previous), parts, limit)
