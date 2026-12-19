"""Weekly model contract, bounded inputs, verified response cache and usage journal."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from tkn_genai_bridge import GenerationRequest, OutputValidationError
from tkn_genai_bridge.validation import prepare_validator, validate_output

from .ai_daily_generation import DailyProfile
from .ai_daily_input import compact
from .ai_daily_text import redact, redact_value
from .ai_dream_history import duplicate, similar
from .ai_dream_input import Row, cited_sources, instruction, portable_target
from .api_inference import ApiClient, ApiError
from .config import AppConfig
from .inference import InferenceExecutionError, invoke_structured
from .runtime import InferenceConfig, PipelineError, atomic_write_json
from .usage_records import UsageJournal


class DreamContractError(PipelineError):
    pass


SELECTION = {
    "frictions": ("pattern", "mechanism", "discardedAsOneOff"),
    "userInsights": ("scope", "inference", "discardedAsWeakInference"),
    "candidates": ("changeSummary", "expectedEffect", "discardedAsVagueCandidate"),
}
VAGUE = re.compile(r"注意|意識|留意|配慮|徹底|気を[つ付]け|心[が掛]け|確認|チェック|慎重|気を配|丁寧に|努める")
CONDITION = re.compile(r"(?:とき|時|際|場合)(?:には|は|に|、)|(?:する|した|の)(?:前|後)に")
OPERATION = re.compile(
    r"(?:表示|出力|記録|列挙|追記|照合|比較|読込|実行|明記|追加|限定|指定|保存|併記|更新|修正|削除|検証|生成)"
    r"(?:する|し[てた、]|を行|させ|せよ|[。、]|$)|書く|読み?込[むみ]|読[むみ]|載せ|返す|書き足す|書き換え|"
    r"(?:[\w./-]+(?:を|と)(?:事前に|先に|必ず)?|(?:パス|件数|一覧|ログ|結果|差分|設定|版|ID)の)"
    r"(?:確認|チェック)(?:する|し[てた、]|を行|[。、]|$)"
)


def plain(value: str) -> str:
    # Links and conversation citations are constructed from validated columns only.
    value = re.sub(r"!?\[\[[^\n]*?\]\]|\[[^\]]*\]\([^)]*\)|[\w.-]+/[\w.-]+/[\w-]+@[\w]+#L\d+", "", value)
    return " ".join(redact(value).split()).strip()


def drilldown_room(data: Row, limit: int) -> int:
    # Reserve compact diary excerpts and the full allowlists in the follow-up request.
    minimum = {**data, "maxDrilldownRequests": 0, "rawExcerpts": [],
               "dailies": [{**d, "body": d["body"][:100]} for d in data["dailies"]],
               "topConversations": [{**c, "tools": []} for c in data["topConversations"]]}
    return max(0, limit - len(compact(minimum)) + 2)


def bound(payload: Row, limit: int) -> Row:
    data = deepcopy(payload)
    if len(compact(data)) <= limit:
        return data
    # Preserve all day identities, totals, catalog and baton. Split the remaining space
    # across diaries and retain as many ordered tool events as the remaining budget allows.
    tools = [row["tools"] for row in data["topConversations"]]
    for row in data["topConversations"]:
        row["tools"] = []
    bodies = [d["body"] for d in data["dailies"]]
    for d in data["dailies"]:
        d["body"] = ""
    room = limit - len(compact(data))
    # Repeated signals summarize the diaries. Drop the lowest-ranked ones first
    # when retaining the full index would crowd out the evidence it points to.
    repeated = data.get("signals", {}).get("repeated", [])
    reserve = sum(len(compact(body[:100])) - 2 for body in bodies)
    while repeated and room < reserve:
        removed = repeated.pop()
        room += len(compact(removed)) + bool(repeated)
    if room < 0:
        raise DreamContractError("max_input_chars cannot fit the weekly evidence index")
    for i, diary in enumerate(data["dailies"]):
        share = room // (len(bodies) - i + bool(any(tools)))
        body = bodies[i][:share]
        while len(compact(body)) - 2 > share:
            body = body[:max(0, len(body) - (len(compact(body)) - 2 - share))]
        diary["body"] = body
        room -= len(compact(body)) - 2
    for i, events in enumerate(tools):
        allocation = room // sum(bool(rows) for rows in tools[i:]) if events else 0
        # Reserve representative failure neighborhoods from every ranked conversation;
        # restore the observed order after choosing the events that fit.
        neighbors = {j + k for j, event in enumerate(events) if event.get("succeeded") is False for k in (-1, 0, 1)}
        selected: list[int] = []
        for j in sorted(range(len(events)), key=lambda n: n not in neighbors):
            cost = len(compact(events[j])) + bool(selected)
            if cost <= allocation:
                selected.append(j)
                allocation -= cost
                room -= cost
        data["topConversations"][i]["tools"] = [events[j] for j in sorted(selected)]
    return data


def _supports_event(diary: Row, event: Row) -> bool:
    """A session may span dates and even share its identifier across sources."""
    source = event["evidenceId"].partition("@")[0].split("/")
    if len(source) != 3 or (event.get("time") and event["time"][:10] != diary["date"]):
        return False
    app, origin, sid = source
    citations = diary.get("citations", [])
    sources = cited_sources(citations, app, sid)
    if app == "claude-code" and event.get("parentSessionId"):
        sources.update(cited_sources(citations, app, event["parentSessionId"]))
    # A short citation cannot override a qualified source on either side.
    return origin in sources or sources == {None}


def validate(
    response: Row, data: Row, config: AppConfig, schema: Row, counts: Counter[str],
) -> Row:
    validate_output(response, prepare_validator(GenerationRequest(prompt="validate", output_schema=schema)))
    notes = {d["id"]: d for d in data["dailies"]}
    raw_evidence = {r["evidenceId"] for excerpt in data.get("rawExcerpts", []) for r in excerpt["events"]}
    events = {r["evidenceId"]: r for excerpt in data.get("rawExcerpts", []) for r in excerpt["events"]}
    for conversation in data["topConversations"]:
        for event in conversation["tools"]:
            if event.get("parentSessionId") or event["evidenceId"] not in events:
                events[event["evidenceId"]] = event
    previous = {i["id"]: i for i in data["baton"]["items"]}
    verdicts: dict[str, Row] = {}
    for row in response["priorVerdicts"]:
        pid = row["id"]
        ids = list(dict.fromkeys(i for i in row["diaryIds"] if i in notes))
        if pid in verdicts or pid not in previous or bool(ids) != (row["verdict"] != "untouched"):
            raise DreamContractError("priorVerdicts must classify each prior ID with current diary evidence")
        verdicts[pid] = {**row, "diaryIds": ids}
    if verdicts.keys() != previous.keys():
        raise DreamContractError("missing priorVerdicts")
    if "rawExcerpts" in data and response["drilldownRequests"]:
        raise DreamContractError("the final pass cannot request additional sessions")
    description = plain(response["description"])
    if not description:
        raise DreamContractError("empty description")
    result: Row = {"description": description[:200], "priorVerdicts": list(verdicts.values()),
                   "drilldownRequests": response["drilldownRequests"]}
    for _, _, sink in SELECTION.values():
        result[sink] = []
        for item in response[sink]:
            ids = list(dict.fromkeys(i for i in item["diaryIds"] if i in notes))
            observation, reason = plain(item["observation"]), plain(item["reason"])
            if ids and observation and reason:
                result[sink].append({"observation": observation, "reason": reason, "diaryIds": ids})

    for section, (first, second, sink) in SELECTION.items():
        entries: list[Row] = []
        for raw in response[section]:
            left, right = plain(raw[first]), plain(raw[second])
            text = f"{left}：{right}"
            ids = list(dict.fromkeys(i for i in raw["diaryIds"] if i in notes))
            known = list(dict.fromkeys(i for i in raw["evidenceIds"] if i in events))
            refs = [i for i in known if any(_supports_event(notes[d], events[i]) for d in ids)]
            if known and not refs:
                counts["discardedItems"] += 1
                counts["discardedEvidenceIds"] += len(raw["evidenceIds"])
                continue
            counts["discardedEvidenceIds"] += (len(raw["diaryIds"]) - len(ids) + len(raw["evidenceIds"]) - len(refs))
            pid = raw["priorId"]
            claim = right if section == "userInsights" else left
            copied = [
                k for k, v in previous.items() if similar(text, v["text"]) or
                any(similar(claim, v[key]) for key in ("text", "pattern", "inference", "changeSummary") if key in v)
            ]
            if not ids or not left or not right or any(
                    k not in verdicts or verdicts[k]["verdict"] != "confirmed"
                    or not set(verdicts[k]["diaryIds"]).intersection(ids)
                    or (section == "candidates" and k.startswith("PA"))
                    for k in ([pid] if pid else []) + copied):
                counts["discardedItems"] += 1
                continue
            if any(similar(item["observation"], part) for item in result[sink] for part in (left, right, text)):
                counts["discardedSinkMatches"] += 1
                continue
            if section == "frictions" and similar(left, right):
                counts["discardedRestatements"] += 1
                continue
            entry = {**raw, first: left, second: right, "diaryIds": ids, "diaries": [notes[i]["link"] for i in ids],
                     "evidenceIds": refs, "rawEvidenceIds": [i for i in refs if i in raw_evidence]}
            if section == "userInsights" and (raw["subject"] != "user" or re.search(
                    r"(?:第三者|同僚|上司|部下|顧客|彼女|彼|[一-龥]{1,4}さん)(?:は|が|の性格)", text)):
                counts["discardedItems"] += 1
                continue
            if section == "candidates":
                # An operation in the trigger alone ("読み込むときは注意する") is not a change.
                if VAGUE.search(left) and not OPERATION.search(CONDITION.split(left)[-1]):
                    counts["discardedVagueCandidates"] += 1
                    continue
                target = raw["target"].replace("\\", "/")
                kind = raw["targetKind"]
                catalog = data["catalog"]
                if not portable_target(target):
                    counts["discardedTargets"] += 1
                    continue
                if kind == "action":
                    actions = [a for a in catalog["actions"] if target in {a["path"], a["stem"], a["stem"] + ".md"}]
                    target = actions[0]["path"] if len(actions) == 1 else ""
                elif kind == "self_note" and target not in {n["path"] for n in catalog["selfNotes"]}:
                    target = ""
                elif kind == "instruction" and not (target in catalog["instructionFiles"]
                                                    or (config.notes.root and instruction(
                                                        target, config.notes.instruction_files))):
                    target = ""
                if (not portable_target(target) or plain(target) != target or re.search(r"[\[\]]", target)
                        or re.search(r"\bP-\d{8}-\d{2,}\b|\[![^\]]+\]", target + text)):
                    counts["discardedTargets"] += 1
                    continue
                entry["target"] = target
                rejected_pool = data["baton"]["rejected"]
                if any(duplicate(entry, p) for p in rejected_pool):
                    counts["discardedRejected"] += 1
                    continue
                if any(duplicate(entry, p)
                       for p in [*data["baton"]["pending"], *data["baton"].get("accepted", []), *entries]):
                    counts["discardedDuplicates"] += 1
                    continue
                if len(entries) >= config.processes.ai_dreams.max_candidates:
                    continue
            entries.append(entry)
        result[section] = entries
    return result


@dataclass
class Generation:
    config: AppConfig
    inference: InferenceConfig
    profile: DailyProfile
    run: Path
    cache: Path | None
    api: ApiClient | None
    counts: Counter[str] = field(default_factory=Counter)
    records: list[Row] = field(default_factory=list)
    repaired_weeks: set[str] = field(default_factory=set)
    calls: Counter[str] = field(default_factory=Counter)

    def generate(self, payload: Row, stage: str, *, profile: DailyProfile | None = None,
                 check: Callable[[Row], Row] | None = None) -> Row:
        profile = profile or self.profile
        week = payload["week"]
        root = self.run / week / stage
        limit = self.config.processes.ai_dreams.max_input_chars - len(profile.prompt("", "x" * 160))
        data = redact_value(payload) if check else bound(redact_value(payload), limit)
        if len(compact(data)) > limit:
            raise DreamContractError("max_input_chars cannot fit the memory evidence index")

        def verified(response: Row) -> Row:
            if check:
                validate_output(response, prepare_validator(GenerationRequest(prompt="validate", output_schema=schema)))
                return check(response)
            return validate(response, data, self.config, schema, self.counts)

        body = compact(data)
        inf, schema = self.inference, profile.schema
        key = hashlib.sha256(compact([body, schema, profile.instructions, profile.repair,
                                      profile.metadata, inf.inference_options, inf.model,
                                      inf.generation_profile, inf.reasoning_effort]).encode()).hexdigest()
        path = self.cache / f"{key}.json" if self.cache else None
        # Never archive source Memory text or requested reference sections.
        root.mkdir(parents=True, exist_ok=True)
        if not check:
            atomic_write_json(root / "input.json", data)
        else:
            atomic_write_json(root / "budget.json", {"inputChars": len(profile.prompt(body)),
                                                       "limit": self.config.processes.ai_dreams.max_input_chars})
        if path and path.is_file():
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                if cached["key"] != key or not isinstance(cached["model"], str):
                    raise ValueError("bad weekly cache key")
                response = redact_value(cached["response"])
                result = verified(response)
            except (TypeError, ValueError, OSError, KeyError, OutputValidationError, DreamContractError):
                pass
            else:
                self.counts["cacheHits"] += 1
                atomic_write_json(root / "response-cache.json", response)
                atomic_write_json(root / "validation.json", result)
                return {**result, "model": redact(cached["model"])}
        error = ""
        # Lookup is optional. Save both the last call and the weekly repair for organizing.
        for attempt in ((1,) if stage == "lookup" else (1, 2)):
            if attempt == 2:
                if week in self.repaired_weeks:
                    break
                self.repaired_weeks.add(week)
            if self.calls[week] >= 4:
                raise DreamContractError(error or "four calls exhausted for this week")
            self.calls[week] += 1
            prompt = profile.prompt(body, error)
            if not check:
                atomic_write_json(root / f"request-{attempt}.json", {"prompt": prompt, "schema": schema})
            journal = UsageJournal(self.run.parent / "usage" / self.run.name, {
                "command": "ai-dreams build", "sourceId": "ai-dreams", "threadId": week, "runId": self.run.name,
                "generationProfile": inf.generation_profile, "stage": stage if attempt == 1 else "repair"})
            try:
                if self.api:
                    self.api.observer = journal
                    self.api.stage = journal.context["stage"]
                    response = self.api.invoke(prompt, schema, timeout=inf.model_timeout_seconds)
                else:
                    self.counts["modelCalls"] += 1
                    response = invoke_structured(inf, prompt, schema, cwd=root, timeout=inf.model_timeout_seconds,
                                                 usage_observer=journal, schema_name="ai_dream")
                response = redact_value(response)
                atomic_write_json(root / f"response-{attempt}.json", response)
                result = verified(response)
            except (OutputValidationError, DreamContractError, InferenceExecutionError, ApiError) as exc:
                error = redact(str(exc))
                atomic_write_json(root / f"error-{attempt}.json", {"error": error})
                journal.finish("failed")
                repairable = (isinstance(exc, (OutputValidationError, DreamContractError))
                              or isinstance(exc.__cause__, OutputValidationError)
                              or (isinstance(exc, ApiError) and getattr(exc, "retryable", False)))
                if not repairable:
                    break
            else:
                journal.finish("validated")
                model = redact(next((str(r["model"]) for r in journal.records.values() if r.get("model")), inf.model))
                atomic_write_json(root / "validation.json", result)
                if path:
                    atomic_write_json(path, {"key": key, "model": model, "response": response})
                return {**result, "model": model}
            finally:
                self.records.extend(journal.records.values())
                if self.api:
                    self.counts["modelCalls"] += len(journal.records)
        raise DreamContractError(error)
