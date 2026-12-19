"""Shared write boundaries for diary, weekly and memory notes."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import date
from pathlib import Path, PurePosixPath

from .config import AppConfig
from .memory_sources import protect_memory
from .path_text import PathText
from .process_settings import AGENT_DISPLAY_NAMES, CHAT_APPS, AiDreamsLocation
from .runtime import PipelineError


def overlaps(paths: PathText, left: Path, right: Path) -> bool:
    """Check both configured aliases and filesystem aliases, including existing ancestors."""
    for a, b in ((left, right), (left.resolve(), right.resolve())):
        if (a.is_relative_to(b) or b.is_relative_to(a)
                or paths.is_within(str(a), str(b)) or paths.is_within(str(b), str(a))):
            return True
    return False


def chat_folders(config: AppConfig) -> list[Path]:
    return [folder for source in config.chat_sources.values()
            for folder in (source.app_root.expanduser(), source.archive) if folder is not None]


def _locations(paths: PathText, path: Path) -> set[PurePosixPath]:
    """Compare aliases on both spellings, without losing the physical path behind an alias."""
    return {PurePosixPath(name) for p in (path, path.resolve())
            for name in (p.as_posix().casefold(), paths.folder(str(p)))}


def check_files(paths: PathText, files: Iterable[Path], folders: Iterable[Path], *,
                memory_folder: Path | None = None) -> None:
    """Files must be distinct and cannot double as directories. Sibling files are fine."""
    seen: set[PurePosixPath] = set()
    directories = {key for folder in set(folders) for key in _locations(paths, folder)}
    memory = _locations(paths, memory_folder) if memory_folder else set()
    for path in files:
        keys = _locations(paths, path)
        # The flat memory inventory reads every Markdown file directly in this folder.
        if memory and (any(key.parent in memory for key in keys)
                       or memory.intersection(_locations(paths, path.parent))):
            raise PipelineError(f"note files overlap notes.ai_memories.dir: {path}")
        if seen.intersection(keys):
            raise PipelineError(f"note output files overlap: {path}")
        seen.update(keys)
        directories.update(parent for key in keys for parent in key.parents)
    if seen.intersection(directories):
        raise PipelineError("note output files overlap note folders")


def calendar_files(config: AppConfig, days: Iterable[date]) -> Iterable[Path]:
    notes = config.notes
    folders = notes.folders()
    weekly = notes.ai_dreams or AiDreamsLocation()
    agents: list[str | None] = [AGENT_DISPLAY_NAMES[a] for a in CHAT_APPS] if notes.ai_dailies.per_agent else [None]
    weeks: set[tuple[int, int]] = set()
    for day in days:
        if "dailies" in folders:
            yield notes.path(notes.dailies.relative_path(day), "dailies.dir")
        for agent in agents:
            yield notes.path(notes.ai_dailies.relative_path(day, agent=agent), "ai_dailies.dir")
        week = day.isocalendar()[:2]
        if "ai_dreams" in folders and week not in weeks:
            weeks.add(week)
            yield notes.path(weekly.relative_path(*week), "ai_dreams.dir")


def check_outputs(config: AppConfig, paths: PathText, days: Iterable[date], *kinds: str) -> None:
    notes = config.notes
    for kind in kinds:
        folder = notes.folder(kind)
        if notes.absolute_dir(kind) and not folder.parent.is_dir():
            raise PipelineError(f"notes.{kind}.dir needs an existing parent folder: {folder.parent}")
    folders = notes.folders()
    check_files(paths, calendar_files(config, days), folders.values(), memory_folder=folders.get("ai_memories"))


def safe_target(config: AppConfig, kind: str, name: str) -> Path:
    """Check the actual destination too, including paths recovered from a pending journal."""
    notes = config.notes
    path = notes.path(name, f"{kind}.dir")
    folder = notes.folder(kind)
    physical = folder.resolve()
    if (not path.resolve().is_relative_to(physical)
            or (path != folder and not path.parent.resolve().is_relative_to(physical))):
        raise PipelineError(f"path leaves notes.{kind}.dir: {path}")
    paths = PathText(config.path_aliases)
    # Writing replaces a link in the folder itself, so the folder's real location counts as well.
    written = path.parent.resolve() / path.name
    targets = _locations(paths, path) | _locations(paths, written)

    def inside(location: Path) -> bool:
        return any(target.is_relative_to(root) for root in _locations(paths, location) for target in targets)

    actions = notes.actions_root
    if actions and inside(actions):
        raise PipelineError(f"notes.{kind}.dir cannot write in notes.actions.dir")
    protected = [*chat_folders(config), config.processes.data_root, config.processes.state_root,
                 *(config.cache_root / c for c in ("ai-dailies", "ai-dreams", "digests"))]
    if any(inside(location) for location in protected):
        raise PipelineError(f"notes.{kind}.dir overlaps a chat source or work folder: {path}")
    for source in config.memory_sources.values():
        protect_memory(source, [path, written], paths, within_only=True)
    return path


def preview_path(run: Path, key: str) -> Path:
    """Keep relative layouts. Reserve a separate namespace for drive, UNC and POSIX anchors."""
    path = Path(key)
    if path.is_absolute():
        # Repeating an entire absolute path here can exceed Windows path limits.
        parent_id = hashlib.sha256(path.parent.as_posix().encode()).hexdigest()[:24]
        path = Path("_absolute", parent_id, path.name)
    elif path.parts[0].casefold() in {"_absolute", "_relative"}:
        path = Path("_relative") / path
    preview = run / "notes" / path
    if path.anchor or ".." in path.parts or not preview.resolve().is_relative_to(run.resolve()):
        raise PipelineError(f"unsafe preview path: {key}")
    return preview
