"""Reviewable Action tasks and recoverable coordination of the Action, ledger and pending state."""

from __future__ import annotations

import codecs
import difflib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import yaml

from .ai_dailies import _replace_if_unchanged, _sha256
from .ai_daily_text import redact
from .ai_dream_evidence import active_action_paths
from .ai_dream_history import change_summary, duplicate, latest_judgments, reviewed_summary, similar
from .ai_dream_input import Row, contained, resolve_action
from .config import AppConfig
from .process_settings import ActionProposalBlockSettings
from .runtime import PipelineError, atomic_write_bytes, atomic_write_json
from .vault_actions import ActionNote, _frontmatter

ID = re.compile(r"\bP-\d{8}-\d{2,}\b")
ITEM = re.compile(r"^> - \[([ xX-])\] (.+)$")
HEAD = re.compile(r"^(#{1,6})\s+")
LOG = re.compile(r"^#{2,6}\s+(?:\d+\.\s*)?Log\b")
LINE_BREAK = re.compile(r"\r\n|\n")


def _split_lines(text: str) -> list[str]:
    """Split only on CRLF/LF so Unicode separators (e.g. U+2028, U+0085) stay intact."""
    if not text:
        return []
    parts = LINE_BREAK.split(text)
    if parts and parts[-1] == "" and (text.endswith("\n") or text.endswith("\r\n")):
        parts.pop()
    return parts


def _split_lines_keepends(text: str) -> list[str]:
    if not text:
        return []
    result: list[str] = []
    pos = 0
    for match in LINE_BREAK.finditer(text):
        result.append(text[pos : match.end()])
        pos = match.end()
    if pos < len(text):
        result.append(text[pos:])
    return result


@dataclass
class PreparedEdit:
    action: ActionNote
    additions: list[Row]
    seen: bytes
    actual: bytes
    after: bytes
    issued: list[Row]
    pending: dict[str, Row]


def _visible(lines: list[str]) -> list[int]:
    """Line indexes outside fenced code. Example callouts and headings are not editable structure."""
    fence = ""
    visible = []
    for index, line in enumerate(lines):
        marker = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        else:
            visible.append(index)
    return visible


class BlockError(ValueError):
    pass


