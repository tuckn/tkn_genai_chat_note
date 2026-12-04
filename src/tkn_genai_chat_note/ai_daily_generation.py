"""One structured daily extraction with request-local evidence, a verified cache and a usage journal."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from importlib.resources import files
from pathlib import Path
from typing import Any

from tkn_genai_bridge import GenerationRequest, OutputValidationError
from tkn_genai_bridge.validation import prepare_validator, validate_output

from .ai_daily_decisions import validate_decisions
from .ai_daily_input import DailyContractError, DailyInput, compact
from .ai_daily_text import SECTIONS, redact, redact_value
from .api_inference import ApiClient
from .generation_usage import usage_totals
from .inference import InferenceExecutionError, invoke_structured
from .process_settings import AiDailiesProcessSettings
from .runtime import InferenceConfig, atomic_write_json
from .usage_records import UsageJournal

COUNTS = ("discardedEvidenceIds", "discardedItems", "discardedQuotes", "discardedActions", "unverifiedQuotesLeaked")
CORRECTION_CLAIM = re.compile(r"(?:本人(?:から|に|が|の)[^。、]{0,16}(?:訂正|否定)|(?:訂正|否定)され)")


@dataclass
class Extraction:
    sections: dict[str, list[dict[str, Any]]]
    checks: dict[str, bool]
    model: str
    description: str
    description_sources: set[tuple[str, int]] = field(default_factory=set)
    audit: dict[str, Any] = field(default_factory=dict)


def _trim_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    cut = value[:limit]
    sentence_end = cut.rfind("。")
    if sentence_end >= limit // 2:
        return cut[: sentence_end + 1]
    return cut[: limit - 1].rstrip("、, ") + "…"


def _description(value: str, sections: dict[str, list[dict[str, Any]]]) -> str:
    overview = redact(" ".join(value.split()))
    if len(overview) > 140 or "[[" in overview or any(mark in overview for mark in '「」『』“”‘"'):
        raise DailyContractError("description must be a short, plain overview without quotations")
    key = re.sub(r"\W", "", overview)
    if not key:
        raise DailyContractError("description needs a nonempty overview")
    for entries in sections.values():
        for entry in entries:
            item = re.sub(r"\W", "", entry["text"])
            if key == item or (min(len(item), len(key)) >= 20 and
                               (item in key or key in item or SequenceMatcher(None, key, item).ratio() >= 0.85)):
                raise DailyContractError("description repeats a diary item; summarize the day's themes and friction")
    return overview


def validate(data: dict[str, Any], request: DailyInput, schema: dict[str, Any],
             counts: Counter[str], model: str) -> Extraction:
    validator = prepare_validator(GenerationRequest(prompt="validate", output_schema=schema))
    validate_output(data, validator)
    decisions = validate_decisions(data, request, counts)
    raw_items = sum(len(entries) for entries in data["sections"].values())
    sources = {(r["section"], r["index"]) for r in data["descriptionSources"]}
    if any(not 1 <= i <= len(data["sections"][name]) for name, i in sources) or (raw_items and not sources):
        raise DailyContractError("descriptionSources must identify the body items summarized (indices start at 1)")
    sections: dict[str, list[dict[str, Any]]] = {}
    seen_work: set[str] = set()
    for name in SECTIONS:
        entries = []
        # One work theme may have dozens of subprocesses. Keep a representative child-only
        # item only if the group's parent work has not already supplied an entry.
        child_only: list[tuple[set[int], dict[str, Any]]] = []
        represented: set[int] = set()
        for index, item in enumerate(data["sections"][name], 1):
            ids = [a for a in item["evidenceIds"] if a in request.aliases]
            counts["discardedEvidenceIds"] += len(item["evidenceIds"]) - len(ids)
            evidence = [request.aliases[a] for a in dict.fromkeys(ids)]
            text = redact(" ".join(item["text"].split()))
            # Only the separate, verified field can introduce a literal quotation into the diary.
            if not evidence or not text or any(mark in text for mark in '「」『』“”‘"'):
                counts["discardedItems"] += 1
                counts["discardedQuotes"] += bool(item.get("userQuote"))
                continue
            human = {a for a in ids if request.aliases[a].role == "user"}
            confirmed = {a for a in human if decisions.verdicts.get(a) == "confirmed"}
            lesson_support = {a for a in human - decisions.false_positives
                              if decisions.verdicts.get(a) != "insufficient"}
            if (set(ids) <= decisions.changelog
                    or not decisions.allows_carry(item, set(ids), request.prior_carry, open_only=name == SECTIONS[4])
                    or (bool(CORRECTION_CLAIM.search(text)) and not confirmed)
                    or (name == SECTIONS[3] and (not lesson_support or item["basis"] in {"request", "handoff", "scope"}
                                                 or (item["basis"] == "correction" and not confirmed)))):
                counts["discardedItems"] += 1
                counts["discardedQuotes"] += bool(item.get("userQuote"))
                continue
            raw_quote = (item.get("userQuote") or "").strip()
            quote = "" if ("\n" in raw_quote or "\r" in raw_quote) else raw_quote
            quote_ids = lesson_support if name == SECTIONS[3] else confirmed if name != SECTIONS[0] else set()
            if raw_quote and (not quote or len(quote) > 120 or redact(quote) != quote or "[REDACTED]" in quote
                              or not any(quote in (request.aliases[a].raw_text or request.aliases[a].text)
                                         for a in quote_ids)):
                counts["discardedQuotes"] += 1
                quote = ""
            item_groups = {request.groups_by_alias[a] for a in ids}
            allowed_actions = (
                {act for g in item_groups for act in request.group_actions.get(g, ())}
                if request.group_actions else request.actions
            )
            actions = [s for s in item.get("actions", []) if s in allowed_actions]
            counts["discardedActions"] += len(item.get("actions", [])) - len(actions)
            evidence_citations = list(dict.fromkeys(redact(e.citation) for e in evidence))
            entry: dict[str, Any] = {
                "text": _trim_text(text, 120), "userQuote": quote, "actions": list(dict.fromkeys(actions)),
                "evidenceIds": [e.id for e in evidence],
                "citations": list(evidence_citations),
                "evidenceCitations": evidence_citations,
                "index": index, "carryoverId": item["carryoverId"],
            }
            if name == SECTIONS[0]:
                parents = [request.parent_citations[g] for g in sorted(item_groups) if g in request.parent_citations]
                entry["citations"] = list(dict.fromkeys([*parents, *entry["citations"]]))
                if request.subcall_aliases.issuperset(ids):
                    child_only.append((item_groups, entry))
                    continue
                represented.update(item_groups)
            entries.append(entry)
        for groups, entry in child_only:
            if groups <= represented:
                counts["discardedItems"] += 1
            else:
                entries.append(entry)
                represented.update(groups)
        sections[name] = []
        for entry in entries:
            if name in SECTIONS[:2]:
                if entry["text"] in seen_work:
                    counts["discardedItems"] += 1
                    continue
                seen_work.add(entry["text"])
            sections[name].append(entry)
    if request.payload["scope"] == "addition" and not sections[SECTIONS[0]]:
        raise DailyContractError("addition needs a cited work theme")
    if not any(sections.values()) and not (
            request.payload["scope"] == "day" and raw_items == 0 and decisions.changelog):
        raise DailyContractError("no valid items with same-day evidence")
    used_quotes: set[str] = set()
    for name in (SECTIONS[3], SECTIONS[2], SECTIONS[1], SECTIONS[4]):
        for entry in sections[name]:
            key = entry["userQuote"].strip("「」").strip()
            if key and key in used_quotes:
                entry["userQuote"] = ""
                counts["discardedQuotes"] += 1
            used_quotes.add(key)
    checks = {eid: v == "confirmed" for eid, v in decisions.audit["correctionVerdicts"].items()}
    return Extraction(sections, checks, model, _description(data["description"], sections), sources, decisions.audit)


@dataclass(frozen=True)
class DailyProfile:
    schema: dict[str, Any]
    instructions: str
    repair: str
    metadata: str

    @classmethod
    def load(cls, language: str, process: str = "ai-dailies") -> DailyProfile:
        folder = files("tkn_genai_chat_note").joinpath("profiles", process, language)

        def read(name: str) -> str:
            return folder.joinpath(name).read_text(encoding="utf-8")

        return cls(json.loads(read("output.schema.json")), read("prompt.md"), read("repair-prompt.md"),
                   read("profile.json"))

    def prompt(self, body: str, error: str = "") -> str:
        retry = "\n" + self.repair + "\n検証エラー: " + error[:160] if error else ""
        return self.instructions + retry + "\n" + body

    def payload_limit(self, settings: AiDailiesProcessSettings) -> int:
        # Reserve room for the one repair so both calls can see precisely the same evidence.
        return settings.max_input_chars - len(self.prompt("", "x" * 160))


@dataclass
class DailyGeneration:
    config: InferenceConfig
    run_root: Path
    cache_root: Path | None
    day: date
    profile: DailyProfile
    settings: AiDailiesProcessSettings
    api: ApiClient | None
    agent_slug: str | None = None
    counts: Counter[str] = field(default_factory=Counter)
    records: list[dict[str, Any]] = field(default_factory=list)
    calls: int = 0
    hits: int = 0

    def stats(self) -> dict[str, Any]:
        return {"modelCalls": self.calls, "cacheHits": self.hits, "usage": usage_totals(self.records),
                **{k: self.counts[k] for k in COUNTS}}

    def generate(self, request: DailyInput, scope: str) -> Extraction:
        day_root = self.run_root / self.day.isoformat()
        root = (day_root / self.agent_slug / scope) if self.agent_slug else (day_root / scope)
        schema = self.profile.schema
        body = compact(request.payload)
        aliases = {a: e.id for a, e in request.aliases.items()}
        identity = [
            body, aliases, request.parent_citations, sorted(request.task_candidates), schema,
            self.profile.instructions, self.profile.repair, self.profile.metadata,
            self.config.inference_options, self.config.model_timeout_seconds,
            self.settings.model_dump(exclude={"agent_profiles"}),
        ]
        key = hashlib.sha256(compact(identity).encode()).hexdigest()
        if root.exists():
            # A concurrent edit can require a second append plan with different new conversations.
            root = root.with_name(f"{scope}-{key[:12]}")
        path = self.cache_root / f"{key}.json" if self.cache_root else None
        atomic_write_json(root / "input.json", {"payload": request.payload, "aliases": aliases, "cacheKey": key,
                                                 "subcallChars": request.subcall_chars, "payloadChars": len(body),
                                                 "promptChars": len(self.profile.prompt(body)),
                                                 "parentCitations": request.parent_citations,
                                                 "profile": self.config.generation_profile})
        if path and path.is_file():
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                if cached["key"] != key or not isinstance(cached["model"], str):
                    raise ValueError("invalid cache identity")
                response = redact_value(cached["response"])
                counters: Counter[str] = Counter()
                result = validate(response, request, schema, counters, redact(cached["model"]))
            except (ValueError, KeyError, TypeError, OSError, OutputValidationError):
                pass  # A cache is disposable. Only a fully revalidated response may reach a note.
            else:
                self.hits += 1
                self.counts.update(counters)
                atomic_write_json(root / "response-cache.json", response)
                self._save_result(root, result)
                return result

        error = ""
        for attempt in (1, 2):
            repairable = True
            prompt = self.profile.prompt(body, error)
            atomic_write_json(root / f"request-{attempt}.json", {"prompt": prompt, "schema": schema})
            journal = UsageJournal(self.run_root.parent / "usage" / self.run_root.name, {
                "runId": self.run_root.name,
                "threadId": f"{self.day.isoformat()}/{self.agent_slug}" if self.agent_slug else self.day.isoformat(),
                "sourceId": "ai-dailies",
                "command": "ai-dailies build", "generationProfile": self.config.generation_profile,
                "stage": "extract" if attempt == 1 else "repair",
            })
            try:
                timeout = self.config.model_timeout_seconds
                if self.api:
                    self.api.observer = journal
                    self.api.stage = journal.context["stage"]
                    response = self.api.invoke(prompt, schema, timeout=timeout)
                else:
                    self.calls += 1
                    response = invoke_structured(self.config, prompt, schema, cwd=root, timeout=timeout,
                                                 usage_observer=journal, schema_name="ai_daily")
                response = redact_value(response)
                atomic_write_json(root / f"response-{attempt}.json", response)
                model = next((str(r["model"]) for r in journal.records.values() if r.get("model")), self.config.model)
                result = validate(response, request, schema, self.counts, redact(model))
            except InferenceExecutionError as exc:
                error = redact(str(exc))
                atomic_write_json(root / f"response-{attempt}.json", {"bridgeError": error})
                # Bridge rejects malformed JSON before exposing response content. A transport
                # or budget failure cannot be repaired by changing the prompt.
                repairable = isinstance(exc.__cause__, OutputValidationError)
            except (OutputValidationError, DailyContractError) as exc:
                error = str(exc)
            else:
                if path:
                    atomic_write_json(path, {"key": key, "model": result.model, "response": response})
                journal.finish("validated")
                self._save_result(root, result)
                return result
            finally:
                if self.api:
                    # A preflight budget refusal submits no request and has no usage record.
                    self.calls += len(journal.records)
                self.records.extend(journal.records.values())
            journal.finish("failed")
            atomic_write_json(root / f"validation-{attempt}.json", {"error": error, **self.stats()})
            if not repairable:
                break
        atomic_write_json(root / "validation.json", {"error": error, **self.stats()})
        raise DailyContractError(error)

    def _save_result(self, root: Path, result: Extraction) -> None:
        sources = [{"section": s, "index": i} for s, i in sorted(result.description_sources)]
        atomic_write_json(root / "validation.json", {"sections": result.sections, "correctionChecks": result.checks,
                                                    **result.audit,
                                                    "descriptionSources": sources,
                                                    "description": result.description,
                                                    "model": result.model, **{k: self.counts[k] for k in COUNTS}})
