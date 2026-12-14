"""Read-only memory discovery. Only the header and fingerprint leave the scanner."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable, Iterator
from datetime import datetime, tzinfo
from fnmatch import fnmatch
from glob import has_magic
from pathlib import Path
from typing import Any

from .path_text import PathText
from .process_settings import MemorySourceSettings
from .runtime import PipelineError
from .vault_actions import _frontmatter


def _pattern(source: MemorySourceSettings) -> Path:
    # Normalize ".." lexically. Resolving the wildcard itself as a directory is not portable.
    return Path(os.path.normpath(source.root.expanduser().absolute()))


def _linked(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def roots(source: MemorySourceSettings) -> Iterator[Path]:
    """Expand one directory component at a time. Do not suppress permission errors."""
    pattern = _pattern(source)
    folders = [Path(pattern.anchor)]
    for part in pattern.parts[1:]:
        if not has_magic(part):
            folders = [folder / part for folder in folders]
            continue
        matches: list[Path] = []
        for folder in folders:
            try:
                matches.extend(p for p in folder.iterdir() if fnmatch(p.name, part) and not _linked(p) and p.is_dir())
            except FileNotFoundError:
                continue
        folders = matches
    yield from sorted(folders)


def protect_memory(source: MemorySourceSettings, outputs: Iterable[Path], paths: PathText) -> None:
    """Also guard destinations not yet created, including glob matches and junctions."""
    pattern = _pattern(source)
    base = pattern
    while has_magic(str(base)) and base != base.parent:
        base = base.parent
    patterns = {pattern, base.resolve() / pattern.relative_to(base)}
    patterns.update(folder.resolve() for folder in roots(source))
    protected = {Path(paths.folder(str(p))).parts for p in patterns}
    for path in outputs:
        for candidate in (path, path.resolve()):
            parts = Path(paths.folder(os.path.normpath(candidate))).parts
            # A matching common prefix means either the output is inside a source, or a
            # future child of the output directory could itself become a source.
            if any(all(fnmatch(part, glob) for part, glob in zip(parts, root, strict=False)) for root in protected):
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


def header(path: Path, zone: tzinfo | None) -> dict[str, str]:
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        content = handle.read()
        stat = os.fstat(handle.fileno())
    if (stat.st_size, stat.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        raise PipelineError(f"memory file changed during scan: {path}")
    fields, _, _ = _frontmatter(content.decode("utf-8-sig", errors="replace"))
    metadata = fields.get("metadata")
    kind = metadata.get("type") if isinstance(metadata, dict) else None
    return {"sha256": hashlib.sha256(content).hexdigest(),
            "modifiedAt": datetime.fromtimestamp(stat.st_mtime, zone).isoformat(),
            "name": _text(fields.get("name")), "description": _text(fields.get("description")),
            "type": _text(kind) or _text(fields.get("type"))}


def scan(sources: dict[str, MemorySourceSettings], paths: PathText, zone: tzinfo | None) -> dict[str, dict[str, Any]]:
    files = {}
    for name, source in sources.items():
        for root in roots(source):
            for path in sorted(_files(source, root)):
                key = paths.text(str(path.resolve()))
                if key in files:
                    raise PipelineError(f"overlapping memory sources for {path}")
                files[key] = {"source": name, "app": source.app, "path": str(path), **header(path, zone)}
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
