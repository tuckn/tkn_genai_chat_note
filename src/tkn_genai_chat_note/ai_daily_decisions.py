"""Validate request-local classifications before they can influence diary items."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from .ai_daily_input import DailyContractError, DailyInput
from .ai_daily_text import redact


@dataclass
class Decisions:
    verdicts: dict[str, str]
    changelog: set[str]
    false_positives: set[str]
    carry: dict[str, dict[str, Any]]
    audit: dict[str, Any]

    def allows_carry(self, item: dict[str, Any], ids: set[str], prior: dict[str, str], *, open_only: bool) -> bool:
        key = item["carryoverId"]
        if key is None:
            # A prior item cannot be relabelled as new just by omitting its link.
            text = "".join(item["text"].split()).rstrip("。")
            for old in prior.values():
                previous = "".join(old.split()).rstrip("。")
                if text == previous or (min(len(text), len(previous)) >= 8 and
                                        (previous in text or text in previous
                                         or SequenceMatcher(None, text, previous).ratio() >= 0.85)):
                    return False
            return True
        row = self.carry.get(key)
        return bool(row and row["status"] != "untouched" and not (open_only and row["status"] == "resolved")
                    and ids.intersection(row["evidenceIds"]))


def validate_decisions(data: dict[str, Any], request: DailyInput, counts: Counter[str]) -> Decisions:
    def canonical(ids: list[str]) -> list[str]:
        return list(dict.fromkeys(request.aliases[a].id for a in ids))

    verdicts: dict[str, str] = {}
    candidates = {a for a, e in request.aliases.items() if e.correction and e.role == "user"}
    for row in data["correctionChecks"]:
        key = row["evidenceId"]
        evidence = request.aliases.get(key)
        if key in verdicts or evidence is None or evidence.role != "user":
            raise DailyContractError("correctionChecks must cite distinct, dated user evidence")
        verdicts[key] = row["verdict"]
    if not candidates <= verdicts.keys():
        raise DailyContractError("missing correction checks")

    audit: dict[str, Any] = {"correctionVerdicts": {request.aliases[a].id: v for a, v in verdicts.items()}}
    blocked: dict[str, set[str]] = {}
    for name in ("discardedAsChangelog", "falsePositiveCorrections"):
        audit[name] = []
        blocked[name] = set()
        for row in data[name]:
            ids = row["evidenceIds"]
            reason = redact(" ".join(row["reason"].split()))[:120]
            if not reason or not ids or not all(a in request.aliases for a in ids):
                raise DailyContractError(f"{name} needs dated evidence and a reason")
            blocked[name].update(ids)
            audit[name].append({"reason": reason, "evidenceIds": canonical(ids)})
    false_positives = blocked["falsePositiveCorrections"]
    if any(request.aliases[a].role != "user" or verdicts.get(a, "false_positive") != "false_positive"
           for a in false_positives):
        raise DailyContractError("falsePositiveCorrections must cite user evidence and agree with verdicts")
    for alias, verdict in verdicts.items():
        if verdict == "false_positive" and alias not in false_positives:
            false_positives.add(alias)
            audit["falsePositiveCorrections"].append({"reason": "correctionChecks で誤検出と判定（理由未記載）",
                                                     "evidenceIds": canonical([alias])})
    for eid in sorted(request.task_candidates):
        audit["correctionVerdicts"][eid] = "false_positive"
        audit["falsePositiveCorrections"].append({"reason": "サブ呼び出しへの作業指示", "evidenceIds": [eid]})

    carry = {}
    audit["carryoverStatuses"] = []
    for row in data["carryoverStatuses"]:
        key = row["id"]
        if key in carry or key not in request.prior_carry:
            raise DailyContractError("duplicate or unknown carryover ID")
        ids = [a for a in row["evidenceIds"] if a in request.aliases]
        counts["discardedEvidenceIds"] += len(row["evidenceIds"]) - len(ids)
        status = row["status"] if ids else "untouched"
        ids = [] if status == "untouched" else ids
        carry[key] = {"status": status, "evidenceIds": ids}
        audit["carryoverStatuses"].append({"id": key, "status": status, "evidenceIds": canonical(ids)})
    if carry.keys() != request.prior_carry.keys():
        raise DailyContractError("classify every supplied previous carryover")
    return Decisions(verdicts, blocked["discardedAsChangelog"], false_positives, carry, audit)
