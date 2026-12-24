"""The Skill review-ai-memories: its script, and that the CLI reads the decisions it writes."""

import importlib.util
import io
import json
import re
import subprocess
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import pytest
import yaml
from test_ai_dreams import NEXT, offline
from test_ai_memories import memories, model, op, project, refresh, run

from tkn_genai_chat_note.config import CONFIG_SCHEMA_VERSION
from tkn_genai_chat_note.process_settings import MEMORY_STAGING

SKILL = Path(__file__).resolve().parents[1] / "skills" / "review-ai-memories"
SCRIPT = SKILL / "scripts" / "memory_notes.py"
KEYS = ["type", "schemaVersion", "title", "description", "tags", "memoryKind", "memoryStatus", "agents",
        "aiDailies", "aiDreams", "chatLogs", "proposedTarget", "appliedTo", "decidedAt", "decisionReason",
        "generator", "reviewStatus", "created", "updated", "noteId"]
DECISION = {"memoryStatus", "appliedTo", "decidedAt", "decisionReason", "updated"}
BODY = "\n## 内容\n\n置換で作成日時が変わる: 例。\n\n## 根拠\n\n- [[20261207 Claude Code]]\n- Claude Code abc\n"


def note(kind="candidate", status="open", title="Lookup order", note_id="c8225a62", target="AGENTS.md",
         applied="[]", decided="", reason="", body=BODY):
    lines = ["---", "type: aiMemory", 'schemaVersion: "1.0.0"', f'title: "{title}"', 'description: "説明: 例。"',
             "tags: []", f"memoryKind: {kind}", f"memoryStatus: {status}", 'agents: ["Claude Code"]',
             'aiDailies: ["[[20261207 Claude Code]]"]', 'aiDreams: ["[[2026-W50 AI]]"]',
             'chatLogs: ["Claude Code abc"]', f'proposedTarget: "{target}"', f"appliedTo: {applied}",
             f"decidedAt: {decided}".rstrip(), f"decisionReason: {reason}".rstrip(),
             'generator: "tkn-genai-chat-note (example-model)"', "reviewStatus: unreviewed",
             'created: "2026-12-14T06:00:00+09:00"', 'updated: "2026-12-14T06:00:00+09:00"',
             f'noteId: "{note_id}"', "---"]
    return "\n".join(lines) + "\n" + body


def blocks(text):
    """Frontmatter key -> its raw lines, and the body."""
    head, body = text.split("\n---\n", 1)
    result, key = {}, None
    for line in head.split("\n")[1:]:
        if line[:1].isalpha():
            key = line.split(":")[0]
        result.setdefault(key, []).append(line)
    return result, body


