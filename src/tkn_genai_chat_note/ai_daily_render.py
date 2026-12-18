"""Render validated items, preserving complete citations when the diary reaches its page limit."""

from __future__ import annotations

import re
from typing import Any

from .ai_daily_generation import Extraction
from .ai_daily_input import DailyContractError
from .ai_daily_text import SECTIONS, redact


def _plain(value: str) -> str:
    return re.sub(r"[\\\[\]*~<>|\x60#]|(?<!\w)_|_(?!\w)", r"\\\g<0>", redact(value))


def item_line(entry: dict[str, Any]) -> str:
    text = _plain(entry["text"])
    if quote := entry["userQuote"]:
        while quote.startswith("「「") and quote.endswith("」」"):
            quote = quote[1:-1]
        quoted = _plain(quote)
        literal = quoted if quote.startswith("「") and quote.endswith("」") else f"「{quoted}」"
        text = f"{literal} — {text}"
    # Keep representative references on paper; validation.json retains every supporting digest line.
    citations = entry["citations"][:2]
    supporting = entry.get("evidenceCitations") or citations
    if len("、".join(citations)) > 70 and not (
            len(citations) == 2 and citations[0] not in supporting and citations[1] in supporting):
        citations = citations[:1] if citations and citations[0] in supporting else supporting[:1]
    refs = [*(f"[[{action}]]" for action in entry["actions"][:1]), *citations]
    return f"- {text}（{'、'.join(refs)}）"


def diary_page(extraction: Extraction, summary: dict[str, Any], daily_stem: str | None, limit: int, *,
               actions: bool = True) -> tuple[str, str]:
    rules = summary["actionRules"]
    work = rules["startedWithWork"]
    stats = (f"- 統計：資料探し {summary['lookups']}回（読込失敗 {sum(summary['readFailures'].values())}"
             f"・再検索 {summary['repeatedSearches']}・再読 {summary['rereadFiles']}・広走査 {summary['broadScans']}）"
             f"／拒否 {summary['rejections']}・確定訂正 {sum(extraction.checks.values())}件")
    if actions:
        stats += f"／Action事前読込 {rules['readActionBeforeWork']}/{work}・記録 {rules['recordedInNotes']}/{work}"
    chosen: dict[str, list[str]] = {s: [] for s in SECTIONS}
    published: set[tuple[str, int]] = set()

    def body() -> str:
        lines = [f"本人のDaily：[[{redact(daily_stem)}]]", ""] if daily_stem else []
        for section in SECTIONS:
            content = chosen[section]
            if section == SECTIONS[2]:
                content = [*content, stats]
            lines.extend([f"## {section}", "", *(content or ["なし"]), ""])
        return "\n".join(lines).rstrip() + "\n"

    def take(section: str, entry: dict[str, Any]) -> None:
        line = item_line(entry)
        if line not in chosen[section]:
            chosen[section].append(line)
            if len(body()) > limit:
                chosen[section].pop()
            elif "index" in entry:
                published.add((section, entry["index"]))

    done, success, trouble, lessons, carry = SECTIONS
    themes = extraction.sections[done][:6]
    for entry in themes[:4]:
        take(done, entry)
    if len(chosen[done]) < len(themes[:4]):
        # Long Action stems or quotes need not displace a whole theme. Keep its session citation.
        chosen[done].clear()
        published.clear()
        for entry in themes[:4]:
            fallback_citations = entry.get("evidenceCitations") or entry["citations"]
            take(done, {**entry, "actions": [], "userQuote": "", "citations": fallback_citations[:1]})
    # Give the other sections space in rounds before spending the remainder on extra detail.
    quotas = {trouble: 3, lessons: 2, carry: 2, success: 1}
    quiet = not (sum(summary["readFailures"].values()) or summary["rereadFiles"]
                 or summary["broadScans"] or summary["rejections"])
    candidates = extraction.sections.copy()
    if quiet:
        candidates[trouble] = candidates[trouble][:2]
    for n in range(max(quotas.values())):
        for section, quota in quotas.items():
            entries = candidates[section]
            if n < quota and n < len(entries):
                take(section, entries[n])
    for section, quota in quotas.items():
        for entry in candidates[section][quota:]:
            take(section, entry)
    for entry in themes[4:]:
        take(done, entry)
    if any(extraction.sections.values()):
        if not any(chosen.values()):
            raise DailyContractError("no complete cited item fits max_output_chars")
    elif len(body()) > limit:
        raise DailyContractError("diary exceeds max_output_chars")
    description = extraction.description
    if not extraction.description_sources <= published:
        # The page budget or validation removed a source of the overview. Summarize the printed page.
        topics = [section for section in SECTIONS[1:] if chosen[section]]
        detail = "、".join(topics) or "資料探しとActionの統計"
        description = f"当日の会話から作業テーマ{len(chosen[done])}件を取り上げ、{detail}を記録した。"
    return body(), description


def diary_body(extraction: Extraction, summary: dict[str, Any], daily_stem: str | None, limit: int) -> str:
    """Render just the body, including from a saved extraction predating description source indices."""
    return diary_page(extraction, summary, daily_stem, limit)[0]