@dataclass
class Block:
    front: list[str]
    body: list[str]
    items: dict[str, list[str]]
    bom: bool
    newline: str
    trailing: bool
    header: str | None

    @classmethod
    def read(cls, data: bytes, settings: ActionProposalBlockSettings) -> Block:
        text = data.decode("utf-8-sig")
        meta, _, error = _frontmatter(text)
        lines = _split_lines(text)
        if error or not meta or not lines or lines[0] != "---":
            raise BlockError("invalid Action frontmatter")
        end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() == "---"), -1)
        if end < 0:
            raise BlockError("missing frontmatter delimiter")
        body = lines[end + 1:]
        marker = f"[!{settings.callout}]"
        visible = _visible(body)
        marks = [i for i in visible if body[i].lstrip().casefold().startswith(f"> [!{settings.callout}".casefold())]
        items: dict[str, list[str]] = {}
        header = body[marks[0]] if marks else None
        if marks:
            start = marks[0]
            if len(marks) != 1 or any(s.strip() for s in body[:start]) or not re.fullmatch(
                    rf"> {re.escape(marker)}(?: .+)?", body[start]):
                raise BlockError("misplaced or malformed proposal callout")
            i = start + 1
            while i < len(body) and body[i].startswith(">"):
                if not ITEM.fullmatch(body[i]):
                    raise BlockError("malformed proposal checkbox")
                row = [body[i]]
                i += 1
                while i < len(body) and body[i].startswith(">    "):
                    row.append(body[i])
                    i += 1
                ids = ID.findall("\n".join(row))
                if len(ids) != 1 or ids[0] in items:
                    raise BlockError("missing or ambiguous proposal ID")
                items[ids[0]] = row
            if i < len(body) and (ID.search(body[i]) or re.match(r"^\s*- \[[ xX-]\]", body[i])):
                raise BlockError("broken proposal block boundary")
            # Detect stray proposal lines split off from the callout by blank lines or broken quotes.
            j = i
            while j < len(body) and not HEAD.match(body[j]):
                if body[j].strip() and (
                    ID.search(body[j])
                    or re.match(r"^\s*- \[[ xX-]\]", body[j])
                    or re.match(r"^>\s*- \[[ xX-]\]", body[j])
                    or body[j].startswith(">    ")
                ):
                    raise BlockError("broken proposal block boundary")
                j += 1
            if any(
                body[k].startswith(">") and (ID.search(body[k]) or re.match(r"^>\s*- \[[ xX-]\]", body[k]))
                for k in visible if k >= i
            ):
                raise BlockError("broken proposal block boundary")
            body = body[:start] + body[i:]
        elif any(ID.search(body[i]) and re.match(r"^>.*\[", body[i]) for i in visible):
            raise BlockError("proposal items without callout")
        return cls(lines[:end + 1], body, items, data.startswith(codecs.BOM_UTF8),
                   "\r\n" if "\r\n" in text else "\n", text.endswith("\n"), header)

    def serialize(self, settings: ActionProposalBlockSettings, original: bytes) -> bytes:
        block = []
        if self.items:
            title = (re.sub(r"\d+件(?=）)", f"{len(self.items)}件", self.header, count=1) if self.header
                     else f"> [!{settings.callout}] {settings.heading}（{len(self.items)}件）")
            block = [title,
                     *(line for row in self.items.values() for line in row)]
            if self.body and self.body[0].strip():
                block.append("")
        lines = [*self.front, *block, *self.body]
        endings = [self.newline] * len(lines)
        if b"\r\n" in original and b"\n" in original.replace(b"\r\n", b""):
            old = _split_lines_keepends(original.decode("utf-8-sig"))
            content = [s.rstrip("\r\n") for s in old]
            matcher = difflib.SequenceMatcher(None, content, lines, autojunk=False)
            for tag, a, b, c, d in matcher.get_opcodes():
                if tag in ("equal", "replace"):
                    for i, j in zip(range(a, b), range(c, d), strict=False):
                        endings[j] = old[i][len(content[i]):] or self.newline
        if not self.trailing:
            endings[-1] = ""
        text = "".join(line + end for line, end in zip(lines, endings, strict=True))
        return (codecs.BOM_UTF8 if self.bom else b"") + text.encode("utf-8")

    def set_key(self, key: str, value: str) -> None:
        if not key or any(c in key for c in "\r\n:#"):
            raise BlockError("invalid frontmatter key")
        document = yaml.compose("\n".join(self.front[1:-1]))
        if not isinstance(document, yaml.MappingNode) or document.flow_style:
            raise BlockError("cannot safely update flow-style or non-mapping frontmatter")
        fields = [(k, v) for k, v in document.value if isinstance(k, yaml.ScalarNode) and k.value == key]
        scalar = json.dumps(value, ensure_ascii=False)
        if not fields:
            self.front.insert(-1, f"{key}: {scalar}")
            return
        key_node, node = fields[0]
        if (len(fields) != 1 or not isinstance(node, yaml.ScalarNode)
                or key_node.start_mark.line != node.start_mark.line or node.start_mark.line != node.end_mark.line
                or self.front[node.start_mark.line + 1][node.start_mark.column:].startswith("&")):
            raise BlockError(f"cannot safely update frontmatter field {key}")
        i = node.start_mark.line + 1
        start, end = node.start_mark.column, node.end_mark.column
        if start == end and self.front[i][:start].endswith(":"):
            scalar = " " + scalar
        self.front[i] = self.front[i][:start] + scalar + self.front[i][end:]

    def section_end(self, start: int) -> int:
        match = HEAD.match(self.body[start])
        assert match
        for i in _visible(self.body):
            if i <= start:
                continue
            heading = HEAD.match(self.body[i])
            if heading and len(heading[1]) <= len(match[1]):
                return i
        return len(self.body)

    def apply_task(self, content: str, pid: str, now: datetime, tasks: str) -> None:
        def heading(pattern: str) -> int:
            return next((i for i in _visible(self.body) if re.match(pattern, self.body[i])), -1)

        start = heading(tasks)
        if start < 0:
            log = heading(LOG.pattern)
            start = len(self.body) if log < 0 else log
            self.body[start:start] = ["## Tasks", "", ""]
        # Insert before any subsection inside Gaps & Actions (such as `### 判断待ち`)
        # so an approved task is never placed under pending user decisions.
        insert_at = self.section_end(start)
        for i in _visible(self.body):
            if start < i < insert_at and HEAD.match(self.body[i]):
                insert_at = i
                break
        while insert_at > start + 1 and not self.body[insert_at - 1].strip():
            insert_at -= 1
        self.body.insert(insert_at, f"- [ ] {content}")
        log = heading(LOG.pattern)
        if log < 0:
            self.body.extend(["", "## Log", ""])
            log = len(self.body) - 2
        end = self.section_end(log)
        today = f"### {now.date()}"
        section = [i for i in _visible(self.body) if log < i < end]
        day = next((i for i in section if self.body[i] == today), -1)
        if day < 0:
            day = next((i for i in section if re.fullmatch(r"### \d{4}-\d{2}-\d{2}", self.body[i])
                        and self.body[i] > today), end)
            self.body[day:day] = [today, ""]
        self.body.insert(self.section_end(day), f"- DONE (tkn-genai-chat-note): 作業の項目に追加（{pid}） {content}")


