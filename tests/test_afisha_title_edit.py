from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import ConversationHandler

from bot import runtime
from bot.app import build_app
from bot.handlers import afisha, calendar, common
from bot.services.actions import existing
from bot.services.afisha_calendar_sync import project_afisha_to_calendars
from bot.services.context_engine import build_context_bundle
from bot.services.proactive_trip_reminders import scan_trip_reminders
from bot.services.upcoming_brief import build_upcoming_brief, render_upcoming_brief
from bot.storage import JsonStorage


@pytest.fixture
def store(monkeypatch, tmp_path):
    store = JsonStorage(tmp_path / "data.json")
    data = store.load()
    event = {"id": "show", "title": "Концерт", "date": "2026-09-10", "time": "19:00",
             "end_date": "2026-09-10", "end_time": "21:00", "status": "active",
             "place": "Клуб", "link": "https://example.org", "participants": ["vova", "sasha"],
             "notified_24h": True, "notified_morning": False}
    data["afisha"].append(event)
    project_afisha_to_calendars(data, event)
    data["calendars"]["vova"][0]["notified_24h"] = True
    data["tickets"]["active"].append({
        "id": "ticket", "title": "Балкон", "afisha_id": "show", "date": event["date"], "time": event["time"],
        "attachments": [{"kind": "document", "file_id": "ticket-pdf"}],
    })
    data["event_attachments"].append({
        "id": "doc", "parent_type": "afisha", "parent_event_id": "show", "person": "both",
        "telegram_media_type": "document", "telegram_file_id": "pass-pdf",
    })
    data["meta"]["user_chats"] = {"wp_bvv": 100}
    data["meta"]["trip_reminder_deliveries"] = ["a" * 64]
    store.save(data)

    for target in (runtime, existing, afisha, calendar):
        monkeypatch.setattr(target, "storage", store)
    monkeypatch.setattr("bot.storage.storage", store)
    monkeypatch.setattr("bot.utils.storage", store)
    monkeypatch.setattr(afisha, "_build_item_text", runtime.build_item_text)
    monkeypatch.setattr(afisha, "_item_keyboard", runtime.item_keyboard)
    monkeypatch.setattr(calendar, "_safe_edit_message", runtime.safe_edit_message)
    monkeypatch.setattr(common, "_main_menu_keyboard", runtime.main_menu_keyboard)
    return store


def update(*, text=None, callback=None, username="wp_bvv"):
    query = SimpleNamespace(data=callback, answer=AsyncMock(), edit_message_text=AsyncMock()) if callback else None
    return SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=100),
                           effective_user=SimpleNamespace(username=username),
                           message=None if query else SimpleNamespace(text=text, reply_text=AsyncMock()))


async def open_title(context):
    menu = update(callback="af_edit|show|3")
    assert await runtime.section_router(menu, context) == afisha.SECTION
    keyboard = menu.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    button = next(b for row in keyboard.inline_keyboard for b in row if b.text == "✏️ Изменить название")
    prompt = update(callback=button.callback_data)
    assert await runtime.section_router(prompt, context) == afisha.EDITING_AFISHA_TITLE
    return prompt.callback_query.edit_message_text.await_args.kwargs["text"]


