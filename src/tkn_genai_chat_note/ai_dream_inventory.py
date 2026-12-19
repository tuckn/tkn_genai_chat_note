"""Two bounded passes over the weekly delta. The model can select only catalog IDs."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date
from importlib.resources import files
from pathlib import Path

from .action_notes import ActionNote, _frontmatter
from .ai_daily_generation import DailyProfile
from .ai_daily_input import compact
from .ai_daily_text import redact, redact_value
from .ai_dream_generation import DreamContractError, Generation, plain
from .ai_dream_input import Row, cited_sources, days, display_path, matching_notes
from .ai_dream_signals import attach
from .config import AppConfig
from .memory_changes import LABELS
from .memory_sources import _linked
from .process_settings import AGENT_DISPLAY_NAMES

CATEGORIES = ("share", "already", "app-only", "conflict", "inference", "action-gap")
ROUTE = {"share": "candidate", "conflict": "candidate", "action-gap": "candidate", "inference": "hypothesis"}


def changes(config: AppConfig, monday: date, warnings: list[str]) -> list[Row]:
    if not config.memory_sources:
        return []
    base = config.processes.data_root / "ai-dailies/memory/changes"
    rows: list[Row] = []
    for day in days(monday):
        for app in sorted({src.app for src in config.memory_sources.values()}):
            path = base / str(day.year) / f"{day}-{app}.json"
            if not path.exists():
                warnings.append(f"unrecorded memory day: {path.name}")
                continue
            doc = json.loads(path.read_bytes())
            if (doc["schemaVersion"], doc["app"], doc["date"]) != ("1.0.0", app, str(day)):
                raise DreamContractError(f"wrong memory change record: {path.name}")
            for change in doc["changes"]:
                if change["app"] != app:
                    raise DreamContractError(f"wrong agent: {path.name}")
                rows.append(
                    {
                        **change,
                        "date": str(day),
                        "id": f"S{len(rows) + 1}",
                        "agent": AGENT_DISPLAY_NAMES[app],
                        "change": LABELS[change["kind"]],
                    }
                )
    attach(config, rows, warnings)
    return rows


def _terms(text: str) -> set[str]:
    terms = set(re.findall(r"[a-z0-9_./-]{3,}", text.casefold()))
    for s in re.findall(r"[ぁ-龥ー]+", text):
        terms.update(s[i : i + 3] for i in range(len(s) - 2))
    return terms


def references(
    config: AppConfig,
    catalog: Row,
    actions: list[ActionNote],
    warnings: list[str],
    rows: list[Row],
    hidden: frozenset[Path] = frozenset(),
    locations: dict[str, Path] | None = None,
) -> dict[str, Row]:
    refs: dict[str, Row] = {}
    seen: set[tuple[str, Path]] = set()
    hidden = frozenset(p.resolve() for p in hidden)

    def add(label: str, body: str, project: str = "", *, action: bool = False) -> None:
        if body.strip():
            refs[f"R{len(refs) + 1}"] = {
                "title": redact(label),
                "body": redact(body.strip()),
                "project": project,
                "action": action,
            }

    def load(path: Path, label: str, *, project: str = "") -> None:
        resolved = path.resolve()
        if resolved in hidden:
            return
        if (project, resolved) in seen:
            return
        if path.suffix.lower() != ".md" or not path.is_file():
            return
        seen.add((project, resolved))
        try:
            body = _frontmatter(path.read_text(encoding="utf-8-sig"))[1]
        except (OSError, UnicodeError) as exc:
            warnings.append(f"{label}: {exc}")
            return
        for part in re.split(r"(?m)(?=^#{1,3} )", body):
            heading, _, text = part.partition("\n")
            if heading.startswith("#") and text.strip():
                add(label + " " + heading[:90], text, project)
            else:
                add(label, part, project)

    for path in matching_notes(config, "reference_files"):
        load(path, "/".join(path.parts[-3:]))
    for label in [*catalog["instructionFiles"], *(s["path"] for s in catalog["selfNotes"])]:
        if locations and label in locations:
            path = locations[label]
            if path.resolve() != path:
                continue  # The checked file became a link after the catalog was made.
            root = config.notes.root
            if label in catalog["instructionFiles"] and (not root or not path.resolve().is_relative_to(root.resolve())):
                continue
            load(path, label)
    if config.notes.dreams.project_files:
        folders = {r["signals"]["project"]: r["folder"] for r in rows if r.get("folder")}
        for project, folder in folders.items():
            for pattern in config.notes.dreams.project_files:
                for path in sorted(folder.glob(pattern)):
                    if (
                        path.suffix.lower() != ".md"
                        or not path.resolve().is_relative_to(folder.resolve())
                        or any(_linked(p) for p in [path, *path.parents] if p != folder and p.is_relative_to(folder))
                    ):
                        continue
                    load(path, f"{project} {path.relative_to(folder).as_posix()}", project=project)
    for action in actions:
        add(
            "Action " + (display_path(action.relative_path) if Path(action.relative_path).is_absolute()
                         else action.stem),
            "\n".join([action.title, *action.goal_lines, *(v for _, v in action.dated_notes), *action.recent_notes]),
            action=True,
        )
    return refs


def _profile(name: str, weekly: DailyProfile) -> DailyProfile:
    root = files("tkn_genai_chat_note").joinpath("profiles", "ai-dreams", "ja")
    return DailyProfile(
        json.loads(root.joinpath(name + ".schema.json").read_text(encoding="utf8")),
        root.joinpath(name + ".md").read_text(encoding="utf8"),
        weekly.repair,
        weekly.metadata,
    )


def _clip(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    value = text[:budget]
    while (extra := len(compact(value)) - 2 - budget) > 0:
        value = value[:-extra]
    return value


def _allocate(rows: list[Row], texts: list[str], budget: int) -> None:
    for n, i in enumerate(sorted(range(len(rows)), key=lambda i: len(texts[i]))):
        rows[i]["body"] = _clip(texts[i], budget // (len(rows) - n))
        budget -= len(compact(rows[i]["body"])) - 2


def _memory_summaries(memories: dict[str, Row], context: str, budget: int) -> dict[str, Row]:
    """Keep stable M IDs. Only this model view is bounded, not the planner's matching set."""
    if not memories or budget <= 0:
        return {}
    terms = _terms(context)
    ranked: list[tuple[bool, int, str, Row]] = []
    for key, note in memories.items():
        text = note["title"] + " " + note["description"]
        score = len(terms & _terms(text))
        closed = note["status"] != "open"
        if closed and not score:
            continue
        summary = {
            "kind": note["kind"],
            "status": note["status"],
            "title": _clip(redact(note["title"]), 80),
            "description": _clip(redact(note["description"]), 180),
        }
        ranked.append((closed, -score, key, summary))

    result = {}
    for _, _, key, summary in sorted(ranked):
        cost = len(compact({key: summary})) - 1  # entry plus comma; empty braces already counted
        if cost <= budget:
            result[key] = summary
            budget -= cost
    return result


