from __future__ import annotations

from typing import Any
from unicodedata import category

from bot.services.afisha_calendar_sync import project_afisha_to_calendars
from bot.storage import make_id, normalize_event, sort_events, storage


MAX_AFISHA_TITLE_LENGTH = 300


def validate_edited_title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    title = value.strip()
    if not title or len(title) > MAX_AFISHA_TITLE_LENGTH:
        return None
    if any(category(char) in {"Cc", "Zl", "Zp"} for char in title):
        return None
    return title if any(char.isprintable() and not char.isspace() for char in title) else None


def create_afisha_event(arguments: dict[str, Any]) -> dict[str, Any]:
    item = normalize_event({
        "id": make_id(), "title": arguments.get("title"), "place": arguments.get("place") or "",
        "date": arguments.get("date"), "time": arguments.get("time"), "end_date": arguments.get("end_date") or "",
        "end_time": arguments.get("end_time") or "", "link": arguments.get("link") or "", "status": "active",
        "notified_24h": False, "notified_morning": False,
    })
    if item is None:
        raise ValueError("invalid_afisha_event")
    def mutator(data: dict[str, Any]) -> None:
        data.setdefault("afisha", []).append(item)
        data["afisha"] = sort_events(data["afisha"])
        project_afisha_to_calendars(data, item)
    storage.update(mutator)
    return item
