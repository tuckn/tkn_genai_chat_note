"""Settings of the note processes: where conversations are read, the Vault's conventions and work folders.

Everything that differs between users (folders, file names, Frontmatter keys, statuses,
headings and the record-line format) is configured here. The defaults are generic; a user's
actual values belong in their own config file, never in this repository.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from string import Formatter
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# The record-line formats of an Action's Notes (design 4.3). The current form sits below a
# `### YYYY-MM-DD` heading and names the kind in upper case: `- DECIDED (user): <conclusion>。根拠: <evidence>`
# (kinds DECIDED, DONE, CHECKED and the earlier PROPOSED). The earlier form starts with the date and
# writes the kind and actor in Japanese: `- YYYY-MM-DD 決定（本人）：<conclusion>。根拠：<evidence>`.
# Both are read; a line without a date counts only with one of those upper-case kinds.
DEFAULT_RECORD_LINE = (
    r"^\s*[-*]\s+(?:(?P<date>\d{4}-\d{2}-\d{2})\s+|(?=(?:DECIDED|DONE|CHECKED|PROPOSED)\s*[（(]))"
    r"(?P<kind>[^（(：:\s]+)\s*[（(](?P<actor>[^）)]*)[）)]\s*[：:]\s*"
    r"(?P<conclusion>.*?)(?:[。.]?\s*根拠[：:]\s*(?P<evidence>.*))?$"
)
CHAT_APPS = ("codex", "claude-code")
AGENT_DISPLAY_NAMES = {
    "codex": "Codex",
    "claude-code": "Claude Code",
    "antigravity": "Antigravity",
    "github-copilot": "GitHub Copilot",
}
# The application's own folder below the home folder, used when `root` is omitted.
DEFAULT_APP_FOLDERS = {"codex": ".codex", "claude-code": ".claude"}


def default_app_root() -> Path:
    from .config import default_app_root as app_root

    return app_root()


class ChatSourceSettings(BaseModel):
    """Where one application's conversations of one source are read (design 3.1).

    `app` reads the application's folder, `archive` only a tkn-genai-chat-archiver archive, and
    `auto` the folder first and the archive for conversations the folder no longer has. Both
    locations are read only.
    """

    model_config = ConfigDict(extra="forbid")

    app: Literal["codex", "claude-code"]
    source_id: str
    mode: Literal["app", "archive", "auto"] = "app"
    root: Path | None = None  # The application's folder; default ~/.codex or ~/.claude.
    archive: Path | None = None  # The archive root; required by `archive` and `auto`.
    enabled: bool = True

    @field_validator("source_id")
    @classmethod
    def safe_source_id(cls, value: str) -> str:
        from .config import validate_source_id

        return validate_source_id(value)

    @field_validator("root", "archive", mode="before")
    @classmethod
    def nonempty_path(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            raise ValueError("chat source paths must not be empty")
        return value

    @model_validator(mode="after")
    def archive_for_mode(self) -> Self:
        if self.mode in ("archive", "auto") and self.archive is None:
            raise ValueError(f"mode {self.mode} needs archive (a tkn-genai-chat-archiver archive root)")
        return self

    @property
    def reads_app(self) -> bool:
        return self.mode in ("app", "auto")

    @property
    def reads_archive(self) -> bool:
        return self.mode in ("archive", "auto")

    @property
    def app_root(self) -> Path:
        return self.root if self.root is not None else Path.home() / DEFAULT_APP_FOLDERS[self.app]


class MemorySourceSettings(BaseModel):
    """Read matching file names recursively below each matching directory."""

    model_config = ConfigDict(extra="forbid")

    app: Literal["codex", "claude-code"]
    root: Path
    include: list[str] = Field(default_factory=lambda: ["*.md"], min_length=1)
    exclude: list[str] = Field(default_factory=lambda: [".git"])

    @field_validator("root", mode="before")
    @classmethod
    def nonempty_root(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            raise ValueError("memory source root must not be empty")
        return value

    @field_validator("include", "exclude")
    @classmethod
    def filename_patterns(cls, values: list[str]) -> list[str]:
        if any(not p.strip() or "/" in p or "\\" in p for p in values):
            raise ValueError("memory patterns must match individual names")
        return values


class DigestSettings(BaseModel):
    """Session digests are a cache below `<cache_root>/digests/`; `cache: false` rebuilds them every run."""

    model_config = ConfigDict(extra="forbid")

    cache: bool = True


class ActionsLinkSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lookback_days: int = Field(default=14, ge=1, le=366)


class AiDailiesProcessSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    genai_profile: str | None = Field(default=None, min_length=1)
    agent_profiles: dict[str, str] = Field(default_factory=dict)
    language: Literal["ja"] = "ja"
    use_ai: bool = True
    cache: bool = True
    max_input_chars: int = Field(default=60000, ge=1)
    max_context_chars: int = Field(default=3000, ge=0, le=3000)
    max_output_chars: int = Field(default=2000, ge=1, le=2000)

    @field_validator("agent_profiles")
    @classmethod
    def valid_agent_profiles(cls, value: dict[str, str]) -> dict[str, str]:
        for agent, profile in value.items():
            if agent not in AGENT_DISPLAY_NAMES:
                known = ", ".join(AGENT_DISPLAY_NAMES)
                raise ValueError(f"unknown agent in processes.ai_dailies.agent_profiles: {agent!r} (expected {known})")
            if not profile.strip() or profile != profile.strip():
                raise ValueError(f"empty or padded profile name for agent {agent!r}")
        return value


class AiDreamsProcessSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    genai_profile: str | None = Field(default=None, min_length=1)
    language: Literal["ja"] = "ja"
    cache: bool = True
    max_input_chars: int = Field(default=80000, ge=1)
    max_output_chars: int = Field(default=1500, ge=1, le=2000)
    max_candidates: int = Field(default=5, ge=1, le=10)
    max_drilldown_requests: int = Field(default=5, ge=0, le=10)
    max_drilldown_chars: int = Field(default=8000, ge=0, le=30000)
    retire_after_weeks: int = Field(default=8, ge=1)
    max_pending_proposals: int = Field(default=10, ge=1, le=100)
    zero_adoption_weeks_alert: int = Field(default=4, ge=1, le=52)


class ProcessSettings(BaseModel):
    """Work folders of the note processes; independent of the per-source review stores."""

    model_config = ConfigDict(extra="forbid")

    data_root: Path = Field(default_factory=lambda: default_app_root() / "processes" / "data")
    state_root: Path = Field(default_factory=lambda: default_app_root() / "processes" / "state")
    ai_dreams: AiDreamsProcessSettings = Field(default_factory=AiDreamsProcessSettings)
    ai_dailies: AiDailiesProcessSettings = Field(default_factory=AiDailiesProcessSettings)
    actions: ActionsLinkSettings = Field(default_factory=ActionsLinkSettings)


class ActionFrontmatter(BaseModel):
    """Frontmatter keys of an Action note; null means the Vault does not use that item."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    title: str | None = "title"
    status: str | None = "status"
    updated: str | None = "updated"
    aliases: str | None = "aliases"
    repositories: str | None = "repositories"
    # When the Action was created, started and closed; the AI's diary picks Actions as of a
    # conversation's dates.
    created: str | None = "created"
    started: str | None = "started"
    completed: str | None = "completed"