def _passage(text: str, budget: int, queries: list[set[str]]) -> str:
    """Choose a window near the strongest matching sentence, even late in a long rule."""
    if len(compact(text)) - 2 <= budget:
        return text
    best = 0.0
    pos = 0
    for match in re.finditer(r"[^\n。]{1,240}", text):
        terms = _terms(match[0])
        if terms:
            score = max(len(terms & q) for q in queries) / len(terms) ** 0.5
            if score > best:
                best, pos = score, match.start()
    start = min(max(0, pos - budget // 6), max(0, len(text) - budget))
    return _clip(("…" if start else "") + text[start:], budget)


def _rank(refs: dict[str, Row], inputs: list[str], coverage: dict[str, list[set[str]]]) -> list[str]:
    # Rank each change independently so a verbose source cannot crowd out the others.
    tokens = {k: _terms(v["title"] + " " + v["body"]) for k, v in refs.items()}
    freq = Counter(t for terms in tokens.values() for t in terms)
    scores: dict[str, float] = {}
    for index, text in enumerate(inputs):
        terms = _terms(text)
        best, best_score = "", 0.0
        for key, target in tokens.items():
            score = sum(1 / freq[t] for t in sorted(target & terms)) / (1 + len(target)) ** 0.4
            scores[key] = max(scores.get(key, 0), score)
            if not refs[key]["action"] and score > best_score:
                best, best_score = key, score
        # The final query contains the weekly observations, not a source.
        if best and index < len(inputs) - 1:
            coverage.setdefault(best, []).append(terms)
    return sorted(scores, key=lambda k: -scores[k])


def _checked(response: Row, rows: list[Row], refs: dict[str, Row], excerpts: dict[str, Row]) -> Row:
    decisions = {i["id"]: i for i in response["inventory"]}
    if set(decisions) != {r["id"] for r in rows} or len(rows) != len(response["inventory"]):
        raise DreamContractError("classify each change ID exactly once")
    for row in rows:
        d = decisions[row["id"]]
        signals = row["signals"]
        if newer := signals.get("olderThan"):
            # A newer, distinct version takes priority even over an apparent match in a rule.
            d.update(
                category="conflict",
                reason="別の取得元またはプロジェクトに同名で本文の類似した新版がある。",
                destination="",
                evidence=newer,
            )
        category, evidence = d["category"], d["evidence"]
        for k in evidence:
            if category == "conflict" and k in row["facts"]:
                continue
            if k not in refs or k not in excerpts or refs[k]["project"] not in ("", signals.get("project")):
                raise DreamContractError(f"{d['id']}: {k} is not a verified excerpt for this project")
        if not plain(d["reason"]) or (category == "share" and not plain(d["destination"])):
            raise DreamContractError(f"{d['id']}: reason and share destination required")
        if category in {"already", "conflict", "action-gap"} and not evidence:
            raise DreamContractError(f"{d['id']}: {category} needs verified evidence")
        if category == "already" and d["recordOnly"] and not any(refs[k]["action"] for k in evidence):
            raise DreamContractError(f"{d['id']}: a work decision or progress record needs a checked Action")
        if category == "already" and not d["recordOnly"] and all(refs[k]["action"] for k in evidence):
            raise DreamContractError(
                f"{d['id']}: Action alone cannot establish reusable rules; check non-Action sources or use share"
            )
        if category == "action-gap" and (not d["recordOnly"] or not any(refs[k]["action"] for k in evidence)):
            raise DreamContractError(f"{d['id']}: action-gap needs a decision or progress only and a checked Action")
    return response


def matches_change_chat(source: Row, diary: Row, label: str) -> bool:
    """Match the displayed session and, when cited, its qualified chat source."""
    if source["date"] != diary["date"]:
        return False
    app = source["app"]
    for event in source["evidence"]:
        sid = event["sessionId"]
        if label != f"{source['agent']} {sid}":
            continue
        origins = cited_sources(diary.get("citations", []), app, sid)
        if not origins or None in origins:
            return True  # Legacy short citation only.
        prefix, sep, _ = event.get("evidenceId", "").partition("@")
        if sep and any(prefix == f"{app}/{origin}/{sid}" for origin in origins):
            return True
    return False


def organize(
    gen: Generation,
    monday: date,
    notes: list[Row],
    record: Row,
    catalog: Row,
    actions: list[ActionNote],
    memories: dict[str, Row],
    warnings: list[str],
    hidden: frozenset[Path] = frozenset(),
    locations: dict[str, Path] | None = None,
) -> tuple[list[Row], list[Row], dict[str, Row], frozenset[str]]:
    rows = changes(gen.config, monday, warnings)
    # Memories a fresh build takes out are still on disk until it publishes; do not read them back.
    refs = references(gen.config, catalog, actions, warnings, rows, hidden, locations)
    chats: dict[str, Row] = {}
    diaries = []
    for d in notes:
        ids = {}
        for c in d["citations"]:
            label = AGENT_DISPLAY_NAMES.get(c["app"], c["app"]) + " " + c["sessionId"]
            if label not in ids:
                key = f"C{len(chats) + 1}"
                ids[label] = key
                chats[key] = {"diary": d["id"], "label": label}
        diaries.append({"id": d["id"], "agent": d["agent"], "date": d["date"], "chatIds": ids, "body": ""})
    settings = gen.config.processes.ai_dreams
    base: Row = {
        "week": record["week"],
        "memories": {},
        "observations": {k: record[k] for k in ("frictions", "userInsights", "candidates")},
        "maxCandidates": settings.max_candidates,
    }
    if rows:
        base["changes"] = [
            {
                **{k: r[k] for k in ("id", "date", "agent", "name", "description", "change")},
                "file": Path(r["path"]).name,
                **r["signals"],
                "body": "",
            }
            for r in rows
        ]
        by_diary = {d["id"]: d for d in notes}
        for item, source in zip(base["changes"], rows, strict=True):
            matches = [key for key, c in chats.items() if matches_change_chat(source, by_diary[c["diary"]], c["label"])]
            if matches:
                item["citedChats"] = matches
        peers = {k: v for r in rows for k, v in r.get("peers", {}).items()}
        if peers:
            base["peers"] = peers
    base = redact_value(base)
    distinct = []
    texts = []
    representatives: dict[str, str] = {}
    for item, row in zip(base.get("changes", []), rows, strict=True):
        key = row.get("contentId") or row["id"]
        if key in representatives:
            item["sameBodyAs"] = representatives[key]
            row["sameBodyAs"] = representatives[key]
        else:
            representatives[key] = row["id"]
            distinct.append(item)
            texts.append(row["body"])
    coverage: dict[str, list[set[str]]] = {}
    inputs = [*(r["name"] + " " + r["description"] + " " + r["body"] for r in rows), compact(base["observations"])]
    ranked = _rank(refs, inputs, coverage)
    lookup = _profile("lookup", gen.profile)
    final = _profile("organize", gen.profile)
    limit = settings.max_input_chars - len(final.prompt("", "x" * 160))
    lookup_limit = settings.max_input_chars - len(lookup.prompt("", "x" * 160))
    # Reserve the complete change and diary ID sets first. At least three quarters
    # of the remaining space stay available for the actual sources and excerpts.
    room = min(
        limit - len(compact({**base, "dailies": diaries, "excerpts": {}})),
        lookup_limit - len(compact({**base, "toc": {}})),
    )
    base["memories"] = _memory_summaries(memories, "\n".join([*inputs, *(d["body"] for d in notes)]), room // 4)
    requested: list[str] = []
    if (refs or base["memories"]) and gen.calls[record["week"]] < 3:
        toc: dict[str, str] = {}
        query = {**base, "toc": toc}
        room = lookup_limit - len(compact(query))
        book = room * (2 if rows else 4) // 5
        for k in ranked:
            label = refs[k]["title"][:110]
            cost = len(compact({k: label}))
            if cost <= book:
                toc[k] = label
                book -= cost
        _allocate(distinct, texts, room - len(compact(toc)))
        try:
            result = gen.generate(query, "lookup", profile=lookup, check=lambda x: x)
        except DreamContractError:
            warnings.append("optional reference lookup failed; selecting excerpts by related terms")
        else:
            requested = [k for k in result["requests"] if k in toc or k in base["memories"]]
        for r in base.get("changes", []):
            r["body"] = ""
    available = {**refs, **{k: memories[k] for k in base["memories"]}}
    excerpts: dict[str, Row] = {}
    payload = {**base, "dailies": diaries, "excerpts": excerpts}
    room = limit - len(compact(payload))
    if room < 0:
        raise DreamContractError("max_input_chars cannot fit all change IDs and diary citations")
    _allocate(distinct, texts, room // 2)
    remaining = limit - len(compact(payload))
    diary_share = remaining // (5 if len(rows) > 20 else 3)
    _allocate(diaries, [d["body"] for d in notes], diary_share if available else remaining)
    remaining = limit - len(compact(payload))
    # With many changes, a handful of model requests can otherwise consume
    # the whole budget without checking a single rule for most of the changes.
    fallback = len(coverage) > max(12, len(set(requested)))
    extra = [k for k in ranked if k in coverage] if fallback else []
    keys = list(dict.fromkeys([*requested, *extra, *ranked]))
    slots = max(len(set(requested)), 12, min(len(set(requested + extra)), remaining // 320))
    queries = [_terms(r["name"] + " " + r["description"] + " " + r["body"]) for r in rows]
    queries.append(_terms(compact(base["observations"])))
    for i, k in enumerate(keys):
        v = available[k]
        chunk = {"title": v["title"][:110], "body": ""}
        cost = len(compact({k: chunk}))
        share = min(4000, remaining // max(1, slots - i))
        if share < cost + 40:
            continue
        focus = coverage.get(k, queries) if fallback else queries
        chunk["body"] = _passage(v["body"], share - cost, focus)
        excerpts[k] = chunk
        remaining -= len(compact({k: chunk}))

    response = gen.generate(payload, "organize", profile=final, check=lambda d: _checked(d, rows, refs, excerpts))
    decisions = {i["id"]: i for i in response["inventory"]}
    groups: dict[str, list[str]] = {}
    by_id = {r["id"]: r for r in rows}
    for row in rows:
        group = row.get("sameBodyAs") or row["id"]
        groups.setdefault(group, []).append(row["id"])
    for group, members in groups.items():
        # Classify each change, but keep the verdict and operation together across copies.
        representative = next((by_id[i] for i in members if by_id[i]["signals"].get("olderThan")), by_id[group])
        verdict = decisions[representative["id"]]
        for member in members:
            row = by_id[member]
            item = decisions[member]
            # Prefer this row's own verified sources. When only the verdict
            # of the representative applies, attribute its comparisons explicitly.
            inherited = item["category"] != verdict["category"]
            owner = representative if inherited else row
            item = verdict if inherited else item
            prefix = f"代表 {owner['id']} で照合： " if inherited else ""
            facts = owner["facts"]
            row.update(
                category=item["category"],
                reason=prefix + plain(item["reason"]),
                destination=plain(item["destination"]),
                comparison=[prefix + (facts[k] if k in facts else refs[k]["title"]) for k in item["evidence"]],
                memoryNote=None,
            )
    copies = {i: ids for ids in groups.values() for i in ids}
    for op in response["operations"]:
        op["sourceIds"] = list(dict.fromkeys(j for i in op["sourceIds"] for j in copies.get(i, [i])))
    record["inventorySignals"] = {
        "workspace": dict(Counter(r["signals"]["workspace"] for r in rows)),
        **{key: sum(bool(r["signals"].get(key)) for r in rows) for key in ("sameName", "sameContent", "olderThan")},
    }
    record["memoryModel"] = response["model"]
    record["referenceLookup"] = {
        "requested": len(requested),
        "delivered": len(set(requested) & excerpts.keys()),
        "excerpts": len(excerpts),
    }
    return rows, response["operations"], chats, frozenset(base["memories"])