async def test_title_edit_preserves_event_links_delivery_and_card_page(store):
    context = SimpleNamespace(user_data={})
    prompt = await open_title(context)
    assert "Концерт" in prompt and "новое название" in prompt and "/cancel" in prompt
    expected = store.load()
    title = "iConcert 🎵"
    message = update(text=f"  {title}  ")
    assert await afisha.edit_afisha_title(message, context) == afisha.SECTION

    expected["afisha"][0]["title"] = title
    assert expected["afisha"][0]["participants"] == ["vova", "sasha"]
    assert expected["tickets"]["active"][0]["attachments"][0]["file_id"] == "ticket-pdf"
    assert expected["event_attachments"][0]["parent_event_id"] == "show"
    for calendar in expected["calendars"].values():
        calendar[0]["title"] = title
    saved = store.load()
    assert saved == expected
    assert not context.user_data
    card = message.message.reply_text.await_args
    assert card.args == (runtime.build_item_text("afisha", saved["afisha"][0]),)
    assert card.kwargs["reply_markup"] == runtime.item_keyboard("afisha", saved["afisha"][0], 3, actor_key="vova")

    now = datetime(2026, 9, 10, 9)
    for actor in ("vova", "sasha"):
        bundle = build_context_bundle(saved, actor, now, "Europe/Moscow")
        assert [(row.canonical_parent_id, row.title) for row in bundle.events] == [("show", title)]
        brief = build_upcoming_brief(bundle, actor_key=actor, date_from=now.date(), date_to=now.date())
        assert title in render_upcoming_brief(brief, today=now.date())


@pytest.mark.parametrize("invalid", ["", "  \t ", "строка\nстрока", "A\x00B", "\u200b", "я" * 301, None])
async def test_invalid_title_can_be_retried_or_cancelled(store, invalid):
    before = store.load()
    context = SimpleNamespace(user_data={})
    await open_title(context)
    message = update(text=invalid)
    assert await afisha.edit_afisha_title(message, context) == afisha.EDITING_AFISHA_TITLE
    assert "/cancel" in message.message.reply_text.await_args.args[0]
    assert context.user_data["editing_afisha_item_id"] == "show"
    assert await common.cancel(update(text="/cancel"), context) == common.MENU
    assert not context.user_data
    assert store.load() == before


async def test_title_permissions_on_open_and_submit(store):
    context = SimpleNamespace(user_data={})
    before = store.load()
    denied = update(callback="af_edit_field|show|title|3", username="outsider")
    assert await runtime.section_router(denied, context) == ConversationHandler.END
    denied.callback_query.edit_message_text.assert_not_awaited()
    await open_title(context)
    assert await afisha.edit_afisha_title(update(text="Нет", username="outsider"), context) == ConversationHandler.END
    assert store.load() == before


async def test_concurrent_title_change_is_not_overwritten(store):
    first, second = SimpleNamespace(user_data={}), SimpleNamespace(user_data={})
    await open_title(first)
    await open_title(second)
    await afisha.edit_afisha_title(update(text="Первое"), first)
    message = update(text="Второе")
    assert await afisha.edit_afisha_title(message, second) == afisha.SECTION
    assert "уже изменилось" in message.message.reply_text.await_args.args[0]
    assert store.load()["afisha"][0]["title"] == "Первое"


def test_event_normalization_preserves_only_recognized_fields(store):
    data = store.load()
    event = data["afisha"][0]
    event["extra"] = "ignored"
    store.save(data)
    saved = store.load()["afisha"][0]
    assert saved["participants"] == ["vova", "sasha"]
    assert "extra" not in saved

    del event["participants"]
    store.save(data)
    assert "participants" not in store.load()["afisha"][0]


@pytest.mark.parametrize("status", ["active", "done"])
async def test_rename_only_existing_calendar_links(store, status):
    data = store.load()
    data["afisha"][0]["status"] = status
    data["calendars"]["sasha"] = []
    data["calendars"]["vova"][0]["id"] = "legacy-projection"
    store.save(data)
    context = SimpleNamespace(user_data={})
    await open_title(context)
    await afisha.edit_afisha_title(update(text="Архив"), context)
    calendars = store.load()["calendars"]
    assert calendars["sasha"] == []
    assert calendars["vova"] == [{**data["calendars"]["vova"][0], "title": "Архив"}]