class Proposals:
    def __init__(
        self,
        config: AppConfig,
        actions: list[ActionNote],
        now: datetime,
        run: Path,
        dry: bool,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config, self.actions, self.now, self.run, self.dry = config, actions, now, run, dry
        self._clock: Callable[[], datetime] = clock or (lambda: now)
        self.state = contained(run.parent, "proposals.json")
        self.intent = run.parent / "proposal-edit.json"
        self.ledger = contained(config.processes.data_root, "ai-dreams/judgments.jsonl")
        self.judged = latest_judgments(self.ledger)
        self.pending: dict[str, Row] = json.loads(self.state.read_text(encoding="utf-8"))["pending"] \
            if self.state.exists() else {}
        self.overlay: dict[Path, bytes] = {}
        self.foreign_ids: set[str] | None = None
        self.complete = True
        self.warnings: list[str] = []
        self.preview: list[Row] = []
        self.settings = config.processes.ai_dreams
        self.block = config.vault.actions.proposal_block

    def _current_time(self) -> datetime:
        current = self._clock()
        return current if current >= self.now else self.now

    def _activity_block_reason(self, action: ActionNote) -> str | None:
        unreadable: list[str] = []
        active = active_action_paths(self.config, self._current_time(), unreadable=unreadable)
        if unreadable:
            return f"deferred (recent chat activity unreadable: {'; '.join(dict.fromkeys(unreadable))})"
        if action.key() in active:
            return "deferred (used by a recently active conversation)"
        return None

    def _finish(self, intent: Row) -> None:
        fresh = [j for j in intent["judgments"] if j["id"] not in self.judged]
        if fresh and not self.dry:
            # Atomic append: an interruption can never leave a partial JSONL record.
            old = self.ledger.read_bytes() if self.ledger.exists() else b""
            lines = "".join(json.dumps(j, ensure_ascii=False) + "\n" for j in fresh)
            sep = b"\n" if old and not old.endswith(b"\n") else b""
            atomic_write_bytes(self.ledger, old + sep + lines.encode())
        self.judged.update({j["id"]: j for j in fresh})
        self.pending = intent["pending"]
        if not self.dry:
            audit = self.run.parent / "applied.jsonl"
            event = {k: intent[k] for k in ("editId", "action", "before", "after", "judgments", "issued")}
            # An intent can be replayed after either the ledger or the audit has reached disk.
            prior = audit.read_bytes() if audit.is_file() else b""
            if not prior or json.loads(prior.splitlines()[-1])["editId"] != event["editId"]:
                atomic_write_bytes(audit, prior + (json.dumps(event, ensure_ascii=False) + "\n").encode())
            atomic_write_json(self.state, {"schemaVersion": "1.0.0", "pending": self.pending})
            self.intent.unlink(missing_ok=True)

    def recover(self) -> None:
        if not self.intent.exists():
            return
        intent = json.loads(self.intent.read_text(encoding="utf-8"))
        action = resolve_action(intent["action"], self.actions)
        if not action or not self._safe(action):
            raise PipelineError("cannot recover proposal edit: Action unavailable")
        sha = _sha256(action.path.read_bytes())
        if sha == intent["after"]:
            self._finish(intent)
        elif sha != intent["before"]:
            raise PipelineError(f"Action changed during interrupted proposal edit: {action.relative_path}")
        elif not self.dry:
            self.intent.unlink()

    def _safe(self, action: ActionNote) -> bool:
        root = self.config.vault.actions_root
        vault = self.config.vault.root
        assert root and vault
        return (action.path.resolve().is_relative_to(root.resolve()) and root.resolve().is_relative_to(vault.resolve())
                and action.path.is_file() and not action.issues)

    def _collect_action(self, action: ActionNote, page: Block, pending: dict[str, Row]) -> list[Row]:
        judgments = []
        for pid, item in self.pending.items():
            if item["action"] != action.relative_path:
                continue
            row = page.items.get(pid)
            mark = row[0][5].lower() if row else ""
            reason = ""
            if mark == "x":
                status = "accepted"
                assert row
                # Honor the wording the reviewer actually checked. An ID may instead
                # be on a separate indented evidence line in a shared proposal block.
                checked = ITEM.fullmatch(row[0])
                assert checked
                reviewed = redact(re.sub(rf"[（(]?{re.escape(pid)}[)）]?", "", checked[2]).strip())
                if not reviewed:
                    raise BlockError(f"empty accepted proposal {pid}")
                page.apply_task(reviewed, pid, self.now, self.config.vault.actions.sections.tasks)
                summary = reviewed_summary(reviewed, item["target"])
                proposed = change_summary(item)
                item = {**item, "changeSummary": summary, "text": reviewed, "content": reviewed}
                if proposed.rstrip("。") != summary.rstrip("。"):
                    # Keep the originally issued edit recognizable on a rebuild of its source week.
                    item["proposedChangeSummary"] = proposed
                item.pop("expectedEffect", None)
                if "。効果：" in reviewed:
                    item["expectedEffect"] = reviewed.partition("。効果：")[2]
            elif not row or mark == "-":
                status = "rejected"
                if row:
                    reason = row[0][8:].replace(item["content"], "").replace(pid, "").strip(" （）／:：-")
                    reason = re.sub(r"^理由[：:]\s*", "", reason)
                else:
                    reason = "ブロックから削除"
            elif date.fromisoformat(item["issuedAt"][:10]) < (
                    self.now.date() - timedelta(days=self.settings.stale_proposal_days)):
                status = "expired"
            else:
                continue
            judgments.append({**item, "status": status, "reason": redact(reason), "judgedAt": self.now.isoformat()})
            page.items.pop(pid, None)
            del pending[pid]
        return judgments

    def _add_tasks(self, page: Block, pending: dict[str, Row], additions: list[Row]) -> list[Row]:
        issued = []
        for item in additions:
            occupied = pending.keys() | (self.foreign_ids or set()) | page.items.keys()
            if len(page.items) >= self.block.max_items or len(occupied) >= self.settings.max_pending_proposals:
                break
            prefixes = (item["target"] + "に", item["target"] + " に ")
            if any(duplicate(item, p) for p in pending.values()) or any(
                    similar(change_summary(item), reviewed_summary(r[0][8:].split("（P-")[0], item["target"]))
                    for r in page.items.values() if r[0][8:].startswith(prefixes)):
                continue
            pid = item["id"]
            if pid in occupied:
                continue
            page.items[pid] = [f"> - [ ] {item['content']}（{pid}）"]
            pending[pid] = item
            issued.append(item)
        return issued

    def _plan_edit(
        self, action: ActionNote, additions: list[Row], *, collect: bool, pending_base: dict[str, Row]
    ) -> tuple[PreparedEdit | None, list[Row]]:
        if not self._safe(action):
            self.complete = False
            self.warnings.append(f"{action.relative_path}: unsafe or unreadable Action")
            return None, []
        path = action.path
        try:
            actual = path.read_bytes()
            owned = path in self.overlay and (self.dry or actual == self.overlay[path])
            seen = self.overlay[path] if self.dry and owned else actual
            check_now = self._current_time()
            if not owned and check_now.timestamp() - path.stat().st_mtime < timedelta(minutes=30).total_seconds():
                self.complete = False
                self.warnings.append(f"{action.relative_path}: deferred (modified within 30 minutes)")
                return None, []
            if reason := self._activity_block_reason(action):
                self.complete = False
                self.warnings.append(f"{action.relative_path}: {reason}")
                return None, []
            page = Block.read(seen, self.block)
            initial_ids = set(page.items)
            pending = dict(pending_base)
            judgments = self._collect_action(action, page, pending) if collect else []
            issued = self._add_tasks(page, pending, additions)
            if not judgments and not issued:
                return None, []
            if issued:
                review = self.config.vault.review_status
                page.set_key(review.key, review.unreviewed)
                updated = self.config.vault.actions.frontmatter.updated
                if updated:
                    page.set_key(updated, self.now.isoformat(timespec="seconds"))
            changed = issued or initial_ids != set(page.items) or (page.header and not page.items)
            after = page.serialize(self.block, seen) if changed else seen
        except (OSError, UnicodeError, BlockError) as exc:
            self.complete = False
            self.warnings.append(f"{action.relative_path}: {exc}")
            return None, []
        return PreparedEdit(action, additions, seen, actual, after, issued, pending), judgments

    def _apply_prepared(
        self, planned: PreparedEdit, judgments: list[Row], *, collect: bool, retry: bool = True
    ) -> list[Row]:
        action = planned.action
        path = action.path
        intent = {"editId": uuid4().hex, "issued": planned.issued, "action": action.relative_path,
                  "before": _sha256(planned.seen), "after": _sha256(planned.after),
                  "pending": planned.pending, "judgments": judgments}
        if not self.dry:
            if reason := self._activity_block_reason(action):
                self.complete = False
                self.warnings.append(f"{action.relative_path}: {reason}")
                return []
            atomic_write_json(self.intent, intent)
            if not self._safe(action):
                outcome = "changed"
            elif planned.seen == planned.after:
                outcome = "written" if path.read_bytes() == planned.actual else "changed"
            else:
                outcome = _replace_if_unchanged(path, planned.after, planned.actual)
            if outcome != "written":
                self.intent.unlink()
                if retry and outcome == "changed":
                    return self._edit(action, planned.additions, collect=collect, retry=False)
                self.complete = False
                self.warnings.append(f"{action.relative_path}: deferred (concurrent edit)")
                return []
        else:
            diff = difflib.unified_diff(_split_lines_keepends(planned.seen.decode("utf-8-sig")),
                                        _split_lines_keepends(planned.after.decode("utf-8-sig")),
                                        fromfile=action.relative_path, tofile=action.relative_path)
            self.preview.append({"action": action.relative_path, "judgments": judgments,
                                 "issued": planned.issued, "diff": redact("".join(diff))})
            atomic_write_json(self.run / "proposals-preview" / "changes.json", self.preview)
        self._finish(intent)
        self.overlay[path] = planned.after
        return planned.issued

    def _edit(self, action: ActionNote, additions: list[Row], *, collect: bool, retry: bool = True) -> list[Row]:
        planned, judgments = self._plan_edit(action, additions, collect=collect, pending_base=self.pending)
        if planned is None:
            return []
        return self._apply_prepared(planned, judgments, collect=collect, retry=retry)

    def collect(self) -> None:
        self.recover()
        for name in sorted({p["action"] for p in self.pending.values()}):
            action = resolve_action(name, self.actions)
            if action:
                self._edit(action, [], collect=True)
            else:
                self.complete = False
                self.warnings.append(f"{name}: tracked Action unavailable")

    def prepare_publish(self, candidates: list[Row], week: str, sunday: date) -> list[PreparedEdit]:
        groups: dict[str, list[Row]] = {}
        if not candidates:
            return []
        if self.foreign_ids is None:
            self.foreign_ids = set()
            marker = f"[!{self.block.callout}]".encode()
            for existing_action in self.actions:
                if not self._safe(existing_action):
                    continue
                try:
                    content = self.overlay.get(existing_action.path)
                    if content is None:
                        content = existing_action.path.read_bytes()
                    if marker in content:
                        self.foreign_ids.update(Block.read(content, self.block).items.keys() - self.pending.keys())
                except (BlockError, OSError, UnicodeError) as exc:
                    self.warnings.append(f"{existing_action.relative_path}: {exc}")
        used = set(self.pending) | set(self.judged) | self.foreign_ids
        prefix = f"P-{sunday:%Y%m%d}-"
        seq = max((int(pid[len(prefix):]) for pid in used if pid.startswith(prefix)), default=0)
        issued_before = [p for p in [*self.pending.values(), *self.judged.values()] if p["week"] == week]
        for c in candidates:
            existing = next((p for p in issued_before if duplicate(c, p)), None)
            if existing:
                if existing["id"] in self.pending:
                    c["proposalId"] = existing["id"]
                continue
            if any(duplicate(c, p) for p in self.judged.values() if p["status"] == "rejected"):
                continue
            if any(duplicate(c, p) and p.get("diaries") == c["diaries"]
                   for p in self.judged.values() if p["status"] == "expired"):
                continue
            name = c["target"] if c["targetKind"] == "action" else self.config.vault.dreams.target_action
            action = resolve_action(name, self.actions)
            if not action:
                self.warnings.append(f"no destination Action for {c['target']}")
                continue
            if seq >= 99:
                self.warnings.append(f"{week}: all two-digit proposal IDs are in use")
                continue
            seq += 1
            task_text = f"{c['target']} に {change_summary(c).rstrip('。')}"
            if "expectedEffect" in c:
                task_text += f"。効果：{c['expectedEffect']}"
            groups.setdefault(action.relative_path, []).append(
                {**c, "kind": "task", "id": f"{prefix}{seq:02}", "week": week, "issuedAt": self.now.isoformat(),
                 "content": task_text, "action": action.relative_path})
        remaining = max(0, self.settings.max_candidates - len(issued_before))
        staged_pending = dict(self.pending)
        prepared: list[PreparedEdit] = []
        for name, additions in groups.items():
            action = resolve_action(name, self.actions)
            assert action
            if not remaining:
                break
            planned, _ = self._plan_edit(action, additions[:remaining], collect=False, pending_base=staged_pending)
            if planned is None:
                continue
            staged_pending = dict(planned.pending)
            prepared.append(planned)
            for p in planned.issued:
                remaining -= 1
                next(c for c in candidates if duplicate(c, p))["proposalId"] = p["id"]
            if self.dry:
                self._apply_prepared(planned, [], collect=False)
        return prepared

    def commit_publish(self, prepared: list[PreparedEdit]) -> set[str]:
        if self.dry:
            return {p["id"] for edit in prepared for p in edit.issued}
        committed: set[str] = set()
        for planned in prepared:
            merged_pending = {**self.pending, **{p["id"]: p for p in planned.issued}}
            updated = PreparedEdit(
                planned.action, planned.additions, planned.seen, planned.actual, planned.after,
                planned.issued, merged_pending,
            )
            actually_issued = self._apply_prepared(updated, [], collect=False)
            committed.update(p["id"] for p in actually_issued)
        return committed

    def publish(self, candidates: list[Row], week: str, sunday: date) -> None:
        prepared = self.prepare_publish(candidates, week, sunday)
        self.commit_publish(prepared)
