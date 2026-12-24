"""List AI memory notes (type aiMemory) and record the user's decision in one note's frontmatter.

`list` reads a flat folder of memory notes and prints the ones waiting for a decision.
`decide` rewrites the decision keys of one open note (memoryStatus, appliedTo, decidedAt,
decisionReason, updated) and leaves every other byte as it was. Without --write it only prints the plan.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

STAGING = "AI Memory Staging.md"
KINDS = ("candidate", "hypothesis", "tendency", "fact")
STATUSES = ("open", "adopted", "rejected", "retired")
DECISION_KEYS = ("memoryStatus", "appliedTo", "decidedAt", "decisionReason", "updated")
FRONTMATTER = re.compile(r"\A(﻿?---\r?\n)(.*?\r?\n)(---[ \t]*(?:\r?\n|\Z))", re.DOTALL)
KEY = re.compile(r"([A-Za-z_][\w-]*):(?=\s)(.*)", re.DOTALL)
# Line breaks, control characters, and the code points a YAML reader refuses.
LINE_BREAK = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff  ]")
ROOTED = re.compile(r"[A-Za-z]:|[\\/]|~(?:[\\/]|$)")  # a path token that does not start inside its place
OFFSET = re.compile(r"(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)$")  # fromisoformat would carry +09:60 over to +10:00
EMPTY = ("", "null", "Null", "NULL", "~", '""', "''")
REASON_LIMIT = 200

Blocks = list[tuple[str | None, list[str]]]


class Stop(Exception):
    """A problem with the input or the note. Nothing was written, unless the message says otherwise."""

    written = False


class Unchecked(Stop):
    """The note was written, but reading it back to check it failed."""

    written = True


def trim(text: str) -> str:
    """Strip what YAML treats as white space. str.strip would also take U+00A0 and the like."""
    return text.strip(" \t\r\n")


def split(data: bytes) -> tuple[str, Blocks, str, str]:
    """Return the opening delimiter, the frontmatter in blocks, the closing delimiter and the body.

    A block is one key with the lines of its value, or (under the name None) one blank or comment
    line between keys. Joining every block gives back the frontmatter byte for byte.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise Stop(f"not UTF-8: {error}") from error
    match = FRONTMATTER.match(text)
    if not match:
        raise Stop("no frontmatter")
    blocks: Blocks = []
    loose: list[str] = []  # blank and comment lines whose owner the next line decides
    for line in re.split(r"(?<=\n)", match.group(2)):  # str.splitlines would also split at U+2028 and others
        if not line:
            continue
        key = KEY.match(line)
        if key:
            blocks.extend((None, [item]) for item in loose)
            blocks.append((key.group(1), [line]))
            loose = []
        elif not trim(line) or trim(line).startswith("#"):
            loose.append(line)
        elif line[0] in " \t-" and blocks:
            # An indented value or a block list item. Comments inside a value stay with its key.
            blocks[-1][1].extend([*loose, line])
            loose = []
        else:
            raise Stop("frontmatter line is not understood: " + trim(line)[:60])
    blocks.extend((None, [item]) for item in loose)
    names = [name for name, _ in blocks if name]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise Stop("frontmatter repeats a key: " + ", ".join(repeated))
    return match.group(1), blocks, match.group(3), text[match.end():]


def raw(lines: list[str]) -> str:
    return trim(KEY.match(lines[0]).group(2))  # type: ignore[union-attr]


def parts(text: str) -> tuple[str, str]:
    """Split a one-line value into the value and the comment after it."""
    text = trim(text)
    end = len(text)
    if text.startswith('"'):
        try:
            end = json.JSONDecoder().raw_decode(text)[1]
        except ValueError:
            pass
    elif text.startswith("'"):
        end = re.match(r"'(?:[^']|'')*'?", text).end()  # type: ignore[union-attr]
    elif text.startswith("["):
        end = text.find("]") + 1 or end
    elif found := re.search(r"(?:^|[ \t])#", text):
        end = found.start()
    comment = trim(text[end:])
    return (trim(text[:end]), comment) if comment.startswith("#") or not comment else (text, "")