@pytest.mark.parametrize(("field", "value", "state", "handler"), [
    ("date", "2026-09-09", afisha.EDITING_AFISHA_DATE, afisha.edit_afisha_date),
    ("time", "18:00", afisha.EDITING_AFISHA_TIME, afisha.edit_afisha_time),
])
async def test_existing_schedule_edits_still_reschedule_reminders(store, field, value, state, handler):
    context = SimpleNamespace(user_data={})
    assert await runtime.section_router(update(callback=f"af_edit_field|show|{field}|0"), context) == state
    assert await handler(update(text=value), context) == afisha.SECTION
    saved = store.load()
    assert saved["afisha"][0][field] == value
    assert not saved["afisha"][0]["notified_24h"]
    for events in saved["calendars"].values():
        assert events[0]["date" if field == "date" else "start_time"] == value
        assert not events[0]["notified_24h"]


@pytest.mark.parametrize(("now", "flag"), [
    (datetime(2026, 9, 9, 19), "notified_24h"),
    (datetime(2026, 9, 10, 9), "notified_morning"),
])
async def test_rename_during_reminder_delivery_survives_and_does_not_send_twice(store, monkeypatch, now, flag):
    class Clock(datetime):
        @classmethod
        def now(cls):
            return now

    monkeypatch.setattr(runtime, "datetime", Clock)
    monkeypatch.setattr(runtime, "_notification_weather_provider", None)
    data = store.load()
    data["afisha"][0][flag] = False
    store.save(data)
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    await open_title(context)

    async def rename_during_send(**kwargs):
        await afisha.edit_afisha_title(update(text="Новое"), context)

    context.bot.send_message.side_effect = rename_during_send
    await runtime.check_afisha_notifications(context)
    assert store.load()["afisha"][0][flag] is True
    assert store.load()["afisha"][0]["title"] == "Новое"
    # Also rename after delivery, while the same reminder is still eligible.
    await open_title(context)
    await afisha.edit_afisha_title(update(text="Финал"), context)
    await runtime.check_afisha_notifications(context)
    context.bot.send_message.assert_awaited_once()


async def test_trip_reminder_acknowledgement_preserves_rename(store):
    data = store.load()
    data["event_attachments"][0].update({
        "semantic_type": "transport_ticket", "transport_type": "train", "origin": "Москва",
        "destination": "Казань", "date": "2026-09-10", "departure_time": "12:00",
    })
    store.save(data)
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    await open_title(context)

    async def rename_during_send(**kwargs):
        await afisha.edit_afisha_title(update(text="Поездка"), context)

    context.bot.send_message.side_effect = rename_during_send
    options = dict(storage=store, bot=context.bot, actors={"wp_bvv": {"wishlist_owner": "vova"}},
                   timezone="Europe/Moscow", grace=timedelta(minutes=30), now=datetime(2026, 9, 9, 12))
    assert (await scan_trip_reminders(**options))["sent"] == 1
    assert (await scan_trip_reminders(**options))["deduped"] == 1
    context.bot.send_message.assert_awaited_once()
    assert store.load()["afisha"][0]["title"] == "Поездка"


