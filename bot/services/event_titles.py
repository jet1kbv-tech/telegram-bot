from typing import Any
from unicodedata import category


MAX_EVENT_TITLE_LENGTH = 300


def validate_edited_title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    title = value.strip()
    if not title or len(title) > MAX_EVENT_TITLE_LENGTH:
        return None
    if any(category(char) in {"Cc", "Zl", "Zp"} for char in title):
        return None
    return title if any(char.isprintable() and not char.isspace() for char in title) else None


INVALID_TITLE_MESSAGE = f"Отправь непустое название одной строкой (до {MAX_EVENT_TITLE_LENGTH} символов) или /cancel."


def title_edit_prompt(title: str) -> str:
    return f"Текущее название: {title}\n\nОтправь новое название или /cancel для отмены."