def scalar(text: str) -> str | None:
    text = trim(text)
    if text.startswith('"'):
        try:
            parsed, end = json.JSONDecoder().raw_decode(text)
        except ValueError:
            return text
        rest = trim(text[end:])
        return parsed if isinstance(parsed, str) and (not rest or rest.startswith("#")) else text
    quoted = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", text)
    if quoted:
        return quoted.group(1).replace("''", "'")
    text = re.sub(r"(?:^|[ \t]+)#.*", "", text)
    return None if text in ("", "null", "Null", "NULL", "~") else text


def flow_items(text: str) -> list[str]:
    """Split a flow list into its items: at commas outside quotes, up to the bracket that closes it."""
    items, current, quote, escaped = [], "", "", False
    for position, char in enumerate(text[1:], 1):
        if quote:
            current += char
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "\"'" and trim(current)[:1] in ("", '"', "'"):
            # Opens an item, or goes on after the first half of ''. Inside a plain item it is an apostrophe.
            quote, current = char, current + char
        elif char == ",":
            items.append(current)
            current = ""
        elif char == "[":
            raise Stop("a list inside a list is not read")
        elif char == "]":
            rest = text[position + 1:]
            if trim(rest) and not re.match(r"[ \t]+#", rest):
                raise Stop("text follows the end of a list")
            return [*items, current] if trim(current) or items else []
        else:
            current += char
    raise Stop("a list is not closed")


def value(lines: list[str]) -> str | list[str] | None:
    """Read the small part of YAML the memory contract and Obsidian's property editor produce."""
    first = raw(lines)
    first = "" if first.startswith("#") else first  # a comment on the key line is not the value
    rest = [trim(line) for line in lines[1:] if trim(line) and not trim(line).startswith("#")]
    if first in ("", "|", "|-", ">", ">-"):
        if rest and all(line.startswith("-") for line in rest):
            return [item for line in rest if (item := scalar(line[1:])) is not None]
        if not rest:
            return None
        if not first:  # a plain value that starts on the line after its key
            return value([lines[0][:lines[0].index(":") + 1] + " " + " ".join(rest)])
        # A block scalar without "-" ends in a line break, so it is never equal to a plain word.
        return (" " if first.startswith(">") else "\n").join(rest) + ("" if first.endswith("-") else "\n")
    text = " ".join([first, *rest])  # a value continued on the next lines is one value, not its first line
    if text.startswith("["):
        return [item for part in flow_items(text) if (item := scalar(part)) is not None]
    return scalar(text)


def metadata(blocks: Blocks) -> dict[str, str | list[str] | None]:
    return {name: value(lines) for name, lines in blocks if name}


def strings(item: object) -> list[str]:
    if isinstance(item, list):
        return [str(entry) for entry in item]
    return [item] if isinstance(item, str) and item else []


