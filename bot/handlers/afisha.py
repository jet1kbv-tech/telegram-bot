from datetime import datetime
from typing import Any, Awaitable, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes, ConversationHandler

from bot.states import (
    ADDING_EVENT_DATE,
    ADDING_EVENT_END_DATE,
    ADDING_EVENT_END_TIME,
    ADDING_EVENT_LINK,
    ADDING_EVENT_PLACE,
    ADDING_EVENT_TIME,
    ADDING_EVENT_TITLE,
    EDITING_AFISHA_DATE,
    EDITING_AFISHA_TIME,
    EDITING_AFISHA_TITLE,
    SECTION,
)
from bot.services.afisha_calendar_sync import (
    build_afisha_projection_id,
    project_afisha_to_calendars,
    remove_afisha_from_calendars,
)
from bot.services.event_lifetime import is_event_effectively_actual
from bot.storage import find_item, normalize_event, sort_events, storage
from bot.storage import format_event_dt
from bot.utils import (ensure_access, get_wishlist_owner_by_user, item_status_label,
                       normalize_entity_title, remember_current_chat)
from bot.services.actions.afisha import MAX_AFISHA_TITLE_LENGTH, create_afisha_event
from bot.services.actions.existing import mutate_existing
from bot.services.nl_intent import IntentKind



_build_item_text: Callable[[str, dict[str, Any]], str] | None = None
_item_keyboard: Callable[..., InlineKeyboardMarkup] | None = None
_notify_other_user_about_afisha_item: Callable[[ContextTypes.DEFAULT_TYPE, Update, dict[str, Any]], Awaitable[None]] | None = None


def configure_afisha_handlers(
    *,
    build_item_text: Callable[[str, dict[str, Any]], str],
    item_keyboard: Callable[..., InlineKeyboardMarkup],
    notify_other_user_about_afisha_item: Callable[[ContextTypes.DEFAULT_TYPE, Update, dict[str, Any]], Awaitable[None]],
) -> None:
    global _build_item_text, _item_keyboard, _notify_other_user_about_afisha_item
    _build_item_text = build_item_text
    _item_keyboard = item_keyboard
    _notify_other_user_about_afisha_item = notify_other_user_about_afisha_item


def _require_build_item_text() -> Callable[[str, dict[str, Any]], str]:
    if _build_item_text is None:
        raise RuntimeError("Afisha handlers are not configured")
    return _build_item_text


def _require_item_keyboard() -> Callable[..., InlineKeyboardMarkup]:
    if _item_keyboard is None:
        raise RuntimeError("Afisha handlers are not configured")
    return _item_keyboard


def build_afisha_item_text(item: dict[str, Any]) -> str:
    lines = [
        f"🗓 {item['title']}",
        f"Статус: {item_status_label('afisha', item['status'])}",
        f"Когда: {format_event_dt(item)}",
    ]
    if item.get("place"):
        lines.append(f"Где: {item['place']}")
    if item.get("link"):
        lines.append(f"Ссылка: {item['link']}")
    return "\n".join(lines)


def build_afisha_list_button_text(item: dict[str, Any]) -> str:
    return f"{format_event_dt(item)} · {item['title']}"


def get_actual_afisha_items(data: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    actual_items = [item for item in data.get("afisha", [])
                    if is_event_effectively_actual(data, "afisha", item, now)]
    return sort_events(actual_items)


def afisha_empty_list_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➕ Добавить событие", callback_data="add|afisha")],
            [InlineKeyboardButton("📅 Календарь", callback_data="calendar_menu")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="menu|afisha")],
            [InlineKeyboardButton("🏠 В меню", callback_data="menu:main")],
        ]
    )


def apply_afisha_status_update(data: dict[str, Any], item: dict[str, Any], new_status: str) -> None:
    if new_status != "active":
        item["notified_24h"] = True
        remove_afisha_from_calendars(data, str(item.get("id") or ""))
        return

    project_afisha_to_calendars(data, item)