class ReviewAiMemoriesTest(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def folder(self, tmp_path):
        self.dir = tmp_path / "aiMemories"
        self.dir.mkdir()

    def put(self, name, text, newline="\n"):
        path = self.dir / name
        path.write_bytes(text.replace("\n", newline).encode("utf-8"))
        return path

    def run_script(self, *args):
        proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, encoding="utf-8")
        return proc.returncode, json.loads(proc.stdout)

    def test_list_shows_open_candidates_and_hypotheses_in_staging_order(self):
        self.put("20261214T060000+0900_b.md", note(title="b", note_id="1"))
        self.put("20261214T060000+0900_a.md", note(title="a", note_id="2"))
        self.put("20261214T060000+0900_h.md", note("hypothesis", title="h", note_id="3", target="profile/me/"))
        self.put("20261214T060000+0900_t.md", note("tendency", title="t", note_id="4", target=""))
        self.put("20261214T060000+0900_done.md", note(status="adopted", title="done", note_id="5",
                                                       applied='["x"]', decided='"2026-12-14T07:00:00+09:00"'))
        self.put("20261214T060000+0900_new.md", note(title="new", note_id="6"))
        self.put("other.md", "---\ntype: memo\n---\n")
        self.put("broken.md", "no frontmatter\n")
        self.put("AI Memory Staging.md", "---\ntype: aiMemoryStaging\n---\n\n## candidate\n"
                 "- [[20261214T060000+0900_b|b]] 説明（2026-W50）\n- [[20261214T060000+0900_a|a]] 説明（2026-W50）\n"
                 "- [[20261214T060000+0900_done|done]] 説明（2026-W50）\n- [[20261214T060000+0900_gone|gone]] 説明\n"
                 "## hypothesis\n- [[20261214T060000+0900_h|h]] 説明（2026-W50）\n")
        code, result = self.run_script("list", "--dir", str(self.dir))
        self.assertEqual(code, 0)
        self.assertEqual([item["title"] for item in result["notes"]], ["b", "a", "new", "h"])
        self.assertEqual([item["inStaging"] for item in result["notes"]], [True, True, False, True])
        self.assertEqual(list(result["notes"][0]), ["file", "title", "description", "memoryKind", "memoryStatus",
                                                    "proposedTarget", "inStaging"])
        code, detailed = self.run_script("list", "--dir", str(self.dir), "--details")
        first = detailed["notes"][0]
        self.assertEqual((first["aiDailies"], first["chatLogs"], first["proposedTarget"], first["appliedTo"]),
                         (["[[20261207 Claude Code]]"], ["Claude Code abc"], "AGENTS.md", []))
        self.assertEqual(result["staging"], {
            "exists": True, "listed": 5,
            "listedButNotOpen": ["20261214T060000+0900_done"],
            "listedButMissing": ["20261214T060000+0900_gone"],
            "openButNotListed": ["20261214T060000+0900_new", "20261214T060000+0900_t"]})
        self.assertEqual(result["counts"]["candidate"], {"open": 3, "adopted": 1, "rejected": 0, "retired": 0})
        self.assertEqual(result["skipped"], [{"file": "broken.md", "reason": "no frontmatter"}])
        code, result = self.run_script("list", "--dir", str(self.dir), "--kind", "all", "--status", "all")
        self.assertEqual(len(result["notes"]), 6)

    def test_list_stops_when_the_folder_is_missing(self):
        code, result = self.run_script("list", "--dir", str(self.dir / "none"))
        self.assertEqual(code, 2)
        self.assertIn("memory folder not found", result["errors"][0])

    def test_adopt_changes_only_the_decision_keys(self):
        path = self.put("20261214T060000+0900_a.md", note())
        before = path.read_text(encoding="utf-8")
        args = ("decide", "--note", str(path), "--adopt", "--applied-to", 'repo docs/x.md「節: "A"」',
                "--applied-to", "notes profile/me/style.md", "--reason", "切り替えやすいから。",
                "--decided-at", "2026-12-14T09:00:00+09:00")
        code, result = self.run_script(*args)
        self.assertEqual((code, result["written"], result["decision"]), (0, False, "adopted"))
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(set(result["changes"]), DECISION)
        code, result = self.run_script(*args, "--write")
        self.assertEqual((code, result["written"], result["errors"]), (0, True, []))
        after = path.read_bytes()
        self.assertNotIn(b"\r", after)
        self.assertFalse(after.startswith(b"\xef\xbb\xbf"))
        old, old_body = blocks(before)
        new, new_body = blocks(after.decode("utf-8"))
        self.assertEqual(list(new), KEYS)
        self.assertEqual(new_body, old_body)
        self.assertEqual({key for key in KEYS if old[key] != new[key]}, DECISION)
        self.assertEqual(new["memoryStatus"], ["memoryStatus: adopted"])
        self.assertEqual(new["appliedTo"], ['appliedTo: ["repo docs/x.md「節: \\"A\\"」", '
                                            '"notes profile/me/style.md"]'])
        self.assertEqual(new["decidedAt"], ['decidedAt: "2026-12-14T09:00:00+09:00"'])
        self.assertEqual(new["decisionReason"], ['decisionReason: "切り替えやすいから。"'])
        updated = datetime.fromisoformat(json.loads(new["updated"][0].split(": ", 1)[1]))
        self.assertIsNotNone(updated.tzinfo)
        self.assertGreater(updated, datetime.fromisoformat("2026-12-14T09:00:00+09:00"))
        # A decided note is closed: a second decision does not overwrite the first.
        code, result = self.run_script("decide", "--note", str(path), "--reject", "--reason", "x", "--write")
        self.assertEqual(code, 2)
        self.assertIn("Only an open note", result["errors"][0])
        self.assertEqual(path.read_bytes(), after)
        code, result = self.run_script("list", "--dir", str(self.dir), "--status", "adopted", "--details")
        self.assertEqual(result["notes"][0]["appliedTo"],
                         ['repo docs/x.md「節: "A"」', "notes profile/me/style.md"])

    def test_reject_writes_the_reason_and_keeps_applied_to(self):
        path = self.put("20261214T060000+0900_h.md", note("hypothesis", target="profile/me/"))
        before = path.read_text(encoding="utf-8")
        code, result = self.run_script("decide", "--note", str(path), "--reject", "--reason",
                                       ' 本人: "違う" と答えた。 ', "--write")
        self.assertEqual((code, result["written"], result["decision"]), (0, True, "rejected"))
        self.assertEqual(result["decisionReason"], '本人: "違う" と答えた。')
        old, old_body = blocks(before)
        new, new_body = blocks(path.read_text(encoding="utf-8"))
        self.assertEqual(new_body, old_body)
        self.assertEqual({key for key in KEYS if old[key] != new[key]}, DECISION - {"appliedTo"})
        self.assertEqual(new["memoryStatus"], ["memoryStatus: rejected"])
        self.assertEqual(new["appliedTo"], ["appliedTo: []"])
        self.assertEqual(new["decisionReason"], ['decisionReason: "本人: \\"違う\\" と答えた。"'])
        self.assertEqual(new["decidedAt"][0].split(": ", 1)[1], new["updated"][0].split(": ", 1)[1])

    def test_a_note_rewritten_by_obsidian_keeps_its_newlines_and_other_lines(self):
        # Obsidian's property editor writes lists as blocks, and a synced note can have CRLF.
        text = note().replace("appliedTo: []\n", "appliedTo:\n").replace(
            'chatLogs: ["Claude Code abc"]', 'chatLogs:\n  - Claude Code abc\n  - "Codex def"')
        path = self.put("20261214T060000+0900_a.md", text, newline="\r\n")
        before = path.read_bytes()
        code, result = self.run_script("list", "--dir", str(self.dir), "--details")
        self.assertEqual(result["notes"][0]["chatLogs"], ["Claude Code abc", "Codex def"])
        code, result = self.run_script("decide", "--note", str(path), "--adopt", "--applied-to", "repo a.md",
                                       "--reason", "x", "--write")
        self.assertEqual((code, result["written"]), (0, True))
        after = path.read_bytes()
        self.assertNotIn(b"\n", after.replace(b"\r\n", b""))
        self.assertIn(b'\r\nappliedTo: ["repo a.md"]\r\ndecidedAt: "', after)
        self.assertIn(b'chatLogs:\r\n  - Claude Code abc\r\n  - "Codex def"\r\n', after)
        self.assertEqual(after.split(b"\r\n---\r\n", 1)[1], before.split(b"\r\n---\r\n", 1)[1])
        path.write_bytes(before)
        code, result = self.run_script("decide", "--note", str(path), "--reject", "--reason", "違う。", "--write")
        self.assertEqual((code, result["written"], result["appliedTo"]), (0, True, []))
        self.assertIn(b'\r\nmemoryStatus: rejected\r\n', path.read_bytes())
        self.assertIn(b'\r\nappliedTo: []\r\ndecidedAt: "', path.read_bytes())

    def test_lines_between_keys_and_quoted_values_with_comments_are_kept(self):
        text = note().replace("---\ntype: aiMemory", "---\n# 手で足した注記\n\ntype: aiMemory").replace(
            "memoryStatus: open\n", 'memoryStatus: "open" # 採否待ち\n# 次の行は根拠\n').replace(
            'title: "Lookup order"', "title: 'It''s # not a comment'")
        path = self.put("20261214T060000+0900_a.md", text)
        code, result = self.run_script("list", "--dir", str(self.dir))
        self.assertEqual([item["title"] for item in result["notes"]], ["It's # not a comment"])
        code, result = self.run_script("decide", "--note", str(path), "--adopt", "--applied-to", "repo a.md",
                                       "--reason", "x", "--write")
        self.assertEqual((code, result["written"]), (0, True))
        after = path.read_text(encoding="utf-8")
        self.assertTrue(after.startswith("---\n# 手で足した注記\n\ntype: aiMemory\n"))
        self.assertIn("memoryStatus: adopted # 採否待ち\n# 次の行は根拠\nagents:", after)
        self.assertEqual(after.count("\n"), text.count("\n"))

    def test_values_edited_by_hand_are_read(self):
        text = note(applied="[ ]", decided="Null")
        for old, new in (
            ("type: aiMemory", "type: # checked\n  aiMemory"),
            ('agents: ["Claude Code"]', "agents: [Claude Code, Codex owner's]  # it's fine"),
            ('aiDailies: ["[[20261207 Claude Code]]"]', "aiDailies: ['[[It''s, okay]]', b]"),
            ('chatLogs: ["Claude Code abc"]', "chatLogs: # checked\n  - Claude Code abc\n  - Codex def"),
        ):
            text = text.replace(old, new)
        path = self.put("20261214T060000+0900_a.md", text)
        code, result = self.run_script("list", "--dir", str(self.dir), "--details")
        self.assertEqual((code, result["skipped"], len(result["notes"])), (0, [], 1))
        self.assertEqual(result["notes"][0]["agents"], ["Claude Code", "Codex owner's"])
        self.assertEqual(result["notes"][0]["aiDailies"], ["[[It's, okay]]", "b"])
        self.assertEqual(result["notes"][0]["chatLogs"], ["Claude Code abc", "Codex def"])
        code, result = self.run_script("decide", "--note", str(path), "--reject", "--reason", "x", "--write")
        self.assertEqual((code, result["appliedTo"]), (0, []))

    def test_comments_inside_values_and_mixed_newlines_are_kept(self):
        text = note().replace(
            'chatLogs: ["Claude Code abc"]', "chatLogs:\n- Claude Code abc\n# 途中の注記\n- Codex def").replace(
            'aiDailies: ["[[20261207 Claude Code]]"]',
            'aiDailies: ["[[20261207 Claude Code]]", \'a "b", c\'] # 旧 ]').replace(
            "decidedAt:\n", "decidedAt: # まだ\n  # 字下げした注記\n").replace(
            "decisionReason:\n", 'decisionReason: ""\n').replace("memoryStatus: open\n", "memoryStatus: open\r\n")
        path = self.put("20261214T060000+0900_a.md", text)
        code, result = self.run_script("list", "--dir", str(self.dir), "--details")
        self.assertEqual(result["notes"][0]["chatLogs"], ["Claude Code abc", "Codex def"])
        self.assertEqual(result["notes"][0]["aiDailies"], ["[[20261207 Claude Code]]", 'a "b", c'])
        code, result = self.run_script("decide", "--note", str(path), "--adopt", "--applied-to", "repo a.md",
                                       "--reason", "x", "--write")
        self.assertEqual((code, result["written"], result["decisionReason"]), (0, True, "x"))
        after = path.read_bytes().decode("utf-8")
        self.assertIn("memoryStatus: adopted\r\nagents:", after)
        self.assertIn("chatLogs:\n- Claude Code abc\n# 途中の注記\n- Codex def\n", after)
        self.assertRegex(after, r'decidedAt: "[^"]+" # まだ\n  # 字下げした注記\ndecisionReason: "x"\n')
        self.assertEqual(after.count("\r"), 1)

    def test_a_failed_write_puts_the_note_back(self):
        spec = importlib.util.spec_from_file_location("memory_notes", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        path = self.put("20261214T060000+0900_a.md", note())
        before = path.read_bytes()
        real_open = Path.open

        class Failing:
            """A file whose first write stops halfway, as on a full disk."""

            def __init__(self, handle):
                self.handle, self.failed = handle, False

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def __getattr__(self, name):
                return getattr(self.handle, name)

            def write(self, data):
                if not self.failed:
                    self.failed = True
                    self.handle.write(data[:40])
                    raise OSError("disk full")
                return self.handle.write(data)

        def fake_open(self, mode="r", *args, **kwargs):
            handle = real_open(self, mode, *args, **kwargs)
            return Failing(handle) if mode == "r+b" else handle

        out = io.StringIO()
        with mock.patch.object(Path, "open", fake_open), mock.patch.object(sys, "stdout", out):
            code = module.main(["decide", "--note", str(path), "--adopt", "--applied-to", "repo a.md",
                                "--reason", "x", "--write"])
        result = json.loads(out.getvalue())
        self.assertEqual((code, result["written"]), (2, False))
        self.assertIn("disk full", result["errors"][0])
        self.assertIn("put back as it was", result["errors"][0])
        self.assertEqual(path.read_bytes(), before)

        # Written, but the check after it could not read the note: that is not "nothing was written".
        real_read = Path.read_bytes
        reads = []

        def fake_read(self):
            reads.append(self)
            if len(reads) == 2:
                raise OSError("sharing violation")
            return real_read(self)

        out = io.StringIO()
        with mock.patch.object(Path, "read_bytes", fake_read), mock.patch.object(sys, "stdout", out):
            code = module.main(["decide", "--note", str(path), "--adopt", "--applied-to", "repo a.md",
                                "--reason", "x", "--write"])
        result = json.loads(out.getvalue())
        self.assertEqual((code, result["written"]), (2, True))
        self.assertIn("reading it back failed", result["errors"][0])
        self.assertIn(b"memoryStatus: adopted", path.read_bytes())

    def test_a_hypothesis_adopted_elsewhere_than_proposed_warns(self):
        path = self.put("20261214T060000+0900_h.md", note("hypothesis", target="profile/me/"))
        code, result = self.run_script("decide", "--note", str(path), "--adopt", "--applied-to", "repo AGENTS.md",
                                       "--reason", "x")
        self.assertEqual(code, 0)
        self.assertIn("profile/me;", result["warnings"][0])
        code, result = self.run_script("decide", "--note", str(path), "--adopt", "--applied-to",
                                       "notes profile/me/style.md「節」", "--reason", "x")
        self.assertEqual(result["warnings"], [])
        for target, applied, expected in (
            ("profile/me", "notes profile/me-old.md", 1),
            ("profile/me", "notes profile/me.md", 0),
            ("profile.md", "repo AGENTS.md", 1),
            ("profile.md", "notes profile.md「節」", 0),
        ):
            with self.subTest(target=target, applied=applied):
                path = self.put("20261214T060000+0900_p.md", note("hypothesis", target=target))
                code, result = self.run_script("decide", "--note", str(path), "--adopt", "--applied-to", applied,
                                               "--reason", "x")
                self.assertEqual((code, len(result["warnings"])), (0, expected))
        # The default of notes.dreams.hypothesis_target is a name, which no destination can be compared with.
        path = self.put("20261214T060000+0900_n.md", note("hypothesis", target="本人についてのノート"))
        code, result = self.run_script("decide", "--note", str(path), "--adopt", "--applied-to", "repo AGENTS.md",
                                       "--reason", "x")
        self.assertEqual((code, result["warnings"]), (0, []))

    def test_decide_stops_without_writing(self):
        good = self.put("20261214T060000+0900_a.md", note())
        staging = self.put("AI Memory Staging.md", "---\ntype: aiMemoryStaging\n---\n")
        memo = self.put("memo.md", "---\ntype: memo\n---\n")
        rejected = self.put("r.md", note(status="rejected", decided='"2026-12-14T07:00:00+09:00"', reason='"x"'))
        half = self.put("half.md", note(applied='["x"]'))
        null_item = self.put("null.md", note(applied="[null]"))
        unclosed = self.put("unclosed.md", note(applied="["))
        block = self.put("block.md", note().replace("decidedAt:\n", "decidedAt:\n  2026-12-14\n"))
        undated = self.put("undated.md", note().replace('created: "2026-12-14T06:00:00+09:00"', "created:"))
        naive = self.put("naive.md", note().replace('created: "2026-12-14T06:00:00+09:00"',
                                                    'created: "2026-12-14T06:00:00"'))
        stray = self.put("stray.md", note().replace("tags: []\n", 'tags: []\n"extra key": "keep"\n'))
        folded = self.put("folded.md", note().replace("type: aiMemory\n", "type: aiMemory\n  archive\n"))
        late = self.put("late.md", note().replace('created: "2026-12-14T06:00:00+09:00"',
                                                  "created: 2026-12-14T06:00:00+09:00\n  ごろ"))
        nbsp = self.put("nbsp.md", note(applied="\u00a0[]"))
        anchored = self.put("anchored.md", note().replace(
            'updated: "2026-12-14T06:00:00+09:00"', 'updated: &stamp "2026-12-14T06:00:00+09:00"'))
        not_open = self.put("not_open.md", note().replace("memoryStatus: open", "memoryStatus: open\u00a0# 要確認"))
        literal = self.put("literal.md", note().replace("type: aiMemory\n", "type: |\n  aiMemory\n"))
        unclosed_links = self.put("links.md", note().replace(
            'aiDailies: ["[[20261207 Claude Code]]"]', 'aiDailies: ["[[20261207 Claude Code]]"'))
        nested = self.put("nested.md", note().replace(
            'updated: "2026-12-14T06:00:00+09:00"', 'updated: [&stamp "2026-12-14T06:00:00+09:00"]'))
        short = self.put("short.md", note().replace("decisionReason:\n", ""))
        adopt = ("--adopt", "--applied-to", "repo a.md", "--reason", "x")
        cases = [
            ((good, "--adopt", "--reason", "x"), "--adopt needs --applied-to"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "  "), "--applied-to is empty"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "a\nb"), "line break"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo a.md", "--applied-to", "repo a.md"), "repeats"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo a.md\n"), "line break"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo a\u2028b.md"), "line break"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "AGENTS.md"), "needs a place name"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo C:/x/a.md"), "absolute path"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo \\\\nas\\a.md"), "absolute path"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo ~/a.md"), "absolute path"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo /x/a.md"), "absolute path"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo /"), "absolute path"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo ../other.md"), "leaves its place"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo docs\\..\\..\\a.md"), "leaves its place"),
            ((good, *adopt, "--decided-at", "2026-12-14T09:00:00+09:60"), "needs a UTC offset"),
            ((good, "--adopt", "--reason", "x", "--applied-to", "repo \\Users\\x\\a.md"), "absolute path"),
            ((good, "--adopt", "--applied-to", "repo a.md"), "--reason is empty"),
            ((good, "--adopt", "--applied-to", "repo a.md", "--reason", "x" * 201), "longer than 200"),
            ((good, "--reject"), "--reason is empty"),
            ((good, "--reject", "--reason", "x" * 201), "longer than 200"),
            ((good, "--reject", "--reason", "x\n"), "line break"),
            ((good, "--reject", "--reason", "x\uffff"), "line break"),
            ((nested, *adopt), "updated is a list"),
            ((good, "--reject", "--reason", "x", "--applied-to", "a"), "--applied-to goes with --adopt"),
            ((good, *adopt, "--decided-at", ""), "not ISO 8601"),
            ((good, *adopt, "--decided-at", "2026-12-14\n09:00:00+09:00"), "line break"),
            ((good, *adopt, "--decided-at", "2026-12-14T05:59:59.900+09:00"), "before created"),
            ((good, *adopt, "--decided-at", "2026-12-14T09:00:00"), "needs a UTC offset"),
            ((good, *adopt, "--decided-at", "2026-12-13T09:00:00+09:00"), "before created"),
            ((good, *adopt, "--decided-at", "2999-01-01T00:00:00+09:00"), "in the future"),
            ((staging, *adopt), "not a memory note"),
            ((memo, *adopt), "not aiMemory"),
            ((rejected, *adopt), "memoryStatus is 'rejected'"),
            ((half, *adopt), "already has appliedTo"),
            ((null_item, *adopt), "already has appliedTo"),
            ((unclosed, "--reject", "--reason", "x"), "a list is not closed"),
            ((block, *adopt), "more than one line: decidedAt"),
            ((undated, *adopt), "created is not ISO 8601"),
            ((naive, *adopt), "created needs a UTC offset"),
            ((stray, *adopt), "frontmatter line is not understood"),
            ((folded, *adopt), "not aiMemory"),
            ((late, *adopt), "created is not ISO 8601"),
            ((nbsp, "--reject", "--reason", "x"), "already has appliedTo"),
            ((anchored, *adopt), "not a plain one: updated"),
            ((not_open, *adopt), "Only an open note"),
            ((literal, *adopt), "not aiMemory"),
            ((unclosed_links, *adopt), "a list is not closed"),
            ((short, *adopt), "frontmatter lacks decisionReason"),
            ((self.dir / "none.md", *adopt), "note not found"),
        ]
        for (path, *args), message in cases:
            with self.subTest(message=message):
                before = path.read_bytes() if path.exists() else None
                code, result = self.run_script("decide", "--note", str(path), *args, "--write")
                self.assertEqual((code, result["written"]), (2, False))
                self.assertIn(message, result["errors"][0])
                self.assertEqual(path.read_bytes() if path.exists() else None, before)


