"""Plan validated edits to a flat, Vault-owned set of AI memory notes."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .ai_dailies import _sha256
from .ai_daily_render import _plain
from .ai_daily_text import redact, redact_value
from .ai_dream_generation import DreamContractError, plain
from .ai_dream_history import similar
from .ai_dream_input import Row, contained, week_name
from .ai_dream_inventory import ROUTE, matches_change_chat
from .config import AppConfig
from .memory_sources import protect_memory
from .path_text import PathText
from .runtime import PipelineError
from .vault_actions import _frontmatter

INDEX = "AI Memory Index.md"
KINDS = ("candidate", "hypothesis", "tendency", "fact")
INVALID = re.compile(r'[<>:"/\\|?*#^\[\]\x00-\x1f\x7f-\x9f]')
THIRD_PARTY = re.compile(r"(?:第三者|同僚|上司|部下|顧客|彼女|彼|[一-龥]{1,4}さん)(?:は|が|の性格|の好み)")
LINKS = ("aiDailies", "aiDreams", "chatLogs")
TEXTS = ("title", "description", "conclusion", "background", "problem", "reason", "change", "destination")
UNCONFIRMED = "未確認の推測。"
# A model may name a destination section with its Markdown marker ("AGENTS.mdの## 見出し").
# The destination keeps the name only. Other fields can quote the syntax itself ("## を ### に").
# Only a level-2 to level-6 marker at the start of a section name goes, with its optional closing run.
# A path ("docs/## a/", "docs/a ## b/c.md") or a number sign ("Issue # 12") is not a heading marker.
HEADING = re.compile(
    r"(?<![A-Za-z0-9_#/\\])#{2,6}[ \t]+"
    r"([^\s#（）()、,，/\\][^（）()、,，/\\]*?)(?:[ \t]+#+)?(?=[ \t]*(?:[（）()、,，]|$))"
)


def _section(body: str, heading: str) -> str:
    """Return one level-two section; notes before 2026-12-16 used ## 内容 for the conclusion."""
    # A body edited on Windows can keep CRLF; read it without changing it.
    match = re.search(rf"^## {heading}[ \t]*\r?$", body, re.M)
    if not match:
        return ""
    text = re.split(r"^## ", body[match.end() :], maxsplit=1, flags=re.M)[0]
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _lead(body: str) -> str:
    text = _section(body, "結論") or _section(body, "内容")
    return text.removeprefix(UNCONFIRMED).strip()


def _same_body(body: str, op: Row) -> bool:
    """Exact matches only. A conclusion alone can recur with another scene or cause."""
    conclusion, background = _plain(op["conclusion"]), _plain(op["background"])
    if not _section(body, "結論"):
        # The former ## 内容 carried the conclusion and the scene in one paragraph.
        return _lead(body) in {conclusion, conclusion + background, f"{conclusion} {background}".strip()}
    if not (background or op["problem"]):
        return False  # A candidate's conclusion is its proposal, which may target another project.
    return (_lead(body), _section(body, "背景"), _section(body, "課題")) == (
        conclusion,
        background,
        _plain(op["problem"]),
    )


def render_body(kind: str, op: Row, refs: list[str]) -> str:
    """Conclusion first, then what a reviewer needs to decide, then the evidence."""
    lead = (UNCONFIRMED if kind == "hypothesis" else "") + _plain(op["conclusion"])
    parts = [("結論", lead), ("背景", _plain(op["background"])), ("課題", _plain(op["problem"]))]
    parts.append(("論点", "\n".join(f"- {_plain(i)}" for i in op["issues"])))
    if kind == "candidate":
        parts.append(("変える案", f"{_plain(op['destination'])} — {_plain(op['change'])}"))
    evidence = _plain(op["reason"]) + "\n" + "".join(f"- {ref}\n" for ref in refs)
    parts.append(("根拠", evidence.strip()))
    return "".join(f"\n## {heading}\n\n{text}\n" for heading, text in parts if text)


def filename(now: datetime, title: str, suffix: str = "") -> str:
    prefix = now.strftime("%Y%m%dT%H%M%S%z_")
    size = 199 - len((prefix + suffix + ".md").encode())
    short = INVALID.sub("_", title).encode()[:size].decode(errors="ignore").rstrip(". ")
    return f"{prefix}{short or 'memory'}{suffix}.md"


