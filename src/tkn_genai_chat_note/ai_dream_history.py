"""Proposal outcomes and the one-week reflection baton, as of the week being built."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

from .ai_dream_input import Row, week_name
from .runtime import PipelineError


def latest_judgments(path: Path) -> dict[str, Row]:
    latest = {}
    if path.is_file():
        # Split strictly on CRLF/LF so U+2028/U+0085 inside JSON strings stay within one record.
        for number, line in enumerate(re.split(r"\r\n|\n", path.read_text(encoding="utf-8")), 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                latest[event["id"]] = event
            except (ValueError, KeyError, TypeError) as exc:
                raise PipelineError(f"invalid judgment at {path}:{number}") from exc
    return latest


def similar(left: str, right: str) -> bool:
    def grams(value: str) -> set[str]:
        value = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())
        return {value[i:i + 2] for i in range(max(1, len(value) - 1))}

    a, b = grams(left), grams(right)
    return len(a & b) / len(a | b) >= .75


def duplicate(candidate: Row, other: Row) -> bool:
    summary = change_summary(candidate)
    return (candidate["targetKind"] == other["targetKind"]
            and candidate["target"].replace("\\", "/").casefold() == other["target"].replace("\\", "/").casefold()
            and (similar(summary, change_summary(other)) or
                 ("proposedChangeSummary" in other and similar(summary, other["proposedChangeSummary"]))))


def change_summary(row: Row) -> str:
    # Pending proposals and weekly records from v1 used a single text field.
    return str(row["changeSummary"] if "changeSummary" in row else row["text"])


def reviewed_summary(text: str, target: str) -> str:
    """Isolate the proposed edit from a checked task, including the original v1 format."""
    return re.sub(rf"^{re.escape(target)}\s*に\s*", "", text).partition("。効果：")[0]


def _reference(row: Row) -> Row:
    return {k: row[k] for k in ("id", "week", "targetKind", "target", "changeSummary", "expectedEffect",
                                "text", "reason") if k in row}


def baton(monday: date, prior: Row, judgments: dict[str, Row], pending: list[Row], *,
          reviewed_on: date | None = None) -> Row:
    items = []
    for section, prefix, first, second in (("frictions", "PF", "pattern", "mechanism"),
                                          ("userInsights", "PU", "scope", "inference")):
        for i, row in enumerate(prior.get(section, []), 1):
            item = {"id": f"{prefix}{i}"}
            if first in row and second in row:
                item.update({first: row[first], second: row[second], "text": f"{row[first]}：{row[second]}"})
            else:
                item["text"] = row["text"]
            items.append(item)
    prev = week_name(monday - timedelta(weeks=1))
    checked_accepted = set(prior.get("checkedAcceptedIds", []))
    rejected = []
    accepted = []
    for event in judgments.values():
        when = date.fromisoformat(event["judgedAt"][:10])
        in_window = monday - timedelta(weeks=8) <= when < monday + timedelta(days=7)
        recent_review = reviewed_on is not None and reviewed_on - timedelta(weeks=8) < when <= reviewed_on
        if event["status"] == "accepted":
            # Carry into PA immediately on the weekly run that collected the approval (e.g. Monday
            # running the just-closed week) as well as approvals recorded during the preceding week,
            # while graduating items already checked in the previous week's baton.
            in_prior_week = monday - timedelta(weeks=1) <= when < monday
            collected_now = (
                reviewed_on is not None
                and monday <= when <= reviewed_on
                and event.get("week", "") <= prev
            )
            if (in_prior_week or collected_now) and event["id"] not in checked_accepted:
                n = 1 + sum(r["id"].startswith("PA") for r in items)
                items.append({
                    "id": f"PA{n}",
                    "proposalId": event["id"],
                    "text": event["text"],
                    "target": event["target"],
                    "changeSummary": reviewed_summary(event["text"], event["target"]),
                })
            if in_window or recent_review:
                accepted.append(_reference(event))
        # Also honor recent actual decisions when backfilling an old week. An operator who
        # just rejected a task must not see it reissued by the same run.
        if event["status"] == "rejected" and (in_window or recent_review):
            rejected.append(_reference(event))
    waiting = [p for p in pending if p["week"] <= prev and p["id"] not in judgments]
    # Candidates retained on paper only (e.g. no target Action) also inform the immediate successor.
    waiting.extend(c for c in prior.get("candidates", []) if not c.get("proposalId"))
    return {"items": items, "rejected": rejected, "accepted": accepted,
            "pending": [_reference(p) for p in waiting]}


def adoption(monday: date, judgments: dict[str, Row], window: int, observed: list[str]) -> Row:
    end = monday + timedelta(weeks=1)
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    accepted = 0
    for event in judgments.values():
        when = date.fromisoformat(event["judgedAt"][:10])
        if end - timedelta(weeks=window) <= when <= end and event["status"] == "accepted":
            accepted += 1
        if end - timedelta(weeks=4) <= when <= end:
            counts[event["targetKind"]][event["status"]] += 1
    required_weeks = {week_name(monday - timedelta(weeks=i)) for i in range(window)}
    consecutive = required_weeks <= set(observed)
    def rates(c: Counter[str]) -> Row:
        return {**{s: c[s] for s in ("accepted", "rejected", "expired")},
                "adoptionRate": c["accepted"] / sum(c.values()) if c.total() else None}
    overall = sum(counts.values(), Counter[str]())
    return {"byKind": {"task": rates(overall)}, "byTargetKind": {k: rates(c) for k, c in counts.items()},
            "totals": rates(overall),
            "zeroAdoptionAlert": bool(consecutive and not accepted)}
