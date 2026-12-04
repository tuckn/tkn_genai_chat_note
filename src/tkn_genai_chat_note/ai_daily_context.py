"""Small, read-only context for diary generation. Context never receives evidence IDs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from glob import escape
from pathlib import Path
from string import Formatter
from typing import TypedDict

from .ai_daily_text import redact
from .process_settings import AiDreamsLocation, VaultSettings
from .vault_actions import ActionNote, notes_lines

CARRY = re.compile(r"^##\s+持ち越し\s*$")
TROUBLE = re.compile(r"^##\s+うまくいかなかったこと\s*$")
LEARNING = re.compile(r"^##\s+残すべき学びの候補\s*$")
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


def dream_headings(vault: VaultSettings, as_of: date) -> str:
    """Match configured weekly paths, then select the latest ISO week closed before the diary."""
    if vault.root is None:
        return ""
    location = vault.ai_dreams or AiDreamsLocation()
    template = f"{location.dir}/{location.filename}"
    pattern = ""
    glob = ""
    seen: set[str] = set()
    for literal, key, _, _ in Formatter().parse(template):
        glob += escape(literal)
        pattern += re.escape(literal)
        if key:
            glob += "[0-9]*"
            # Repeated fields may use different zero padding. Verify the entire path below.
            pattern += r"\d+" if key in seen else rf"(?P<{key}>\d+)"
            seen.add(key)
    newest: tuple[date, Path] | None = None
    for path in vault.root.glob(glob):
        relative = path.relative_to(vault.root).as_posix()
        match = re.fullmatch(pattern, relative, re.IGNORECASE)
        if not match or not path.resolve().is_relative_to(vault.root.resolve()) or not path.is_file():
            continue
        fields = {k: int(v) for k, v in match.groupdict().items()}
        try:
            week_end = date.fromisocalendar(fields["isoyear"], fields["isoweek"], 7)
        except ValueError:
            continue
        if (template.format(**fields).casefold() == relative.casefold()
                and week_end < as_of and (newest is None or newest[0] < week_end)):
            newest = week_end, path
    if newest is None:
        return ""
    try:
        body = newest[1].read_text(encoding="utf-8-sig")
    except FileNotFoundError:  # Optional weekly note moved between listing and reading.
        return ""
    headings: list[str] = []
    for line in notes_lines(body, LEARNING):
        stripped = line.strip()
        if re.match(r"^#{3,6}\s+", stripped):
            text = stripped.lstrip("# ").strip()
        elif re.match(r"^[-*]\s+", stripped):
            text = stripped[2:].strip()
        else:
            continue
        if text and text != "なし":
            headings.append(text)
    return "\n".join(headings)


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
        "\n".join([f"{a.title} ({a.status})", *a.goal_lines, *a.notes_as_of(as_of)])
        for a in actions
    ]
    parts = [redact(f"{label}\n{value}") for label, value in (
        ("前日の未解決のつまずき", "\n".join(line for line in notes_lines(previous, TROUBLE) if _unresolved(line))),
        ("dreamsの候補見出し", dreams),
        ("対応Action", "\n\n".join(summaries)),
    ) if value]
    return DiaryContext(previous_carry_texts(previous), parts, limit)
