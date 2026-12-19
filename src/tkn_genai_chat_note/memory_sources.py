"""Read-only memory discovery. Only the header and fingerprint leave the scanner."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable, Iterator
from datetime import datetime
from fnmatch import fnmatch
from glob import has_magic
from pathlib import Path
from typing import Any

from .action_notes import _frontmatter
from .path_text import PathText
from .process_settings import MemorySourceSettings
from .runtime import PipelineError


def _pattern(source: MemorySourceSettings) -> Path:
    # Normalize ".." lexically. Resolving the wildcard itself as a directory is not portable.
    return Path(os.path.normpath(source.root.expanduser().absolute()))


def _linked(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _fixed_prefix(pattern: Path) -> Path:
    base = pattern
    while has_magic(str(base)) and base != base.parent:
        base = base.parent
    return base


def roots(source: MemorySourceSettings) -> Iterator[Path]:
    """Only the explicitly configured prefix may follow a link, never a discovered child."""
    pattern = _pattern(source)
    base = _fixed_prefix(pattern)
    folders = [base]
    for part in pattern.relative_to(base).parts:
        matches: list[Path] = []
        for folder in folders:
            try:
                candidates = folder.iterdir() if has_magic(part) else iter([folder / part])
                matches.extend(p for p in candidates if fnmatch(p.name, part) and not _linked(p) and p.is_dir())
            except FileNotFoundError:
                continue
        folders = matches
    yield from sorted(folders)


def protect_memory(source: MemorySourceSettings, outputs: Iterable[Path], paths: PathText,
                   *, within_only: bool = False) -> None:
    """Also guard destinations not yet created, including glob matches and junctions."""
    pattern = _pattern(source)
    base = _fixed_prefix(pattern)
    patterns = {pattern, base.resolve() / pattern.relative_to(base)}
    patterns.update(folder.resolve() for folder in roots(source))
    protected = {Path(paths.folder(str(p))).parts for p in patterns}
    for path in outputs:
        for candidate in (path, path.resolve()):
            parts = Path(paths.folder(os.path.normpath(candidate))).parts
            # A matching common prefix means either the output is inside a source, or a
            # future child of the output directory could itself become a source.
            if any((not within_only or len(parts) >= len(root))
                   and all(fnmatch(part, glob) for part, glob in zip(parts, root, strict=False)) for root in protected):
                raise PipelineError(f"output overlaps a read-only memory source: {path}")


def _excluded(source: MemorySourceSettings, name: str) -> bool:
    return any(fnmatch(name, pattern) for pattern in source.exclude)


def _included(source: MemorySourceSettings, name: str) -> bool:
    return not _excluded(source, name) and any(fnmatch(name, pattern) for pattern in source.include)


def _raise(error: OSError) -> None:
    raise error


def _files(source: MemorySourceSettings, root: Path) -> Iterator[Path]:
    try:
        root.stat()
    except FileNotFoundError:
        return
    for folder, dirs, files in os.walk(root, onerror=_raise):
        dirs[:] = [d for d in dirs if not _excluded(source, d) and not _linked(Path(folder) / d)]
        for name in files:
            path = Path(folder) / name
            if _included(source, name) and not _linked(path):
                yield path


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def header(path: Path, observed: datetime) -> dict[str, str] | None:
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        modified = datetime.fromtimestamp(before.st_mtime, observed.tzinfo)
        if modified > observed:
            return None
        content = handle.read()
        after = os.fstat(handle.fileno())
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        return None
    try:
        fields, _, _ = _frontmatter(content.decode("utf-8-sig", errors="replace"))
    except (ValueError, OverflowError):
        # PyYAML's implicit timestamp constructor can raise outside the YAMLError hierarchy.
        fields = {}
    metadata = fields.get("metadata")
    kind = metadata.get("type") if isinstance(metadata, dict) else None
    return {"sha256": hashlib.sha256(content).hexdigest(),
            "modifiedAt": modified.isoformat(),
            "name": _text(fields.get("name")), "description": _text(fields.get("description")),
            "type": _text(kind) or _text(fields.get("type"))}


def scan(sources: dict[str, MemorySourceSettings], paths: PathText,
         observed: datetime) -> dict[str, dict[str, Any]]:
    """Keep the log-facing path even when an unstable file has no usable fingerprint."""
    files: dict[str, dict[str, Any]] = {}
    for name, source in sources.items():
        for root in roots(source):
            for path in sorted(_files(source, root)):
                key = paths.text(str(path.resolve()))
                if key in files:
                    raise PipelineError(f"overlapping memory sources for {path}")
                try:
                    fields = header(path, observed)
                except FileNotFoundError:
                    fields = None  # Removed between enumeration and open. Retry next scan.
                files[key] = {"source": name, "app": source.app, "path": str(path), **(fields or {})}
    return files


def historical_file(sources: dict[str, MemorySourceSettings], paths: PathText, path: Path) -> dict[str, Any] | None:
    """A digest can name a memory that no longer exists, even in a removed project."""
    for name, source in sources.items():
        if source.app != "claude-code" or not _included(source, path.name):
            continue
        pattern = paths.text(str(_pattern(source)))
        for parent in path.parents:
            if Path(paths.text(str(parent))).match(pattern):
                return {"source": name, "app": source.app, "path": str(path)}
            if _excluded(source, parent.name):
                break
    return None