def script(*args):
    proc = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, encoding="utf-8")
    result = json.loads(proc.stdout)
    assert proc.returncode == 0, result
    return result


def test_the_cli_reads_the_decisions_the_skill_writes(tmp_path, monkeypatch):
    # The notes come from ai-dreams build itself, so a change of their form that the script cannot follow fails here.
    cfg, folder = project(tmp_path)
    cfg.notes.dreams.hypothesis_target = "profile/me"
    calls = offline(monkeypatch, model([op("入口"), op("検証"), op("選択", "hypothesis"), op("参照", "fact")]))
    assert run(cfg)["complete"]
    listed = script("list", "--dir", folder, "--details")
    assert listed["skipped"] == [] and listed["staging"]["openButNotListed"] == []
    assert [(n["title"], n["memoryKind"], n["proposedTarget"], n["inStaging"]) for n in listed["notes"]] == [
        ("入口", "candidate", "AGENTS.md", True),
        ("検証", "candidate", "AGENTS.md", True),
        ("選択", "hypothesis", "profile/me", True),
    ]
    files = {n["title"]: folder / n["file"] for n in listed["notes"]}
    before = memories(folder)
    script("decide", "--note", files["入口"], "--adopt", "--applied-to", "repo AGENTS.md「入口」",
           "--reason", "同じ探索が続くため。", "--decided-at", NEXT.isoformat(), "--write")
    script("decide", "--note", files["選択"], "--reject", "--reason", "違うため。",
           "--decided-at", NEXT.isoformat(), "--write")
    after = memories(folder)
    for path, meta in after.items():
        changed = {key for key in meta if meta[key] != before[path][key]}
        assert changed <= DECISION and bool(changed) == (path in (files["入口"], files["選択"]))
    refresh(cfg)
    first = len(calls)
    assert run(cfg)["complete"]
    baton = next(payload["baton"] for _, _, payload in calls[first:] if "baton" in payload)
    assert [row["text"] for row in baton["accepted"]] == ["入口の手順"]
    assert [row["text"] for row in baton["rejected"]] == ["選択の手順"]
    assert memories(folder) == after  # the next build leaves what the person decided as it is
    staging = (folder / MEMORY_STAGING).read_text(encoding="utf-8")
    assert [files[title].stem in staging for title in ("入口", "検証", "選択")] == [False, True, False]