def list_notes(args: argparse.Namespace) -> dict:
    root = Path(args.dir)
    if not root.is_dir():
        raise Stop(f"memory folder not found: {root}")
    kinds = KINDS if "all" in args.kind else tuple(args.kind)
    statuses = STATUSES if "all" in args.status else tuple(args.status)
    staging_path = root / STAGING
    has_staging = staging_path.is_file()
    listed: list[str] = []
    if has_staging:
        text = staging_path.read_bytes().decode("utf-8-sig", errors="replace")
        listed = re.findall(r"^- \[\[([^\]|#]+)", text, re.MULTILINE)
    notes, skipped, status_of = [], [], {}
    counts = {kind: {status: 0 for status in STATUSES} for kind in KINDS}
    for path in sorted(root.glob("*.md")):
        if path.name == STAGING:
            continue
        try:
            meta = metadata(split(path.read_bytes())[1])
        except (OSError, Stop) as error:
            skipped.append({"file": path.name, "reason": str(error)})
            continue
        if meta.get("type") != "aiMemory":
            continue
        kind, status = meta.get("memoryKind"), meta.get("memoryStatus")
        if kind not in KINDS or status not in STATUSES:
            skipped.append({"file": path.name, "reason": f"memoryKind={kind!r} memoryStatus={status!r}"})
            continue
        counts[kind][status] += 1  # type: ignore[index]
        status_of[path.stem] = status
        if kind not in kinds or status not in statuses:
            continue
        row = {
            "file": path.name,
            "title": meta.get("title"),
            "description": meta.get("description"),
            "memoryKind": kind,
            "memoryStatus": status,
            "proposedTarget": meta.get("proposedTarget"),
            "inStaging": path.stem in listed,
        }
        if args.details:
            row |= {
                "agents": strings(meta.get("agents")),
                "aiDailies": strings(meta.get("aiDailies")),
                "aiDreams": strings(meta.get("aiDreams")),
                "chatLogs": strings(meta.get("chatLogs")),
                "appliedTo": strings(meta.get("appliedTo")),
                "decidedAt": meta.get("decidedAt"),
                "decisionReason": meta.get("decisionReason"),
                "created": meta.get("created"),
                "updated": meta.get("updated"),
                "noteId": meta.get("noteId"),
            }
        notes.append(row)
    order = {stem: number for number, stem in enumerate(listed)}
    notes.sort(key=lambda note: (KINDS.index(note["memoryKind"]), order.get(Path(note["file"]).stem, len(order)),
                                 note["file"]))
    return {
        "dir": str(root),
        "staging": {
            "exists": has_staging,
            "listed": len(listed),
            # The staging note is rebuilt by the next weekly build, so it lags behind decisions made since.
            "listedButNotOpen": [stem for stem in listed if status_of.get(stem, "open") != "open"],
            "listedButMissing": [stem for stem in listed if not (root / f"{stem}.md").is_file()],
            "openButNotListed": [
                stem for stem, status in status_of.items() if status == "open" and stem not in listed
            ],
        },
        "counts": counts,
        "notes": notes,
        "skipped": skipped,
        "errors": [],
    }


def one_line(text: str, label: str) -> str:
    if LINE_BREAK.search(text):
        raise Stop(f"{label} has a line break or a control character")
    text = text.strip()
    if not text:
        raise Stop(f"{label} is empty")
    return text


def destination(text: str) -> str:
    text = one_line(text, "--applied-to")
    tokens = text.split("「", 1)[0].split()
    if any(ROOTED.match(token) for token in tokens):
        raise Stop("--applied-to has an absolute path. Write <place name> <relative path>「<heading>」")
    if any(".." in re.split(r"[\\/]", token) for token in tokens):
        raise Stop("--applied-to leaves its place with '..'. Name the place the file is in")
    if len(tokens) < 2:
        raise Stop("--applied-to needs a place name and a relative path: <place name> <relative path>「<heading>」")
    return text


def moment(text: str, label: str) -> datetime:
    if LINE_BREAK.search(text):  # fromisoformat takes any one character between the date and the time
        raise Stop(f"{label} has a line break or a control character")
    try:
        # Python 3.10 does not read a trailing Z; later versions read it as +00:00.
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError as error:
        raise Stop(f"{label} is not ISO 8601: {text!r}") from error
    if parsed.tzinfo is None or not OFFSET.search(text):
        raise Stop(f"{label} needs a UTC offset, for example 2026-12-15T09:00:00+09:00")
    return parsed


def put(handle, data: bytes) -> None:
    handle.seek(0)
    view = memoryview(data)
    while view:
        count = handle.write(view)
        if not count:
            raise OSError("the file took no more bytes")
        view = view[count:]
    handle.truncate()


def overwrite(path: Path, expected: bytes, desired: bytes) -> None:
    """Write in place: replacing the file would reset its creation time and sync attributes."""
    # Unbuffered, so that a write that fails leaves nothing queued to fail again while the note is put back.
    with path.open("r+b", buffering=0) as handle:
        if handle.read() != expected:
            raise Stop("the note changed while the decision was being prepared. Nothing was written")
        try:
            put(handle, desired)
        except OSError as error:
            try:
                put(handle, expected)
            except OSError:
                raise Unchecked(f"writing failed ({error}) and the note could not be put back. THE NOTE MAY BE "
                                f"DAMAGED: restore {path} from version control or a backup") from error
            raise Stop(f"writing failed ({error}). The note was put back as it was") from error
    try:
        same = path.read_bytes() == desired
    except OSError as error:
        raise Unchecked(f"the note was written, but reading it back failed ({error}). Check {path}") from error
    if not same:
        raise Unchecked(f"the note was written, but does not read back as written. Check {path}")