def test_title_input_routing_preserves_free_text_and_cancel(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    app = build_app()
    conversation = next(h for h in app.handlers[0] if isinstance(h, ConversationHandler))
    handlers = conversation.states[afisha.EDITING_AFISHA_TITLE]
    message = {"message_id": 1, "date": 0, "chat": {"id": 100, "type": "private"}}

    def matching_handlers(**fields):
        upd = Update.de_json({"update_id": 1, "message": {**message, **fields}}, app.bot)
        return [handler.callback for handler in handlers if handler.check_update(upd)]

    assert matching_handlers(text="Москва") == [afisha.edit_afisha_title]
    assert matching_handlers(text="/cancel", entities=[{"type": "bot_command", "offset": 0, "length": 7}]) == []
    assert any(h.callback is common.cancel and "cancel" in h.commands for h in conversation.fallbacks)


def add_manual(store):
    data = store.load()
    data["calendars"]["vova"].append({
        "id": "manual", "owner": "vova", "title": "Урок", "date": "2026-09-10", "start_time": "19:00",
        "end_time": "20:00", "comment": "зал", "participants": ["vova"], "notified_24h": True,
    })
    store.save(data)


async def open_calendar_title(context, item_id, username="wp_bvv"):
    prompt = update(callback=f"cal_edit_field|vova|{item_id}|title|2", username=username)
    state = await runtime.section_router(prompt, context)
    return state, prompt.callback_query.edit_message_text.await_args.kwargs["text"]


async def test_manual_calendar_title(store, monkeypatch):
    add_manual(store)
    ctx = SimpleNamespace(user_data={}, bot=AsyncMock())
    state, prompt = await open_calendar_title(ctx, "manual")
    assert state == calendar.EDITING_CALENDAR_TITLE and "Урок" in prompt
    expected = store.load()
    message = update(text="  Новый урок  ")
    assert await calendar.edit_calendar_title(message, ctx) == calendar.SECTION
    item = next(i for i in expected["calendars"]["vova"] if i["id"] == "manual")
    item["title"] = "Новый урок"
    assert item["participants"] == ["vova"]
    assert store.load() == expected
    assert message.message.reply_text.await_args.args == (calendar.build_calendar_event_text(item),)

    class Clock(datetime):
        @classmethod
        def now(cls):
            return datetime(2026, 9, 9, 19)

    monkeypatch.setattr(runtime, "datetime", Clock)
    await runtime.check_afisha_notifications(ctx)
    ctx.bot.send_message.assert_not_awaited()


async def test_calendar_permissions_and_cancel(store):
    add_manual(store)
    ctx = SimpleNamespace(user_data={})
    state, _ = await open_calendar_title(ctx, "manual", "privetnormalno")
    assert state == calendar.SECTION and not ctx.user_data
    await open_calendar_title(ctx, "manual")
    await calendar.edit_calendar_title(update(text="Нет", username="privetnormalno"), ctx)
    await open_calendar_title(ctx, "manual")
    before = store.load()
    assert await calendar.edit_calendar_title(update(text=" "), ctx) == calendar.EDITING_CALENDAR_TITLE
    await common.cancel(update(text="/cancel"), ctx)
    assert not ctx.user_data and store.load() == before


async def test_calendar_afisha_bidirectional_rename_and_conflict(store):
    first, second = SimpleNamespace(user_data={}), SimpleNamespace(user_data={})
    expected = store.load()
    projection = expected["calendars"]["vova"][0]
    await open_title(first)
    state, prompt = await open_calendar_title(second, projection["id"])
    assert state == calendar.EDITING_CALENDAR_TITLE and "Концерт" in prompt
    await calendar.edit_calendar_title(update(text="Фестиваль"), second)
    await afisha.edit_afisha_title(update(text="Устарело"), first)
    for title in ("Фестиваль", "Театр"):
        expected["afisha"][0]["title"] = title
        for items in expected["calendars"].values():
            items[0]["title"] = title
        if title == "Театр":
            await open_calendar_title(second, projection["id"])
            await open_title(first)
            await afisha.edit_afisha_title(update(text=title), first)
            await calendar.edit_calendar_title(update(text="Устарело"), second)
        assert store.load() == expected


async def test_calendar_card_entry_points_and_missing_projection(store):
    add_manual(store)
    data = store.load()
    data["calendars"]["sasha"] = []
    store.save(data)
    ctx = SimpleNamespace(user_data={})
    projection = data["calendars"]["vova"][0]
    for route, expected_title in [(f"cal_view|vova|{projection['id']}|2", "Концерт"),
                                  ("cal_edit|vova|manual|2", "Урок")]:
        card = update(callback=route)
        await runtime.section_router(card, ctx)
        keyboard = card.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
        button = next(b for row in keyboard.inline_keyboard for b in row if b.text == "✏️ Изменить название")
        prompt = update(callback=button.callback_data)
        assert await runtime.section_router(prompt, ctx) == calendar.EDITING_CALENDAR_TITLE
        assert expected_title in prompt.callback_query.edit_message_text.await_args.kwargs["text"]
        await calendar.edit_calendar_title(update(text="Новое"), ctx)
    assert store.load()["calendars"]["sasha"] == []