def dump(meta: Row, body: str) -> bytes:
    header = []
    for key, value in meta.items():
        raw = json.dumps(value, ensure_ascii=False, default=str)
        if value is None:
            raw = ""
        elif key in {"type", "memoryKind", "memoryStatus", "reviewStatus"} and re.fullmatch("[a-zA-Z]+", str(value)):
            raw = str(value)
        header.append(f"{key}: {raw}".rstrip())
    return ("\n".join(["---", *header, "---", ""]) + body).encode()


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _week(meta: Row, saved: Row) -> str:
    weeks = re.findall(r"\d{4}-W\d\d", str(meta.get("aiDreams")))
    weeks.extend(saved[k] for k in ("week", "lastEvidence") if saved.get(k))
    return max(weeks) if weeks else week_name(date.fromisoformat(str(meta["updated"])[:10]))


def safe_target(config: AppConfig, relative: str) -> Path:
    vault = config.vault.root
    assert vault
    path = contained(vault, relative)
    action = config.vault.actions_root
    if action and path.resolve().is_relative_to(action.resolve()):
        raise PipelineError("dreams cannot write in vault.actions.dir")
    for source in config.memory_sources.values():
        protect_memory(source, [path], PathText(config.path_aliases))
    return path


QUANTITY = re.compile(r"(?<![\d.])\d+(?:\.\d+)?\s*(?:件|回|秒|分間|時間|人|倍|[%％])")


# A proposed threshold is not an observation. Require a local measurement
# label or a completed result, not just a number somewhere in the proposal.
MEASURED = re.compile(r"(?:実測(?:値|結果)?|計測結果|測定結果)(?:は|が|で|[:：])?\s*(?:約|平均)?\s*$")
# A stated current value, limits included: "現行の上限は42件", "現行のルールでは3回以内".
# "現行の上限を3件に変更する" names the new value and is left out.
CURRENT = re.compile(r"(?:現行|現在|今)(?:の[^。、\sをにへ]{1,12})?(?:は|が|では|[:：])\s*(?:約)?\s*$")
# A value inside a question to check is not asserted: "42件減ったのかを確かめる".
QUESTION = re.compile(r"[^。]*?(?:のか|か(?:を|どうか|は|。|$))")
THRESHOLD = re.compile(r"\s*(?:以下|以上|未満|以内|までに|を目標|を上限|を下限|を超えたら)")
OUTCOME = re.compile(
    r"\s*(?:に|で|まで|を|だけ|ほど|も)?"
    r"(?:減った|増えた|かかった|掛かった|だった|となった|なった|かかりました|でした"
    r"|(?:減少|削減|増加|低下|上昇|短縮|改善|完了|終了|成功|失敗|発生|記録|確認|観測|計測|測定)(?:した|された|しました))"
    r"(?!ら|か|のか|場合|と仮定|としたら|とすれば)"
)


def _unverified_number(op: Row, diaries: list[Row], sources: list[Row]) -> bool:
    def normalized(value: str) -> str:
        return re.sub(r"\s+", "", value).replace("％", "%")

    def numbers(text: str) -> set[str]:
        return {normalized(value) for value in QUANTITY.findall(text)}

    # A candidate's conclusion states the proposed change, like op["change"], and
    # the issues are conditions to check. Only labelled or completed values count there.
    proposals = ("conclusion", "change") if op["kind"] == "candidate" else ()
    texts = ("title", "description", "conclusion", "background", "problem", "reason")
    claims = numbers(" ".join(op[k] for k in texts if k not in proposals))
    for change in [*(op[k] for k in proposals), *op["issues"]]:
        previous = None
        for match in QUANTITY.finditer(change):
            if QUESTION.match(change, match.end()):
                previous = match
                continue
            measured = bool(
                MEASURED.search(change, 0, match.start()) and not THRESHOLD.match(change, match.end())
                or CURRENT.search(change, 0, match.start())
            )
            outcome = OUTCOME.match(change, match.end())
            if measured or outcome:
                claims.add(normalized(match.group()))
            # A completed comparison such as "42件から3件に減った" asserts both values.
            if outcome and previous and change[previous.end() : match.start()].strip() == "から":
                claims.add(normalized(previous.group()))
            previous = match
    material = "\n".join(r["body"] for r in diaries)
    material += "\n".join(r["description"] + "\n" + r["body"] for r in sources)
    return bool(claims - numbers(material))