def test_the_skill_can_be_used_outside_the_authors_environment():
    front, body = (SKILL / "SKILL.md").read_text(encoding="utf-8")[4:].split("\n---\n", 1)
    meta = yaml.safe_load(front)
    assert meta["name"] == SKILL.name and 0 < len(meta["description"]) <= 1024
    # The Skill reads the settings file of this CLI itself, so it names the versions it can read.
    low, high = re.fullmatch(r">=(\d+\.\d+\.\d+),<(\d+\.\d+\.\d+)",
                             meta["metadata"]["requires-config-genai_chat_note"]).groups()
    order = [tuple(map(int, v.split("."))) for v in (low, CONFIG_SCHEMA_VERSION, high)]
    assert order[0] <= order[1] < order[2]
    assert "requires-config-genai_chat_note" in body and low not in body
    for doc in [p for p in SKILL.rglob("*") if p.suffix in (".md", ".py")]:
        text = doc.read_text(encoding="utf-8")
        for name in ("--project", "MEMORY.md"):
            assert name not in text, f"{doc.name} names {name}"
        assert not re.search(r"(?i)\b[a-z]:[\\/](?![\\/])", text), f"{doc.name} has an absolute path"
        for link in re.findall(r"\]\((?!https?://)([^)#]+)", text) if doc.suffix == ".md" else ():
            assert (doc.parent / link).exists(), f"{doc.name} links to {link}"
