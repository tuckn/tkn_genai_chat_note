"""Local, read-only facts for inventory decisions. Never infer a path from a flattened project name."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .ai_daily_text import redact
from .ai_dream_input import Row
from .config import AppConfig
from .memory_sources import _linked, historical_file, scan
from .path_text import PathText
from .vault_actions import _frontmatter


def _project(path: Path) -> Path | None:
    return next((p.parent for p in path.parents if p.name.casefold() == "memory"), None)


def _cwd(project: Path) -> Path | None:
    # A chat can later switch directories. Only an absolute, local cwd that round-trips
    # to this Claude project is usable. Never open a document mentioned in the transcript.
    candidates: set[Path] = set()
    for log in project.glob("*.jsonl"):
        if _linked(log) or not log.is_file():
            continue
        with log.open("rb") as stream:
            for line in stream.read(65536).splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                cwd = event.get("cwd") if isinstance(event, dict) else None
                if not isinstance(cwd, str) or not cwd or "\0" in cwd:
                    continue
                path = Path(cwd)
                if (
                    path.is_absolute()
                    and not cwd.startswith(("\\\\", "//"))
                    and ".." not in path.parts
                    and path != path.parent
                    and re.sub("[^a-zA-Z0-9]", "-", cwd).casefold() == project.name.casefold()
                ):
                    candidates.add(path)
                break
        if len(candidates) > 1:
            return None
    return next(iter(candidates), None)


def workspace(config: AppConfig, project: Path | None) -> tuple[str, Path | None]:
    if project is None:
        return "unknown", None
    try:
        if _linked(project) or not any(
            s.enabled
            and s.app == "claude-code"
            and s.reads_app
            and (s.app_root / "projects").resolve() == project.parent.resolve()
            for s in config.chat_sources.values()
        ):
            return "unknown", None
        folder = _cwd(project)
        if not folder:
            return "unknown", None
        try:
            info = folder.stat()
        except (FileNotFoundError, NotADirectoryError):
            # An offline volume is not proof of a removed project.
            return ("missing" if Path(folder.anchor).is_dir() else "unknown"), None
        if stat.S_ISDIR(info.st_mode):
            return "exists", folder
        return "missing", None
    except (OSError, RuntimeError, ValueError):
        return "unknown", None


def _related_versions(left: str, right: str) -> bool:
    """Require substantial shared text before timestamps can order two versions."""
    a, b = " ".join(left.split()), " ".join(right.split())
    if a == b:
        return False
    # Dice similarity on distinct trigrams avoids depending on word separators
    # and prevents a single repeated phrase from counting as many matches.
    x = {a[i : i + 3] for i in range(len(a) - 2)}
    y = {b[i : i + 3] for i in range(len(b) - 2)}
    common = len(x & y)
    return common >= 12 and 2 * common / (len(x) + len(y)) >= 0.70


def attach(config: AppConfig, rows: list[Row], warnings: list[str]) -> None:
    """Compare each observed change against the live scan, including unchanged peers."""
    if not rows:
        return
    paths = PathText(config.path_aliases)
    # This scan only compares current files. Unlike the diary's observation it defers nothing,
    # so allow for file times slightly ahead of the clock.
    scanned = scan(config.memory_sources, paths, datetime.now(UTC) + timedelta(days=1))
    by_path = {}
    by_name: dict[str, list[Row]] = defaultdict(list)
    by_content: dict[str, list[Row]] = defaultdict(list)
    groups: dict[tuple[str, Path | None], str] = {}
    workspaces: dict[Path | None, tuple[str, Path | None]] = {}
    for i, entry in enumerate(scanned.values(), 1):
        path = Path(entry["path"])
        if "sha256" not in entry:
            # The file changed or vanished while it was read. Its row is reported as unavailable below.
            continue
        parent = _project(path) if entry["app"] == "claude-code" else None
        group = groups.setdefault((entry["source"], parent), f"P{len(groups) + 1}")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise ValueError("memory changed during inventory scan")
        body = _frontmatter(raw.decode("utf-8-sig", errors="replace"))[1].strip()
        # Compare before redaction. Metadata, BOM and line endings do not create different instructions.
        content = hashlib.sha256(body.replace("\r\n", "\n").encode()).hexdigest() if body else entry["sha256"]
        name = (entry["name"] or path.name).casefold()
        entry.update(fileId=f"F{i}", group=group, parent=parent, content=content, body=body)
        by_path[entry["source"], entry["app"], entry["path"]] = entry
        by_name[name].append(entry)
        by_content[content].append(entry)

    for row in rows:
        row.update(body="", signals={"workspace": "unknown"}, facts={})
        deleted = row["kind"] == "deleted"
        current = by_path.get((row["source"], row["app"], row["path"]))
        if deleted or not current:
            if not deleted:
                warnings.append(f"{row['id']} unavailable or outside current memory sources")
            path = Path(row["path"])
            match = historical_file(config.memory_sources, paths, path) if row["app"] == "claude-code" else None
            if not match or match["source"] != row["source"]:
                continue
            parent = _project(path)
            group = groups.setdefault((row["source"], parent), f"P{len(groups) + 1}")
        else:
            row["body"] = redact(current["body"])
            row["contentId"] = current["content"]
            parent = current["parent"]
            group = current["group"]
        if parent not in workspaces:
            workspaces[parent] = workspace(config, parent)
        status, folder = workspaces[parent]
        row["folder"] = folder
        signals = row["signals"]
        signals.update(workspace=status, project=group)
        if deleted or not current:
            # Historical records have no body hash or reliable mtime. Never compare
            # a replacement file at the same path as if it were the removed file.
            name = (row["name"] or Path(row["path"]).name).casefold()
            for other in by_name[name]:
                if other["group"] == group:
                    continue
                key = other["fileId"]
                signals.setdefault("sameName", []).append(key)
                row.setdefault("peers", {})[key] = {k: other[k] for k in ("source", "modifiedAt")}
                row["peers"][key]["project"] = other["group"]
            continue
        signals["fileId"] = current["fileId"]
        if status == "missing":
            row["facts"][current["fileId"]] = f"{current['group']} の元の作業フォルダは存在しない"
        name = (current["name"] or Path(current["path"]).name).casefold()
        named = by_name[name]
        copies = {p["fileId"]: p for p in [*named, *by_content[current["content"]]] if p["group"] != current["group"]}
        if not copies:
            continue
        signals["modifiedAt"] = current["modifiedAt"]
        # Equal time is inconclusive. Compare against the newest version of our own text too.
        newest = max(p["modifiedAt"] for p in named if p["content"] == current["content"])
        for key, other in copies.items():
            same_name = other in named
            same_body = current["content"] == other["content"]
            row.setdefault("peers", {})[key] = {
                "project": other["group"],
                "source": other["source"],
                "modifiedAt": other["modifiedAt"],
            }
            if same_name:
                signals.setdefault("sameName", []).append(key)
            if same_body:
                signals.setdefault("sameContent", []).append(key)
            # A project's index has its own scope even when all projects use the same filename.
            if (
                same_name
                and not same_body
                and (current["name"] or name not in {"memory.md", "memory_summary.md", "raw_memories.md", "skill.md"})
                and _related_versions(current["body"], other["body"])
                and other["modifiedAt"] > newest
            ):
                signals.setdefault("olderThan", []).append(key)
                row["facts"][key] = (
                    f"{other['source']} {other['group']} {key} {Path(other['path']).name}"
                    f" 同名で本文の類似した新版（{other['modifiedAt']}）"
                )