def check_open(meta: dict, blocks: Blocks) -> str:
    lines_of = {name: lines for name, lines in blocks if name}
    if meta.get("type") != "aiMemory":
        raise Stop(f"type is {meta.get('type')!r}, not aiMemory")
    missing = [name for name in (*DECISION_KEYS, "memoryKind", "created", "noteId") if name not in meta]
    if missing:
        raise Stop("frontmatter lacks " + ", ".join(missing))
    if meta["memoryKind"] not in KINDS:
        raise Stop(f"memoryKind is {meta['memoryKind']!r}")
    if meta["memoryStatus"] != "open":
        raise Stop(f"memoryStatus is {meta['memoryStatus']!r} (decidedAt {meta['decidedAt']!r}). "
                   "Only an open note takes a decision")
    # An open note has nothing in the decision keys yet. Anything else there was put by hand, or is
    # something this script does not read, and must not be overwritten or left behind unseen.
    spans = [name for name in DECISION_KEYS if len(lines_of[name]) > 1]
    if spans:
        raise Stop("the value takes more than one line: " + ", ".join(spans) + ". Check the note by hand")
    marked = [name for name in DECISION_KEYS if parts(raw(lines_of[name]))[0][:1] in tuple("&*!|>")]
    if marked:  # an anchor, alias, tag or block scalar: rewriting the line could break what refers to it
        raise Stop("the value is not a plain one: " + ", ".join(marked) + ". Check the note by hand")
    if isinstance(meta["updated"], list):  # it may hold an anchor that another key refers to
        raise Stop("updated is a list, not a time. Check the note by hand")
    applied = parts(raw(lines_of["appliedTo"]))[0]
    if ((applied not in EMPTY and not re.fullmatch(r"\[[ \t]*\]", applied))
            or parts(raw(lines_of["decidedAt"]))[0] not in EMPTY
            or parts(raw(lines_of["decisionReason"]))[0] not in EMPTY):
        raise Stop("an open note already has appliedTo, decidedAt or decisionReason. Check the note by hand")
    return applied