def apply_afisha_delete(data: dict[str, Any], item: dict[str, Any]) -> None:
    from bot.services.event_attachments import delete_attachments_for_event
    delete_attachments_for_event(data, "afisha", str(item.get("id") or ""))
    remove_afisha_from_calendars(data, str(item.get("id") or ""))


def afisha_edit_menu_keyboard(item_id: str, page: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✏️ Изменить название", callback_data=f"af_edit_field|{item_id}|title|{page}")],
            [InlineKeyboardButton("📅 Изменить дату", callback_data=f"af_edit_field|{item_id}|date|{page}")],
            [InlineKeyboardButton("🕒 Изменить время", callback_data=f"af_edit_field|{item_id}|time|{page}")],
            [InlineKeyboardButton("⬅️ К событию", callback_data=f"view|afisha|{item_id}|{page}")],
            [InlineKeyboardButton("🏠 В меню", callback_data="menu:main")],
        ]
    )


async def edit_afisha_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    item_id = context.user_data.get("editing_afisha_item_id")
    page = context.user_data.get("editing_afisha_page", 0)
    result = mutate_existing(IntentKind.UPDATE_AFISHA_EVENT, {
        "_id": item_id,
        "_bucket": "afisha",
        "_expected": {"title": context.user_data.get("editing_afisha_original_title")},
        "_changes": {"title": update.message.text},
    })
    if result.status == "invalid":
        await update.message.reply_text(
            f"Отправь непустое название одной строкой (до {MAX_AFISHA_TITLE_LENGTH} символов) или /cancel."
        )
        return EDITING_AFISHA_TITLE

    context.user_data.pop("editing_afisha_item_id", None)
    context.user_data.pop("editing_afisha_page", None)
    context.user_data.pop("editing_afisha_original_title", None)
    if result.status == "conflict":
        await update.message.reply_text("Название уже изменилось. Открой редактирование ещё раз.",
                                        reply_markup=afisha_edit_menu_keyboard(item_id, page))
    elif result.item is None:
        await update.message.reply_text("Событие не найдено. Возможно, оно уже удалено.")
    else:
        build_item_text = _require_build_item_text()
        item_keyboard = _require_item_keyboard()
        await update.message.reply_text(
            build_item_text("afisha", result.item),
            reply_markup=item_keyboard("afisha", result.item, page=page, actor_key=get_wishlist_owner_by_user(update)),
        )
    return SECTION


async def edit_afisha_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    date_raw = (update.message.text or "").strip()
    try:
        datetime.strptime(date_raw, "%Y-%m-%d")
    except ValueError:
        await update.message.reply_text("Дата должна быть в формате ГГГГ-ММ-ДД. Попробуй ещё раз:")
        return EDITING_AFISHA_DATE

    item_id = str(context.user_data.get("editing_afisha_item_id") or "")
    page = int(context.user_data.get("editing_afisha_page") or 0)
    if not item_id:
        await update.message.reply_text("Не удалось понять, какое событие редактировать.")
        return SECTION

    data = storage.load()
    item = find_item(data.get("afisha", []), item_id)
    if not item:
        await update.message.reply_text("Событие не найдено. Возможно, оно уже удалено.")
        return SECTION

    original_date = str(item.get("date") or "")
    item["date"] = date_raw
    normalized_item = normalize_event(item)
    if normalized_item is None:
        item["date"] = original_date
        await update.message.reply_text("Не удалось применить дату: проверь диапазон начала и окончания. Попробуй ещё раз:")
        return EDITING_AFISHA_DATE

    item.clear()
    item.update(normalized_item)
    if original_date != date_raw:
        item["notified_24h"] = False
        item["notified_morning"] = False
        remove_afisha_from_calendars(data, item_id)
    project_afisha_to_calendars(data, item)
    data["afisha"] = sort_events(data.get("afisha", []))
    if original_date != date_raw:
        for owner in ("vova", "sasha"):
            projection_id = build_afisha_projection_id(item_id, owner)
            projection = find_item(data.get("calendars", {}).get(owner, []), projection_id)
            if projection:
                projection["notified_24h"] = False
    storage.save(data)

    build_item_text = _require_build_item_text()
    item_keyboard = _require_item_keyboard()
    await update.message.reply_text(
        f"Дата обновлена:\n\n{build_item_text('afisha', item)}",
        reply_markup=item_keyboard("afisha", item, page=page,
                                   actor_key=get_wishlist_owner_by_user(update)),
    )
    context.user_data.pop("editing_afisha_item_id", None)
    context.user_data.pop("editing_afisha_page", None)
    return SECTION