class ActionStatuses(BaseModel):
    model_config = ConfigDict(extra="forbid")

    in_progress: list[str] = Field(default_factory=lambda: ["InProgress"])
    not_started: list[str] = Field(default_factory=lambda: ["NotStarted"])
    closed: list[str] = Field(default_factory=lambda: ["Completed", "Done", "Closed"])


class ActionSections(BaseModel):
    """Regular expressions that find section headings (matched against each heading line)."""

    model_config = ConfigDict(extra="forbid")

    # Headings of the sections that hold record lines; every matching section is read. The Vault moved
    # record lines from Notes to a new Log section on 2026-11-13; earlier Actions keep them in Notes.
    notes: str = r"^#{2,6}\s+(?:\d+\.\s*)?(?:Notes|Log)\b"

    goal: str = r"^#{2,6}\s+(?:\d+\.\s*)?Goal\b"

    tasks: str = r"^#{2,6}\s+(?:\d+\.\s*)?(?:Gaps\s*&\s*Actions|Tasks)\b"

    @field_validator("notes", "goal", "tasks")
    @classmethod
    def compiles(cls, value: str) -> str:
        re.compile(value)
        return value


class ActionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dir: str | None = "actions"  # null: this Vault has no Action notes; nothing is read or linked.
    frontmatter: ActionFrontmatter = Field(default_factory=ActionFrontmatter)
    statuses: ActionStatuses = Field(default_factory=ActionStatuses)
    sections: ActionSections = Field(default_factory=ActionSections)
    # Must define the named group `evidence`; other groups (date, kind, actor, conclusion) are reported.
    record_line: str = DEFAULT_RECORD_LINE
    # Evidence text that means "the same evidence as the previous line".
    same_evidence: list[str] = Field(default_factory=lambda: ["同上"])
    # Shortest title, alias or file name that counts as a mention in a request (clue C).
    min_name_chars: int = Field(default=8, ge=2, le=200)
    # Notes in the folder without a status value (an inbox or index) are not linked.
    require_status: bool = True

    @field_validator("dir")
    @classmethod
    def relative_folder(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.replace("\\", "/").strip("/")
        if not text or ".." in text.split("/") or re.match(r"^[A-Za-z]:", text):
            raise ValueError("vault.actions.dir must be a folder relative to vault.root, or null without Actions")
        return text

    @field_validator("record_line")
    @classmethod
    def has_evidence_group(cls, value: str) -> str:
        if "evidence" not in re.compile(value).groupindex:
            raise ValueError("vault.actions.record_line must define the named group 'evidence'")
        return value


SAMPLE_DATE = date(2026, 1, 2)
SAMPLE_AGENT = "Claude Code"


def _date_template(value: str, *, folder: bool, allow_agent: bool = False) -> str:
    """A folder or file name with `{date:<strftime>}` (and optionally `{agent}`) fields."""
    text = value.replace("\\", "/").strip("/") if folder else value
    allowed = {"date", "agent"} if allow_agent else {"date"}
    for _literal, field_name, spec, conversion in Formatter().parse(text):
        if field_name is None:
            continue
        if field_name not in allowed or conversion:
            label = "{date:<format>} and {agent}" if allow_agent else "{date:<format>}"
            raise ValueError(f"only {label} fields are allowed: {value}")
        if field_name == "agent" and spec:
            raise ValueError(f"{{agent}} must not have a format specification: {value}")
    rendered = text.format(date=SAMPLE_DATE, agent=SAMPLE_AGENT) if allow_agent else text.format(date=SAMPLE_DATE)
    parts = rendered.split("/")
    if not rendered or ".." in parts or re.match(r"^[A-Za-z]:", rendered) or any(not part for part in parts):
        raise ValueError(f"must be a path relative to vault.root: {value}")
    if not folder and ("/" in rendered or not rendered.casefold().endswith(".md")):
        raise ValueError(f"must be a Markdown file name without folders: {value}")
    if any(char in rendered for char in '<>:"|?*'):
        raise ValueError(f"contains a character Windows does not allow in names: {value}")
    return text


def _has_field(value: str, name: str) -> bool:
    return any(field_name == name for _, field_name, _, _ in Formatter().parse(value))


def _validate_agent_label(agent: str) -> str:
    if not agent or "/" in agent or "\\" in agent or ".." in agent or any(c in agent for c in '<>:"|?*'):
        raise ValueError(f"invalid agent label for note path: {agent!r}")
    return agent


class DatedNoteLocation(BaseModel):
    """Where the note of one date lives: `dir` and `filename` take `{date:<strftime>}` fields."""

    model_config = ConfigDict(extra="forbid")

    dir: str
    filename: str

    @field_validator("dir")
    @classmethod
    def relative_folder(cls, value: str) -> str:
        return _date_template(value, folder=True)

    @field_validator("filename")
    @classmethod
    def markdown_name(cls, value: str) -> str:
        return _date_template(value, folder=False)

    @model_validator(mode="after")
    def one_note_per_date(self) -> Self:
        # Every date of two years, a leap year included, must name its own note; this rejects
        # formats without the day, the month or the year, and fields such as %w or %a alone.
        first = date(2027, 1, 1)
        names = {self.relative_path(date.fromordinal(first.toordinal() + offset)).casefold()
                 for offset in range(731)}
        if len(names) != 731:
            raise ValueError("dir and filename must name a different note for every date "
                             "(use the year, the month and the day, e.g. {date:%Y%m%d})")
        return self

    def relative_path(self, day: date) -> str:
        return f"{self.dir.format(date=day)}/{self.filename.format(date=day)}"


class DailySettings(DatedNoteLocation):
    """The person's Daily (one note per date); only linked from the AI's diary, never written."""

    dir: str = "dailies/{date:%Y}"
    filename: str = "{date:%Y%m%d}.md"


class AiDailySettings(BaseModel):
    """The AI's diary (design 5.4): one note per local date (or per date and agent when `{agent}` is used)."""

    model_config = ConfigDict(extra="forbid")

    dir: str = "ai-dailies/{date:%Y}"
    filename: str = "{date:%Y%m%d} AI.md"
    type: str = Field(default="aiDaily", min_length=1)
    schema_version: str = Field(default="1.0.0", pattern=r"^\d+\.\d+\.\d+$")

    @field_validator("dir")
    @classmethod
    def relative_folder(cls, value: str) -> str:
        return _date_template(value, folder=True, allow_agent=True)

    @field_validator("filename")
    @classmethod
    def markdown_name(cls, value: str) -> str:
        return _date_template(value, folder=False, allow_agent=True)

    @property
    def per_agent(self) -> bool:
        return _has_field(self.dir, "agent") or _has_field(self.filename, "agent")

    @model_validator(mode="after")
    def unique_note_paths(self) -> Self:
        first = date(2027, 1, 1)
        agents = ("Codex", "Claude Code") if self.per_agent else (None,)
        paths = [
            self.relative_path(date.fromordinal(first.toordinal() + offset), agent=agent).casefold()
            for offset in range(731)
            for agent in agents
        ]
        if len(set(paths)) != len(paths):
            raise ValueError("dir and filename must name a different note for every date "
                             "(and agent when {agent} is used; e.g. {date:%Y%m%d} {agent}.md)")
        if self.per_agent:
            basenames = {p.rsplit("/", 1)[-1] for p in paths}
            if len(basenames) != len(paths):
                raise ValueError("vault.ai_dailies.filename must include {agent} when per-agent diaries are enabled "
                                 "so WikiLink note names stay distinct (e.g. {date:%Y%m%d} {agent}.md)")
        return self

    def relative_path(self, day: date, *, agent: str | None = None) -> str:
        if self.per_agent:
            if agent is None:
                raise ValueError("agent is required when vault.ai_dailies uses {agent}")
            label = _validate_agent_label(agent)
            return f"{self.dir.format(date=day, agent=label)}/{self.filename.format(date=day, agent=label)}"
        return f"{self.dir.format(date=day)}/{self.filename.format(date=day)}"


class AiDreamsLocation(BaseModel):
    """Weekly note location, named by ISO year and week."""

    model_config = ConfigDict(extra="forbid")
    dir: str = "ai-dreams/{isoyear}"
    filename: str = "{isoyear}-W{isoweek:02d} AI.md"
    type: str = "aiDream"
    schema_version: str = Field(default="1.0.0", pattern=r"^\d+\.\d+\.\d+$")

    def relative_path(self, isoyear: int, isoweek: int) -> str:
        return f"{self.dir}/{self.filename}".format(isoyear=isoyear, isoweek=isoweek)

    @model_validator(mode="after")
    def weekly_path(self) -> Self:
        for value, folder in ((self.dir, True), (self.filename, False)):
            for _, key, spec, conversion in Formatter().parse(value):
                if key is not None and (key not in {"isoyear", "isoweek"} or conversion
                                        or spec not in {"", "d", "02d", "04d"}):
                    raise ValueError("use ISO year/week fields in vault.ai_dreams")
            name = value.format(isoyear=2026, isoweek=1)
            if "\\" in name or name.startswith("/") or "{" in name or "}" in name:
                raise ValueError("use a relative weekly note path with forward slashes")
            _date_template(name, folder=folder)
        keys = {k for _, k, _, _ in Formatter().parse(f"{self.dir}/{self.filename}")}
        if not {"isoyear", "isoweek"} <= keys:
            raise ValueError("weekly note paths must include isoyear and isoweek")
        return self


class AiMemoriesLocation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dir: str

    @field_validator("dir")
    @classmethod
    def relative_folder(cls, value: str) -> str:
        if Path(value).anchor or any(c in value for c in "{}[]#^") or "." in value.split("/"):
            raise ValueError("use a fixed relative memory folder")
        return _date_template(value, folder=True)


class DreamsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference_files: list[str] = Field(default_factory=list)
    project_files: list[str] = Field(default_factory=list)
    self_notes: list[str] = Field(default_factory=list)
    # Written as the `proposedTarget` of a hypothesis: where the person keeps what they confirm about themselves.
    hypothesis_target: str = "本人についてのノート"

    @field_validator("project_files")
    @classmethod
    def project_globs(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            if (
                not pattern.strip()
                or ":" in pattern
                or "\\" in pattern
                or pattern.startswith(("/", "~"))
                or any(s in {"", ".", ".."} for s in pattern.split("/"))
            ):
                raise ValueError("project_files must be forward-slash globs relative to a project")
        return patterns

    @field_validator("hypothesis_target")
    @classmethod
    def portable_label(cls, value: str) -> str:
        text = value.strip()
        parts = text.replace("\\", "/").split("/")
        if not text.isprintable() or not text or re.match(r"[A-Za-z]:|[/\\~]", text) or ".." in parts:
            raise ValueError("hypothesis_target must be one line: a name or a path relative to the Vault")
        return text

    @field_validator("self_notes")
    @classmethod
    def relative_globs(cls, patterns: list[str]) -> list[str]:
        if any(not s or Path(s).anchor or ".." in Path(s).parts for s in patterns):
            raise ValueError("self_notes must be glob patterns relative to the Vault")
        return patterns


class ReviewStatusSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(default="reviewStatus", pattern=r"^[^:#\s]+$")
    unreviewed: str = "unreviewed"
    accepted: str = "accepted"


class VaultSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: Path | None = None
    dreams: DreamsSettings = Field(default_factory=DreamsSettings)
    review_status: ReviewStatusSettings = Field(default_factory=ReviewStatusSettings)
    instruction_files: list[str] = Field(default_factory=lambda: [
        "**/AGENTS.md", "**/CLAUDE.md", "**/SKILL.md", "**/*Spec*.md", "specs/**/*.md",
    ])
    actions: ActionSettings = Field(default_factory=ActionSettings)
    dailies: DailySettings = Field(default_factory=DailySettings)
    ai_memories: AiMemoriesLocation | None = None
    ai_dreams: AiDreamsLocation | None = None
    ai_dailies: AiDailySettings = Field(default_factory=AiDailySettings)

    @model_validator(mode="after")
    def separate_memory_folder(self) -> Self:
        if self.ai_memories:
            memory = Path(self.ai_memories.dir).as_posix().casefold()
            for key, folder in (
                ("ai_dreams", (self.ai_dreams or AiDreamsLocation()).dir),
                ("ai_dailies", self.ai_dailies.dir),
                ("dailies", self.dailies.dir),
            ):
                if Path(folder).as_posix().casefold() == memory:
                    raise ValueError(f"vault.ai_memories.dir overlaps vault.{key}.dir")
        return self

    @property
    def actions_root(self) -> Path | None:
        if self.root is None or self.actions.dir is None:
            return None
        return self.root.joinpath(*self.actions.dir.split("/"))
