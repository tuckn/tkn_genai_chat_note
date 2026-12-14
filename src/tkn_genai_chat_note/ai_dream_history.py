"""One-week baton and decision window derived from memory frontmatter."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta

from .ai_dream_input import Row, week_name


def similar(left: str, right: str) -> bool:
    def grams(value: str) -> set[str]:
        value = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())
        return {value[i : i + 2] for i in range(max(1, len(value) - 1))}

    a, b = grams(left), grams(right)
    return len(a & b) / len(a | b) >= 0.75


def duplicate(candidate: Row, other: Row) -> bool:
    summary = change_summary(candidate)
    return (
        candidate["targetKind"] == other["targetKind"]
        and candidate["target"].replace("\\", "/").casefold() == other["target"].replace("\\", "/").casefold()
        and (
            similar(summary, change_summary(other))
            or ("proposedChangeSummary" in other and similar(summary, other["proposedChangeSummary"]))
        )
    )


def change_summary(row: Row) -> str:
    # Weekly records from v1 used a single text field.
    return str(row["changeSummary"] if "changeSummary" in row else row["text"])


def _reference(row: Row) -> Row:
    return {
        k: row[k]
        for k in ("id", "week", "targetKind", "target", "changeSummary", "expectedEffect", "text", "reason")
        if k in row
    }


def baton(
    monday: date, prior: Row, judgments: dict[str, Row], pending: list[Row], *, reviewed_on: date | None = None
) -> Row:
    items = []
    for section, prefix, first, second in (
        ("frictions", "PF", "pattern", "mechanism"),
        ("userInsights", "PU", "scope", "inference"),
    ):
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
            collected_now = reviewed_on is not None and monday <= when <= reviewed_on and event.get("week", "") <= prev
            if (in_prior_week or collected_now) and event["id"] not in checked_accepted:
                n = 1 + sum(r["id"].startswith("PA") for r in items)
                items.append(
                    {
                        "id": f"PA{n}",
                        "memoryId": event["id"],
                        "text": event["text"],
                        "target": event["target"],
                        "changeSummary": event["text"],
                    }
                )
            if in_window or recent_review:
                accepted.append(_reference(event))
        # Also honor recent actual decisions when backfilling an old week. An operator who
        # just rejected a task must not see it reissued by the same run.
        if event["status"] == "rejected" and (in_window or recent_review):
            rejected.append(_reference(event))
    waiting = [p for p in pending if p["week"] <= prev and p["id"] not in judgments]
    # Legacy weekly records may contain suggestions with no ID.
    waiting.extend(c for c in prior.get("candidates", []) if not c.get("proposalId"))
    return {"items": items, "rejected": rejected, "accepted": accepted, "pending": [_reference(p) for p in waiting]}


def adoption(
    monday: date,
    judgments: dict[str, Row],
    window: int,
    observed: list[str],
    *,
    open_candidates: int,
    reviewed_on: date | None = None,
) -> Row:
    weeks = sorted({w for w in observed if w <= week_name(monday)})[-window:]
    decisions = 0
    if weeks:
        year, week = map(int, weeks[0].split("-W"))
        start = date.fromisocalendar(year, week, 1)
        end = reviewed_on or monday + timedelta(weeks=1)
        decisions = sum(start <= date.fromisoformat(j["judgedAt"][:10]) <= end for j in judgments.values())
    return {
        "observedWeeks": weeks,
        "decisions": decisions,
        "openCandidates": open_candidates,
        "zeroAdoptionAlert": len(weeks) == window and open_candidates > 0 and not decisions,
    }