async def edit_afisha_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    time_raw = (update.message.text or "").strip()
    try:
        datetime.strptime(time_raw, "%H:%M")
    except ValueError:
        await update.message.reply_text("Время должно быть в формате ЧЧ:ММ. Попробуй ещё раз:")
        return EDITING_AFISHA_TIME

    item_id = str(context.user_data.get("editing_afisha_item_id") or "")
    page = int(context.user_data.get("editing_afisha_page") or 0)
    if not item_id:
        await update.message.reply_text("Не удалось понять, какое событие редактировать.")
        return SECTION

    data = storage.load()
    item = find_item(data.get("afisha", []), item_id)
    if not item:
        await update.message.reply_text("Событие не найдено. Возможно, оно уже удалено.")
        return SECTION

    original_time = str(item.get("time") or "")
    item["time"] = time_raw
    normalized_item = normalize_event(item)
    if normalized_item is None:
        item["time"] = original_time
        await update.message.reply_text("Не удалось применить время: проверь диапазон начала и окончания. Попробуй ещё раз:")
        return EDITING_AFISHA_TIME

    item.clear()
    item.update(normalized_item)
    if original_time != time_raw:
        item["notified_24h"] = False
        item["notified_morning"] = False
        remove_afisha_from_calendars(data, item_id)
    project_afisha_to_calendars(data, item)
    data["afisha"] = sort_events(data.get("afisha", []))
    if original_time != time_raw:
        for owner in ("vova", "sasha"):
            projection_id = build_afisha_projection_id(item_id, owner)
            projection = find_item(data.get("calendars", {}).get(owner, []), projection_id)
            if projection:
                projection["notified_24h"] = False
    storage.save(data)

    build_item_text = _require_build_item_text()
    item_keyboard = _require_item_keyboard()
    await update.message.reply_text(
        f"Время обновлено:\n\n{build_item_text('afisha', item)}",
        reply_markup=item_keyboard("afisha", item, page=page,
                                   actor_key=get_wishlist_owner_by_user(update)),
    )
    context.user_data.pop("editing_afisha_item_id", None)
    context.user_data.pop("editing_afisha_page", None)
    return SECTION


async def add_event_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    title = (update.message.text or "").strip()
    if not title:
        await update.message.reply_text("Название события не должно быть пустым. Попробуй ещё раз:")
        return ADDING_EVENT_TITLE
    context.user_data["event_title"] = normalize_entity_title(title)
    await update.message.reply_text("Теперь отправь место. Если не нужно, напиши -")
    return ADDING_EVENT_PLACE


