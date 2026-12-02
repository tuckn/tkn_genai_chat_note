"""Plain text conventions shared by diary extraction and rendering."""

from typing import Any

from .safety import redact as redact

SECTIONS = ("今日やったこと", "うまくいったこと", "うまくいかなかったこと", "本人から学んだこと", "持ち越し")


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {redact(k): redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    return redact(value) if isinstance(value, str) else value
