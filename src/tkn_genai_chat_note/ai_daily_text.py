"""Plain text conventions shared by diary extraction and rendering."""

import re
from typing import Any

from .safety import redact as redact

SECTIONS = ("今日やったこと", "うまくいったこと", "うまくいかなかったこと", "本人から学んだこと", "持ち越し")


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {redact(k): redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    return redact(value) if isinstance(value, str) else value


ARCHIVE_NOTICE = "> [!warning] 会話のバックアップを開けませんでした"
_NOTICE_LINE = re.compile(rf"^{re.escape(ARCHIVE_NOTICE)}[^\n]*\n+", re.MULTILINE)


def archive_notice(names: list[str]) -> str:
    """One line at the top of a diary written while an archive could not be opened; empty without one."""
    if not names:
        return ""
    settings = "、".join(f"`chat_sources.{name}.archive`" for name in names)
    return redact(f"{ARCHIVE_NOTICE}。アプリに残っていない会話が、この日記から抜けている可能性があります"
                  f"（確かめる設定：{settings}）。")


def written_archive_notice(text: str) -> str:
    """The notice a note already has; empty without one."""
    found = _NOTICE_LINE.search(text)
    return found.group(0).rstrip("\n") if found else ""


def without_archive_notice(text: str) -> str:
    """The note without the notice, which is neither diary content nor evidence. Expects LF line breaks."""
    return _NOTICE_LINE.sub("", text)