async def add_event_place(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    place = (update.message.text or "").strip()
    if place == "-":
        place = ""
    context.user_data["event_place"] = place
    await update.message.reply_text("Теперь отправь дату в формате ГГГГ-ММ-ДД, например 2026-04-05")
    return ADDING_EVENT_DATE


async def add_event_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    date_raw = (update.message.text or "").strip()
    try:
        datetime.strptime(date_raw, "%Y-%m-%d")
    except ValueError:
        await update.message.reply_text("Дата должна быть в формате ГГГГ-ММ-ДД. Попробуй ещё раз:")
        return ADDING_EVENT_DATE
    context.user_data["event_date"] = date_raw
    await update.message.reply_text("Теперь отправь время начала в формате ЧЧ:ММ, например 19:30")
    return ADDING_EVENT_TIME


async def add_event_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    time_raw = (update.message.text or "").strip()
    try:
        datetime.strptime(time_raw, "%H:%M")
    except ValueError:
        await update.message.reply_text("Время начала должно быть в формате ЧЧ:ММ. Попробуй ещё раз:")
        return ADDING_EVENT_TIME
    context.user_data["event_time"] = time_raw
    await update.message.reply_text("Теперь отправь дату окончания в формате ГГГГ-ММ-ДД. Если не нужно, напиши -")
    return ADDING_EVENT_END_DATE


async def add_event_end_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    end_date_raw = (update.message.text or "").strip()
    if end_date_raw == "-":
        end_date_raw = ""
    if end_date_raw:
        try:
            datetime.strptime(end_date_raw, "%Y-%m-%d")
        except ValueError:
            await update.message.reply_text("Дата окончания должна быть в формате ГГГГ-ММ-ДД или -. Попробуй ещё раз:")
            return ADDING_EVENT_END_DATE
        start_date = context.user_data.get("event_date", "")
        if end_date_raw < start_date:
            await update.message.reply_text("Дата окончания не может быть раньше даты начала. Попробуй ещё раз:")
            return ADDING_EVENT_END_DATE
    context.user_data["event_end_date"] = end_date_raw
    await update.message.reply_text("Теперь отправь время окончания в формате ЧЧ:ММ. Если не нужно, напиши -")
    return ADDING_EVENT_END_TIME


async def add_event_end_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    end_time_raw = (update.message.text or "").strip()
    if end_time_raw == "-":
        end_time_raw = ""
    if end_time_raw:
        try:
            datetime.strptime(end_time_raw, "%H:%M")
        except ValueError:
            await update.message.reply_text("Время окончания должно быть в формате ЧЧ:ММ или -. Попробуй ещё раз:")
            return ADDING_EVENT_END_TIME

        start_date = context.user_data.get("event_date", "")
        start_time = context.user_data.get("event_time", "")
        end_date = context.user_data.get("event_end_date") or start_date
        try:
            start_dt = datetime.strptime(f"{start_date} {start_time}", "%Y-%m-%d %H:%M")
            end_dt = datetime.strptime(f"{end_date} {end_time_raw}", "%Y-%m-%d %H:%M")
        except ValueError:
            await update.message.reply_text("Не удалось распознать дату или время окончания. Попробуй ещё раз:")
            return ADDING_EVENT_END_TIME
        if end_dt < start_dt:
            await update.message.reply_text("Окончание не может быть раньше начала. Попробуй ещё раз:")
            return ADDING_EVENT_END_TIME

    context.user_data["event_end_time"] = end_time_raw
    await update.message.reply_text("Теперь отправь ссылку. Если ссылки нет, напиши -")
    return ADDING_EVENT_LINK


async def add_event_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await ensure_access(update):
        return ConversationHandler.END
    await remember_current_chat(update)
    link = (update.message.text or "").strip()
    if link == "-":
        link = ""

    item = {
        "title": context.user_data.get("event_title", "Без названия"),
        "place": context.user_data.get("event_place", ""),
        "date": context.user_data.get("event_date", ""),
        "time": context.user_data.get("event_time", ""),
        "end_date": context.user_data.get("event_end_date", ""),
        "end_time": context.user_data.get("event_end_time", ""),
        "link": link,
    }
    try:
        normalized_item = create_afisha_event(item)
    except ValueError:
        await update.message.reply_text("Не удалось сохранить событие: проверь дату и время.")
        return SECTION

    if _notify_other_user_about_afisha_item is not None:
        await _notify_other_user_about_afisha_item(context, update, normalized_item)

    for key in ["event_title", "event_place", "event_date", "event_time", "event_end_date", "event_end_time"]:
        context.user_data.pop(key, None)
    context.user_data["active_section"] = "afisha"

    build_item_text = _require_build_item_text()
    item_keyboard = _require_item_keyboard()

    await update.message.reply_text(
        f"Событие сохранено:\n\n{build_item_text('afisha', normalized_item)}",
        reply_markup=item_keyboard("afisha", normalized_item, page=0,
                                   actor_key=get_wishlist_owner_by_user(update)),
    )
    return SECTION