def decide(args: argparse.Namespace) -> dict:
    path = Path(args.note)
    if path.is_symlink() or not path.is_file():
        raise Stop(f"note not found: {path}")
    if path.name == STAGING or path.suffix != ".md":
        raise Stop("not a memory note")
    data = path.read_bytes()
    opening, blocks, closing, body = split(data)
    meta = metadata(blocks)
    applied = check_open(meta, blocks)
    clock = datetime.now().astimezone()
    now = clock.replace(microsecond=0)
    decided = now if args.decided_at is None else moment(args.decided_at, "--decided-at")
    created = moment(str(meta["created"] or ""), "created")
    if decided > clock:
        raise Stop(f"--decided-at {decided.isoformat()} is in the future")
    if decided < created:
        raise Stop(f"--decided-at {decided.isoformat()} is before created {created.isoformat()}")
    if decided.microsecond:  # stored to the second, and never earlier than created
        decided = max(decided.replace(microsecond=0), created)
    warnings: list[str] = []
    # decidedAt is when the user decided; updated is when this note is rewritten.
    new = {"decidedAt": json.dumps(decided.isoformat(timespec="auto")),
           "updated": json.dumps(now.isoformat(timespec="seconds"))}
    reason = one_line(args.reason or "", "--reason")  # both decisions keep why the user made them
    if len(reason) > REASON_LIMIT:
        raise Stop(f"--reason is longer than {REASON_LIMIT} characters")
    new["decisionReason"] = json.dumps(reason, ensure_ascii=False)
    if args.adopt:
        targets = [destination(item) for item in args.applied_to]
        if not targets:
            raise Stop("--adopt needs --applied-to: where the content was actually written")
        if len(set(targets)) != len(targets):
            raise Stop("--applied-to repeats a destination")
        new |= {"memoryStatus": "adopted", "appliedTo": json.dumps(targets, ensure_ascii=False)}
        # The CLI fills this in from notes.dreams.hypothesis_target: a path, or just a name for the place.
        place = str(meta.get("proposedTarget") or "").replace("\\", "/").strip("/")
        named = re.compile(rf"(?:^|[\s/]){re.escape(place)}(?:\.md)?(?=[/\s「]|$)")
        if meta["memoryKind"] == "hypothesis" and ("/" in place or place.endswith(".md")) and not any(
                named.search(item.replace("\\", "/")) for item in targets):
            warnings.append(f"a confirmed hypothesis is expected to go to {place}; no --applied-to names it")
    else:
        if args.applied_to:
            raise Stop("--applied-to goes with --adopt")
        new["memoryStatus"] = "rejected"
        if applied != "[]":
            new["appliedTo"] = "[]"  # the contract's empty list, not the null an editor may have left

    changes, header = {}, []
    for name, lines in blocks:
        if name in new:
            old = lines[0]
            comment = parts(raw(lines))[1]
            line = f"{name}: {new[name]}" + (f" {comment}" if comment else "") + old[len(old.rstrip("\r\n")):]
            changes[name] = {"before": old.rstrip("\r\n"), "after": line.rstrip("\r\n")}
            header.append(line)
        else:
            header.extend(lines)
    desired = (opening + "".join(header) + closing + body).encode("utf-8")

    # Read the plan back the way a reader of the contract would, before anything is written.
    _, after_blocks, _, after_body = split(desired)
    after = metadata(after_blocks)
    if (after_body != body or len(after_blocks) != len(blocks)
            or any(old != fresh for old, fresh in zip(blocks, after_blocks, strict=True) if old[0] not in new)
            or after["memoryStatus"] != new["memoryStatus"]
            or after["decidedAt"] != decided.isoformat(timespec="auto")
            or after["appliedTo"] != (targets if args.adopt else [])
            or after["decisionReason"] != reason):
        raise Stop("internal check failed: the rewrite would not read back as planned. Nothing was written")

    result = {
        "written": False,
        "path": str(path),
        "noteId": meta["noteId"],
        "title": meta.get("title"),
        "memoryKind": meta["memoryKind"],
        "decision": after["memoryStatus"],
        "decidedAt": after["decidedAt"],
        "appliedTo": after["appliedTo"],
        "decisionReason": after["decisionReason"],
        "changes": changes,
        "warnings": warnings,
        "errors": [],
    }
    if args.write:
        overwrite(path, data, desired)
        result["written"] = True
    return result


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise Stop(message)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    lister = commands.add_parser("list", help="print the memory notes waiting for a decision")
    lister.add_argument("--dir", required=True, help="the folder of memory notes")
    lister.add_argument("--kind", action="append", choices=[*KINDS, "all"], help="default: candidate, hypothesis")
    lister.add_argument("--status", action="append", choices=[*STATUSES, "all"], help="default: open")
    lister.add_argument("--details", action="store_true", help="add the evidence and decision keys of each note")
    decider = commands.add_parser("decide", help="record the user's decision in one open note")
    decider.add_argument("--note", required=True, help="the memory note")
    how = decider.add_mutually_exclusive_group(required=True)
    how.add_argument("--adopt", action="store_true", help="the content has been written to its destination")
    how.add_argument("--reject", action="store_true")
    decider.add_argument("--applied-to", action="append", default=[], help="with --adopt, once per destination")
    decider.add_argument("--reason", help="required: why the user decided so, one line")
    decider.add_argument("--decided-at", help="when the user decided, ISO 8601 with offset. Default: now")
    decider.add_argument("--write", action="store_true", help="write the note. Default: dry run")
    try:
        args = parser.parse_args(argv)
        if args.command == "list":
            args.kind = args.kind or ["candidate", "hypothesis"]
            args.status = args.status or ["open"]
        result = list_notes(args) if args.command == "list" else decide(args)
        code = 0
    except (OSError, Stop) as error:
        result = {"written": getattr(error, "written", False), "errors": [str(error)]}
        code = 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