def _source_line(row: Row) -> str:
    project = row.get("project") or row["source"]
    name = row["name"] or Path(row["path"]).name
    return f"Memory {row['date']} {row['agent']} / {_plain(project)} / {_plain(name)}"


class MemoryPlan:
    def __init__(
        self,
        config: AppConfig,
        monday: date,
        now: datetime,
        warnings: list[str],
        overlay: dict[str, bytes],
        ownership: Row,
        removed: frozenset[str] = frozenset(),
    ) -> None:
        assert config.vault.ai_memories
        self.dir = config.vault.ai_memories.dir
        self.root = safe_target(config, self.dir)
        self.config = config
        self.settings = config.processes.ai_dreams
        self.now = now
        self.stamp = now.isoformat(timespec="seconds")
        self.week = week_name(monday)
        self.monday = monday
        self.warnings = warnings
        self.ownership = ownership
        self.overlay = overlay
        # Names an earlier --fresh week of the same dry run took out.
        self.hidden = removed
        self.removed: dict[str, bytes] = {}
        # The whole-file hashes as this batch found them, before any save of this run replaces them.
        self.found = {k: dict(v).get("fileHash") for k, v in ownership.items()}
        self.before = self.current()
        self.files: dict[str, bytes] = {}
        self.notes: dict[str, Row] = {}
        self.index: Row = {}
        self.log: list[Row] = []
        self.changes: dict[str, Row] = {}
        ids: set[str] = set()
        for name, b in sorted(self.before.items()):
            meta, body, error = _frontmatter(b.decode("utf-8-sig"))
            if error:
                raise DreamContractError(f"{name}: {error}")
            if name == INDEX:
                if meta.get("type") != "aiMemoryIndex":
                    raise DreamContractError("index filename already in use")
                self.index = meta
                continue
            if meta.get("type") != "aiMemory":
                continue
            if (
                meta["noteId"] in ids
                or meta["memoryKind"] not in KINDS
                or meta["memoryStatus"] not in ("open", "adopted", "rejected", "retired")
            ):
                raise DreamContractError(f"invalid memory metadata: {name}")
            ids.add(meta["noteId"])
            saved = ownership.get(meta["noteId"], {})
            self.notes[f"M{len(self.notes) + 1}"] = {
                "name": name,
                "meta": meta,
                "body": body,
                "edited": saved.get("bodyHash") != _sha256(body.encode()),
                "week": _week(meta, saved),
            }
        self.new_count = sum(item.get("candidateWeek") == self.week for item in ownership.values())
        if self.pending() >= self.settings.max_pending_proposals:
            warnings.append("open candidate limit reached")

    def snapshot(self) -> dict[str, bytes]:
        result = {}
        for path in self.root.glob("*.md"):
            if path.is_symlink() or path.resolve().parent != self.root.resolve():
                raise PipelineError("linked memory note is unsafe")
            result[path.name] = path.read_bytes()
        return result

    def current(self) -> dict[str, bytes]:
        return {k: v for k, v in (self.snapshot() | self.overlay).items() if k not in self.hidden}

    def drop_weeks(self, links: dict[str, Row]) -> list[str]:
        """Take out the memories the fresh weeks added, so that this build neither sees nor matches them.

        `links` maps a note's stem to the change the week's record lists it under, with that `week`.
        Only notes the process still owns unchanged, that are open and that no later week touched, are
        taken out. Human decisions, human edits (body or Frontmatter) and other weeks' notes stay.
        """
        for key, n in list(self.notes.items()):
            m = n["meta"]
            saved = self.ownership.get(m["noteId"])
            change = links.get(Path(n["name"]).stem)
            if (
                saved is None
                or not change
                or change["week"] != n["week"]
                or n["week"] != self.week
                or n["edited"]
                or m["memoryStatus"] != "open"
                or not self._untouched(n, saved, change)
            ):
                continue
            del self.notes[key]
            del self.ownership[m["noteId"]]
            self.removed[n["name"]] = self.before[n["name"]]
        self.new_count = sum(item.get("candidateWeek") == self.week for item in self.ownership.values())
        if self.pending() < self.settings.max_pending_proposals and "open candidate limit reached" in self.warnings:
            self.warnings.remove("open candidate limit reached")
        return sorted(self.removed)

    def _untouched(self, n: Row, saved: Row, change: Row | None = None) -> bool:
        # Judge the file as it was found, not the metadata this run is about to write.
        m = _frontmatter(self.before[n["name"]].decode("utf-8-sig"))[0]
        if saved.get("handEdited"):
            return False
        found = self.found.get(n["meta"]["noteId"])
        if found:
            return bool(found == _sha256(self.before[n["name"]]))
        # Notes saved before the file hash was kept: refuse any sign of a person's hand. The title must
        # still give the file name, and the description and destination what the week's record logged.
        try:
            created = datetime.fromisoformat(str(m["created"]))
        except (KeyError, ValueError):
            return False
        named = filename(created, m["title"])[:-3]
        return (
            n["name"][:-3] == named or re.fullmatch(re.escape(named) + r"_\d+", n["name"][:-3]) is not None
        ) and (
            change is None
            or (
                change.get("description") == redact(m["description"])
                and change.get("destination", "") == redact(m.get("proposedTarget") or "")
            )
        ) and (
            m["memoryStatus"] == "open"
            and m.get("reviewStatus") == "unreviewed"
            and not m.get("appliedTo")
            and not m.get("decidedAt")
            and not m.get("decisionReason")
            and not m.get("tags")
            and str(m.get("generator", "")).startswith("tkn-genai-chat-note")
        )

    def pending(self) -> int:
        return sum(
            n["meta"]["memoryStatus"] == "open" and n["meta"]["memoryKind"] == "candidate" for n in self.notes.values()
        )

    def decisions(self) -> dict[str, Row]:
        result = {}
        for n in self.notes.values():
            m = n["meta"]
            if m["memoryStatus"] in ("adopted", "rejected") and m.get("decidedAt"):
                when = datetime.fromisoformat(str(m["decidedAt"]))
                if when.tzinfo:
                    when = when.astimezone(self.now.tzinfo)
                result[m["noteId"]] = {
                    "id": m["noteId"],
                    "week": n["week"],
                    "text": m["description"],
                    "target": m.get("proposedTarget", ""),
                    "targetKind": m["memoryKind"],
                    "status": "accepted" if m["memoryStatus"] == "adopted" else "rejected",
                    "judgedAt": when.isoformat(),
                }
        return result

    def directory(self) -> dict[str, Row]:
        return {
            k: {
                "title": m["title"],
                "description": m["description"],
                "kind": m["memoryKind"],
                "status": m["memoryStatus"],
                "body": n["body"],
            }
            for k, n in self.notes.items()
            if (m := n["meta"])
        }

    def _save(self, n: Row, action: str, why: str = "") -> None:
        meta = n["meta"]
        name = n["name"]
        saved = self.ownership.setdefault(meta["noteId"], {})
        meta["updated"] = self.stamp
        if not n["edited"] and n["week"] <= self.week:
            meta["reviewStatus"] = "unreviewed"
            saved["bodyHash"] = _sha256(n["body"].encode())
        n["week"] = saved["week"] = max(self.week, n["week"])
        prior = self.before.get(name)
        if prior is not None and not self._untouched(n, saved) and not why:
            # A person's change to the Frontmatter stays a person's change after this save.
            saved["handEdited"] = True
        self.files[name] = dump(meta, n["body"])
        saved["fileHash"] = _sha256(self.files[name])
        labels = {"candidate": "配布候補", "hypothesis": "未確認の仮説", "fact": "事実", "tendency": "観察中"}
        self.changes[name] = {
            "label": "索引から除外" if why else labels[meta["memoryKind"]],
            "link": Path(name).stem,
            "action": action,
            "description": redact(why or meta["description"]),
            "destination": "" if why else redact(meta.get("proposedTarget") or ""),
        }

    def _retire(self, n: Row, why: str) -> None:
        m = n["meta"]
        m.update(memoryStatus="retired", decisionReason=why)
        m["aiDreams"] = _unique([*m["aiDreams"], self.dream])
        self._save(n, "除外", why)

    def _match(self, op: Row, keys: set[str]) -> str:
        # A merge can carry over the source hash, title, description or body.
        # Prefer the survivor on every matching route, after human decisions.
        owners = {
            k
            for k, n in self.notes.items()
            if keys.intersection(self.ownership.get(n["meta"]["noteId"], {}).get("sources", []))
        }

        def priority(key: str) -> int:
            status = self.notes[key]["meta"]["memoryStatus"]
            if status in {"adopted", "rejected"}:
                return 0
            if status == "open":
                return 1 if key in owners else 2
            return 3

        for k in sorted(self.notes, key=priority):
            n = self.notes[k]
            m = n["meta"]
            if (
                k in owners
                or similar(op["title"], m["title"])
                or similar(op["description"], m["description"])
                or _same_body(n["body"], op)
            ):
                return k
        return ""

    def _operation(self, op: Row, notes: dict[str, Row], chats: dict[str, Row], rows: dict[str, Row]) -> str:
        verb, kind, target = op["op"], op["kind"], op["target"]
        for col in TEXTS:
            op[col] = plain(op[col])
        op["destination"] = HEADING.sub(r"\1", op["destination"])
        op["issues"] = [text for item in op["issues"] if (text := plain(item))]
        if THIRD_PARTY.search(" ".join(str(v) for v in op.values())):
            return "third-party profile"
        if any(i not in notes for i in op["diaryIds"]) or any(i not in rows for i in op["sourceIds"]):
            return "unknown evidence"
        if any(i not in chats or chats[i]["diary"] not in op["diaryIds"] for i in op["chatIds"]):
            return "uncited conversation"
        sources = [rows[i] for i in op["sourceIds"]]
        if any(ROUTE.get(r["category"]) != kind for r in sources):
            return "inventory routing mismatch"
        if sources:
            # The change journal is primary. Only an explicitly cited, matching
            # conversation can connect an inventory source to a diary.
            op["chatIds"] = [
                i
                for i in op["chatIds"]
                if any(matches_change_chat(r, notes[chats[i]["diary"]], chats[i]["label"]) for r in sources)
            ]
            op["diaryIds"] = _unique([chats[i]["diary"] for i in op["chatIds"]])
        evidence = [notes[i] for i in op["diaryIds"]]
        if _unverified_number(op, evidence, sources):
            return "quantity absent from cited evidence"
        if verb != "create" and (target not in self.notes or not target.startswith("M")):
            return "unknown target"
        if verb == "retire":
            n = self.notes[target]
            if (
                n["meta"]["memoryStatus"] != "open"
                or n["meta"]["memoryKind"] not in ("fact", "tendency")
                or n["edited"]
                or n["week"] > self.week
                or not op["reason"]
                or sources
                or not op["diaryIds"]
            ):
                return "protected retirement"
            n["meta"]["aiDailies"] = _unique(
                [*n["meta"]["aiDailies"], *(f"[[{notes[i]['link']}]]" for i in op["diaryIds"])]
            )
            n["meta"]["chatLogs"] = _unique([*n["meta"]["chatLogs"], *(chats[i]["label"] for i in op["chatIds"])])
            self._retire(n, op["reason"])
            return ""
        if (
            not sources
            and not op["diaryIds"]
            or not all(op[k] for k in ("title", "description", "conclusion", "reason"))
            or kind == "candidate"
            and not (op["change"] and op["destination"])
        ):
            return "insufficient evidence or content"
        # The same text can appear in several agents' project directories.
        keys = {
            _sha256((" ".join(r["body"].split()) or r["app"] + " " + r["path"] + " " + r["description"]).encode())
            for r in sources
        }
        same = self._match(op, keys)
        if verb == "create":
            if target:
                return "unexpected target"
            target = same
        elif same and same != target and (verb != "merge" or same not in op["mergeFrom"]):
            return "duplicate of another note"
        n = self.notes.get(target, {})
        if n and n["meta"]["memoryStatus"] != "open":
            return "closed memory"
        if any(r["memoryNote"] and r["memoryNote"] != n.get("name") for r in sources):
            return "source already used"
        # An older build can contribute evidence but cannot rewrite a later conclusion.
        backfill = bool(n and n["week"] > self.week)
        promote = bool(n and n["meta"]["memoryKind"] == "tendency" and kind == "candidate")
        if not backfill and (
            n and n["meta"]["memoryKind"] != kind and not promote or verb == "promote" and not promote
        ):
            return "invalid kind transition"
        others = []
        if verb == "merge":
            if not op["mergeFrom"] or n["edited"] or backfill:
                return "invalid merge"
            for k in _unique(op["mergeFrom"]):
                other = self.notes.get(k)
                if (
                    not other
                    or k == target
                    or other["edited"]
                    or other["week"] > self.week
                    or other["meta"]["memoryStatus"] != "open"
                    or other["meta"]["memoryKind"] not in ("tendency", "fact")
                ):
                    return "protected merge source"
                others.append(other)
        if kind == "candidate" and (not n or promote and not n["edited"] and not backfill):
            if self.pending() >= self.settings.max_pending_proposals:
                return "open candidate limit"
            if self.new_count >= self.settings.max_candidates:
                return "weekly candidate limit"
        if not n:
            name = filename(self.now, op["title"])
            occupied = {v.casefold() for v in self.before.keys() | self.files.keys()}
            i = 1
            while name.casefold() in occupied:
                i += 1
                name = filename(self.now, op["title"], f"_{i}")
            meta: Row = {
                "type": "aiMemory",
                "schemaVersion": "1.0.0",
                "title": "",
                "description": "",
                "tags": [],
                "memoryKind": kind,
                "memoryStatus": "open",
                "agents": [],
                "aiDailies": [],
                "aiDreams": [],
                "chatLogs": [],
                "proposedTarget": "",
                "appliedTo": [],
                "decidedAt": None,
                "decisionReason": None,
                "generator": self.generator,
                "reviewStatus": "unreviewed",
                "created": self.stamp,
                "updated": self.stamp,
                "noteId": str(uuid4()),
            }
            n = {"meta": meta, "name": name, "body": "", "edited": False, "week": self.week}
            self.notes[f"N{len(self.notes) + 1}"] = n
        m = n["meta"]
        labels = [chats[i]["label"] for i in op["chatIds"]]
        for r in sources:
            labels.extend(
                f"{r['agent']} {e['sessionId']}" for e in r["evidence"] if re.fullmatch(r"[\w-]+", e["sessionId"])
            )
            r["memoryNote"] = n["name"]
        links: Row = {"aiDailies": [f"[[{d['link']}]]" for d in evidence], "aiDreams": [self.dream], "chatLogs": labels}
        if backfill and all(set(links[k]).issubset(m[k]) for k in LINKS):
            return "newer evidence: links only"
        for key in LINKS:
            m[key] = _unique([*m[key], *(x for o in others for x in o["meta"][key]), *links[key]])
        saved = self.ownership.setdefault(m["noteId"], {})
        for other in others:
            keys.update(self.ownership.get(other["meta"]["noteId"], {}).get("sources", []))
        saved["sources"] = sorted(keys.union(saved.get("sources", [])))
        saved["lastEvidence"] = max(self.week, saved.get("lastEvidence", n["week"]))
        if not n["edited"] and not backfill:
            if kind == "candidate" and (not target or promote):
                saved["candidateWeek"] = self.week
                self.new_count += 1
            m.update(
                title=op["title"],
                description=op["description"],
                memoryKind=kind,
                generator=self.generator,
                proposedTarget=op["destination"] if kind in ("candidate", "hypothesis") else "",
            )
            m["agents"] = _unique(
                [
                    *m["agents"],
                    *(d["agent"] for d in evidence),
                    *(r["agent"] for r in sources),
                    *(x for o in others for x in o["meta"]["agents"]),
                ]
            )
            if kind == "hypothesis":
                m["proposedTarget"] = self.config.vault.dreams.hypothesis_target
            refs = [
                *m["aiDailies"],
                *m["chatLogs"],
                *(
                    line[2:]
                    for prior in [n, *others]
                    for line in _section(prior.get("body", ""), "根拠").splitlines()
                    if line.startswith("- Memory ")
                ),
                *(_source_line(r) for r in sources),
            ]
            n["body"] = render_body(kind, op, _unique(refs))
        for o in others:
            self._retire(o, f"{m['title']} に統合")
        self._save(n, "追加" if not target or n["name"] not in self.before else "更新")
        if backfill:
            return "newer evidence: links only"
        return "human edit: links only" if n["edited"] else ""

    def apply(
        self,
        record: Row,
        dream: str,
        diaries: list[Row],
        rows: list[Row],
        operations: list[Row],
        chats: dict[str, Row],
        visible: frozenset[str],
    ) -> None:
        self.generator = f"tkn-genai-chat-note ({record['memoryModel']})"
        self.dream = f"[[{dream}]]"
        by_id = {r["id"]: r for r in rows}
        by_diary = {d["id"]: d for d in diaries}
        for op in operations:
            # Explicit IDs must be in the model's bounded view. Implicit duplicate
            # detection in _operation still compares against the complete directory.
            if op["target"] and op["target"] not in visible:
                reason = "unknown target"
            elif not visible.issuperset(op["mergeFrom"]):
                reason = "unknown merge source"
            else:
                reason = self._operation(op, by_diary, chats, by_id)
            self.log.append(
                {
                    "op": op["op"],
                    "target": op["target"],
                    "title": op["title"],
                    "sourceIds": op["sourceIds"],
                    "reason": reason,
                }
            )
        for row in rows:
            if ROUTE.get(row["category"]) and not row["memoryNote"]:
                # Retain a reason even if the model itself capped its operations.
                why = next((e["reason"] for e in self.log if row["id"] in e["sourceIds"]), "")
                if not why and ROUTE[row["category"]] == "candidate":
                    if self.pending() >= self.settings.max_pending_proposals:
                        why = "open candidate limit"
                    elif self.new_count >= self.settings.max_candidates:
                        why = "weekly candidate limit"
                row["omitted"] = why or "no applicable operation"
        if (
            self.pending() >= self.settings.max_pending_proposals
            and "open candidate limit reached" not in self.warnings
        ):
            self.warnings.append("open candidate limit reached")
        age = self.settings.retire_after_weeks
        cutoff = week_name(self.monday - timedelta(weeks=age))
        for n in self.notes.values():
            m = n["meta"]
            saved = self.ownership.get(m["noteId"], {})
            if (
                not n["edited"]
                and m["memoryStatus"] == "open"
                and m["memoryKind"] in ("tendency", "fact")
                and n["week"] <= self.week
                and saved.get("lastEvidence", n["week"]) <= cutoff
            ):
                self._retire(n, f"{age}週にわたり根拠の追加なし")
        record["memoryInventory"] = redact_value(
            [
                {
                    **{
                        k: r[k]
                        for k in (
                            "id",
                            "date",
                            "agent",
                            "path",
                            "name",
                            "change",
                            "category",
                            "reason",
                            "destination",
                            "memoryNote",
                        )
                    },
                    "evidence": r["comparison"],
                    "omitted": r.get("omitted"),
                }
                for r in rows
            ]
        )
        record["memoryOperations"] = self.log
        record["memoryChanges"] = list(self.changes.values())
        record["memoriesWritten"] = True
        record["inventoryCounts"] = dict(Counter(r["category"] for r in rows))
        self._index()

    def _index(self) -> None:
        meta = {
            "type": "aiMemoryIndex",
            "schemaVersion": "1.0.0",
            "title": "AI Memory Index",
            "description": "採否待ち・観察中の記憶",
            "tags": [],
            "generator": self.generator,
            "reviewStatus": "unreviewed",
            "created": self.index.get("created", self.stamp),
            "updated": self.stamp,
            "noteId": self.index.get("noteId", str(uuid4())),
        }
        active = [n for n in self.notes.values() if n["meta"]["memoryStatus"] == "open"]
        lines = [""]
        for kind in KINDS:
            lines.append("## " + kind)
            for n in sorted(active, key=lambda n: n["week"], reverse=True):
                m = n["meta"]
                if m["memoryKind"] == kind:
                    alias = INVALID.sub("_", m["title"])
                    desc = plain(m["description"])[: 32 if len(active) > 83 else 90]
                    lines.append(f"- [[{Path(n['name']).stem}|{alias}]] {desc}（{n['week']}）")
        self.files[INDEX] = dump(meta, redact("\n".join(lines)) + "\n")
        if len(self.files[INDEX].splitlines()) > 100:
            self.warnings.append("memory index exceeds 100 lines: retained all open notes")
