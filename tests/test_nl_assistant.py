import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from bot.handlers import nl_assistant
from bot.handlers.attachment_delivery import AttachmentDeliveryResult
from bot.services.nl_intent import IntentKind, IntentParserInvalidOutput, IntentParserTimeout, IntentParserUnavailable, ParsedIntent
from bot.states import ADDING_CALENDAR_EVENT_TITLE, ADDING_EVENT_TITLE, ADDING_PURCHASE_TITLE, AI_CLARIFYING, MENU, SECTION, SELECTING_FILM_METADATA
from bot.storage import JsonStorage


class FakeParser:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def parse(self, text, context):
        self.calls.append((text, context))
        return self.result


class FailingParser:
    def __init__(self, error):
        self.error = error

    async def parse(self, text, context):
        raise self.error


def run(coro):
    return asyncio.run(coro)


def update(*, text="command", callback_data=None):
    waiting = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    message = SimpleNamespace(text=text, reply_text=AsyncMock(return_value=waiting), waiting=waiting)
    query = None
    if callback_data:
        query = SimpleNamespace(data=callback_data, answer=AsyncMock(), edit_message_text=AsyncMock(), message=message)
    return SimpleNamespace(
        effective_message=message, message=message, callback_query=query,
        effective_chat=SimpleNamespace(id=1), effective_user=SimpleNamespace(username="wp_bvv"),
    )


def file_update(*, caption):
    result = update(text=None)
    result.message.caption = caption
    result.message.document = SimpleNamespace(file_id="private", file_unique_id="unique",
                                              file_name="private.pdf", mime_type="application/pdf")
    result.message.photo = []
    return result


def context():
    return SimpleNamespace(user_data={}, bot=SimpleNamespace(
        send_chat_action=AsyncMock(), send_document=AsyncMock(), send_photo=AsyncMock()))


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(nl_assistant, "ensure_access", AsyncMock(return_value=True))
    monkeypatch.setattr(nl_assistant, "get_username", lambda update: "wp_bvv")
    monkeypatch.setattr(nl_assistant, "get_user_name", lambda update: "Вова")
    monkeypatch.setattr(nl_assistant, "get_allowed_profile", lambda update: {"wishlist_owner": "vova"})
    monkeypatch.setattr(nl_assistant, "_notify_calendar", AsyncMock())
    monkeypatch.setattr(nl_assistant, "_notify_afisha", AsyncMock())


def purchase_intent():
    return ParsedIntent(IntentKind.ADD_PURCHASE, {
        "title": "кофемашина", "price": 35000, "priority": "high", "link": None,
        "comment": None, "buyer": "current_user",
    })


def test_purchase_has_preview_and_no_mutation_before_confirmation(monkeypatch):
    parser = FakeParser(purchase_intent())
    nl_assistant._parser = parser
    create = Mock(return_value={})
    monkeypatch.setattr(nl_assistant, "create_purchase", create)
    upd, ctx = update(), context()
    assert run(nl_assistant.nl_text_handler(upd, ctx)) == MENU
    create.assert_not_called()
    preview = upd.effective_message.waiting.edit_text.await_args.args[0]
    assert preview.startswith("➕ Добавить покупку")
    assert "Название: Кофемашина" in preview and "Стоимость: 35 000 ₽" in preview
    assert "Приоритет: Высокий" in preview and "Куплю я" in preview
    proposal_id = ctx.user_data["ai_active_proposal_id"]
    cb = update(callback_data=f"ai:c:{proposal_id}")
    assert run(nl_assistant.nl_callback_router(cb, ctx)) == SECTION
    create.assert_called_once()


def test_confirmed_afisha_creation_notifies_partner_exactly_once(monkeypatch):
    parser = FakeParser(ParsedIntent(IntentKind.ADD_AFISHA_EVENT, {
        "title": "Концерт", "place": None, "date_expression": "2026-09-14",
        "time_expression": "19:00", "end_date_expression": None,
        "end_time_expression": None, "link": None,
    }))
    nl_assistant._parser = parser
    item = {"id": "a1", "title": "Концерт", "date": "2026-09-14", "time": "19:00",
            "end_date": "", "end_time": "", "place": "", "link": "", "status": "active"}
    create = Mock(return_value=item)
    notify = AsyncMock()
    monkeypatch.setattr(nl_assistant, "create_afisha_event", create)
    monkeypatch.setattr(nl_assistant, "_notify_afisha", notify)
    upd, ctx = update(), context()

    run(nl_assistant.nl_text_handler(upd, ctx))
    create.assert_not_called()
    proposal_id = ctx.user_data["ai_active_proposal_id"]
    callback = update(callback_data=f"ai:c:{proposal_id}")
    run(nl_assistant.nl_callback_router(callback, ctx))

    create.assert_called_once()
    notify.assert_awaited_once_with(ctx, callback, item)


def test_nl_afisha_delete_requires_confirmation_and_runs_once_without_notification(monkeypatch):
    nl_assistant._parser = FakeParser(ParsedIntent(
        IntentKind.DELETE_AFISHA_EVENT, {"target": "Концерт", "date_expression": "15 сентября"},
    ))
    item = {"id": "a1", "title": "Концерт", "date": "2026-09-15", "time": "19:00", "place": "VK Stadium"}
    monkeypatch.setattr(nl_assistant.storage, "load", lambda: {
        "afisha": [item], "calendars": {"vova": [], "sasha": []}, "event_attachments": [],
    })
    monkeypatch.setattr(nl_assistant, "resolve_entities", lambda *args, **kwargs: [
        nl_assistant.EntityCandidate("a1", "afisha", item),
    ])
    mutate = Mock(return_value=SimpleNamespace(status="deleted", item=item))
    monkeypatch.setattr(nl_assistant, "mutate_existing", mutate)
    ctx, initial = context(), update(text="Удали концерт 15 сентября")

    run(nl_assistant.nl_text_handler(initial, ctx))
    mutate.assert_not_called()
    preview = initial.effective_message.waiting.edit_text.await_args.args[0]
    assert preview.startswith("🗑 Удалить событие?")
    assert "Концерт\n15.09.2026 в 19:00\nVK Stadium" in preview

    proposal_id = ctx.user_data["ai_active_proposal_id"]
    callback = update(callback_data=f"ai:c:{proposal_id}")
    run(nl_assistant.nl_callback_router(callback, ctx))
    run(nl_assistant.nl_callback_router(update(callback_data=f"ai:c:{proposal_id}"), ctx))

    mutate.assert_called_once()
    nl_assistant._notify_afisha.assert_not_awaited()
    assert callback.callback_query.edit_message_text.await_args.args[0] == (
        "✅ Событие удалено\n\nКонцерт\n15.09.2026 19:00"
    )


@pytest.mark.parametrize(("error", "expected"), [
    (IntentParserTimeout("timeout"), "слишком много времени"),
    (IntentParserUnavailable("down"), "Сейчас не получается"),
    (IntentParserInvalidOutput("bad"), "надёжно разобрать"),
])
def test_controlled_parser_failure_replaces_waiting_message(error, expected):
    nl_assistant._parser = FailingParser(error)
    upd = update(text="private command")
    run(nl_assistant.nl_text_handler(upd, context()))
    assert upd.effective_message.reply_text.await_args_list[0].args[0] == "⏳ Разбираю команду…"
    assert expected in upd.effective_message.waiting.edit_text.await_args.args[0]


@pytest.mark.parametrize(("first_text", "first_intent", "follow_text", "expected"), [
    ("Когда ТЕСТ — Эрмитаж?", ParsedIntent(IntentKind.QUERY_CONTEXT, {
        "query_type": "event_date", "destination": None, "transport_type": None,
        "target": "ТЕСТ — Эрмитаж", "date_expression": None, "person": None,
        "semantic_type": None, "follow_up": False,
    }), "А где?", "Дворцовая"),
    ("Когда ТЕСТ — Эрмитаж?", ParsedIntent(IntentKind.QUERY_CONTEXT, {
        "query_type": "event_date", "destination": None, "transport_type": None,
        "target": "ТЕСТ — Эрмитаж", "date_expression": None, "person": None,
        "semantic_type": None, "follow_up": False,
    }), "А документы?", "документ"),
    ("Во сколько поезд в Санкт-Петербург?", ParsedIntent(IntentKind.QUERY_CONTEXT, {
        "query_type": "departure", "destination": "Санкт-Петербург", "transport_type": "train",
        "target": None, "date_expression": None, "person": None,
        "semantic_type": None, "follow_up": False,
    }), "А обратно?", "18:30"),
    ("Во сколько поезд в Санкт-Петербург?", ParsedIntent(IntentKind.QUERY_CONTEXT, {
        "query_type": "departure", "destination": "Санкт-Петербург", "transport_type": "train",
        "target": None, "date_expression": None, "person": None,
        "semantic_type": None, "follow_up": False,
    }), "А билеты?", "билет"),
])
def test_handler_two_turn_production_follow_ups_bypass_provider(
        monkeypatch, tmp_path, first_text, first_intent, follow_text, expected):
    monkeypatch.setattr(nl_assistant, "zoned_now", lambda zone: datetime(2026, 9, 10, 9, tzinfo=ZoneInfo(zone)))
    store = JsonStorage(tmp_path / "data.json")
    data = store.default_data()
    data["afisha"] = [
        {"id": "museum", "title": "ТЕСТ — Эрмитаж", "date": "2026-09-20", "time": "12:00",
         "place": "Дворцовая площадь", "status": "active"},
        {"id": "trip", "title": "Петербург", "date": "2026-09-12", "time": "08:40", "status": "active"},
    ]
    data["event_attachments"] = [
        {"id": "museum-doc", "parent_type": "afisha", "parent_event_id": "museum",
         "semantic_type": "other", "telegram_file_id": "museum-file", "telegram_media_type": "document"},
        {"id": "out", "parent_type": "afisha", "parent_event_id": "trip", "semantic_type": "transport_ticket",
         "transport_type": "train", "origin": "Москва", "destination": "Санкт-Петербург",
         "date": "2026-09-12", "departure_time": "08:40", "arrival_date": "2026-09-12",
         "arrival_time": "12:30", "telegram_file_id": "out-file", "telegram_media_type": "document"},
        {"id": "back", "parent_type": "afisha", "parent_event_id": "trip", "semantic_type": "transport_ticket",
         "transport_type": "train", "origin": "Санкт-Петербург", "destination": "Москва",
         "date": "2026-09-15", "departure_time": "18:30", "arrival_date": "2026-09-15",
         "arrival_time": "22:20", "telegram_file_id": "back-file", "telegram_media_type": "document"},
    ]
    store.save(data)
    monkeypatch.setattr(nl_assistant, "storage", store)
    parser = FakeParser(first_intent)
    nl_assistant._parser = parser
    ctx = context()
    run(nl_assistant.nl_text_handler(update(text=first_text), ctx))
    follow = update(text=follow_text)
    run(nl_assistant.nl_text_handler(follow, ctx))
    # Named event questions are deterministic too; trip setup still uses the
    # provider. In both cases the bounded second turn never calls it.
    assert len(parser.calls) == (1 if first_intent.arguments["query_type"] == "departure" else 0)
    assert expected.casefold() in follow.effective_message.waiting.edit_text.await_args.args[0].casefold()
    if follow_text == "А билеты?":
        assert [call.kwargs["document"] for call in ctx.bot.send_document.await_args_list] == [
            "back-file", "out-file"]
    elif follow_text == "А документы?":
        ctx.bot.send_document.assert_awaited_once_with(chat_id=1, document="museum-file")


def test_context_summary_precedes_delivery_and_reports_one_batch_failure(monkeypatch, tmp_path):
    store = JsonStorage(tmp_path / "data.json")
    data = store.default_data()
    data["afisha"] = [{
        "id": "museum", "title": "Эрмитаж", "date": "2099-09-20",
        "time": "12:00", "status": "active",
    }]
    data["event_attachments"] = [{
        "id": "reservation", "parent_type": "afisha", "parent_event_id": "museum",
        "semantic_type": "reservation", "telegram_file_id": "reservation-file",
        "telegram_media_type": "document",
    }]
    store.save(data)
    monkeypatch.setattr(nl_assistant, "storage", store)
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.QUERY_CONTEXT, {
        "query_type": "event_documents", "destination": None, "transport_type": None,
        "target": "Эрмитаж", "date_expression": None, "person": None,
        "semantic_type": None, "follow_up": False,
    }))
    events = []
    deliver = AsyncMock(side_effect=lambda **kwargs: events.append("files") or
                        AttachmentDeliveryResult(0, 1))
    monkeypatch.setattr(nl_assistant, "deliver_event_attachments", deliver)
    upd, ctx = update(text="Какие документы у Эрмитажа?"), context()
    upd.effective_message.waiting.edit_text.side_effect = lambda *args, **kwargs: events.append("text")

    run(nl_assistant.nl_text_handler(upd, ctx))

    assert events == ["text", "files"]
    deliver.assert_awaited_once()
    assert [call.args[0] for call in upd.effective_message.reply_text.await_args_list].count(
        "Не удалось отправить часть документов.") == 1


def test_typed_event_document_query_bypasses_provider_and_uses_context_query(monkeypatch, tmp_path):
    store = JsonStorage(tmp_path / "data.json")
    data = store.default_data()
    data["afisha"] = [
        {"id": "spb", "title": "ТЕСТ — Поездка в Санкт-Петербург", "date": "2099-09-18",
         "time": "10:00", "status": "active"},
        {"id": "hermitage", "title": "ТЕСТ — Эрмитаж", "date": "2099-09-19",
         "time": "10:00", "status": "active"},
        {"id": "kazan", "title": "ТЕСТ — Поездка в Казань", "date": "2099-09-20",
         "time": "10:00", "status": "active"},
    ]
    data["event_attachments"] = [
        {"id": "spb-ticket", "parent_type": "afisha", "parent_event_id": "spb",
         "semantic_type": "transport_ticket", "telegram_file_id": "spb-ticket-file",
         "telegram_media_type": "document"},
        {"id": "spb-insurance", "parent_type": "afisha", "parent_event_id": "spb",
         "semantic_type": "insurance", "telegram_file_id": "spb-insurance-file",
         "telegram_media_type": "document"},
        {"id": "hermitage-reservation", "parent_type": "afisha", "parent_event_id": "hermitage",
         "semantic_type": "reservation", "telegram_file_id": "hermitage-reservation-file",
         "telegram_media_type": "document"},
        {"id": "kazan-ticket", "parent_type": "afisha", "parent_event_id": "kazan",
         "semantic_type": "transport_ticket", "telegram_file_id": "kazan-ticket-file",
         "telegram_media_type": "document"},
    ]
    store.save(data)
    monkeypatch.setattr(nl_assistant, "storage", store)
    parser = FakeParser(ParsedIntent(IntentKind.NO_ACTION, {}))
    nl_assistant._parser = parser
    upd = update(text="События с бронью")

    assert run(nl_assistant.nl_text_handler(upd, context())) == MENU

    assert parser.calls == []
    response = upd.effective_message.waiting.edit_text.await_args.args[0]
    assert "ТЕСТ — Эрмитаж" in response
    assert "ТЕСТ — Поездка в Санкт-Петербург" not in response
    assert "ТЕСТ — Поездка в Казань" not in response


@pytest.mark.parametrize(("text", "events"), [
    ("Когда Новый год?", []),
    ("Где ресторан Пушкин?", []),
    ("Когда концерт?", [
        {"id": "one", "title": "Концерт", "date": "2026-09-20", "time": "12:00", "status": "active"},
        {"id": "two", "title": "Концерт", "date": "2026-09-21", "time": "12:00", "status": "active"},
    ]),
])
def test_unmatched_or_ambiguous_named_questions_call_provider(monkeypatch, tmp_path, text, events):
    store = JsonStorage(tmp_path / "data.json")
    data = store.default_data()
    data["afisha"] = events
    store.save(data)
    monkeypatch.setattr(nl_assistant, "storage", store)
    parser = FakeParser(ParsedIntent(IntentKind.NO_ACTION, {}))
    nl_assistant._parser = parser
    run(nl_assistant.nl_text_handler(update(text=text), context()))
    assert [call[0] for call in parser.calls] == [text]


def _calendar_delete_data(*events_by_owner):
    data = JsonStorage.__new__(JsonStorage).default_data()
    for owner, event_id, title in events_by_owner:
        data["calendars"][owner].append({
            "id": event_id, "owner": owner, "title": title,
            "date": "2099-09-20", "start_time": "12:00", "end_time": "",
            "comment": "", "source": "manual", "source_id": "", "notified_24h": False,
        })
    return data


@pytest.mark.parametrize("stored_title", ["Купить сувениры", "ТЕСТ — Купить сувениры"])
def test_unique_calendar_delete_bypasses_provider_and_stays_pending(
        monkeypatch, tmp_path, stored_title):
    store = JsonStorage(tmp_path / "data.json")
    store.save(_calendar_delete_data(("vova", "event-1", stored_title)))
    monkeypatch.setattr(nl_assistant, "storage", store)
    parser = FakeParser(ParsedIntent(IntentKind.NO_ACTION, {}))
    nl_assistant._parser = parser
    before = store.load()
    upd, ctx = update(text="Удали Купить сувениры"), context()

    assert run(nl_assistant.nl_text_handler(upd, ctx)) == MENU

    assert parser.calls == []
    proposal = nl_assistant.active_proposal(
        ctx.user_data, actor_key="wp_bvv", now=nl_assistant.zoned_now(nl_assistant.BOT_TIMEZONE))
    assert proposal.intent is IntentKind.DELETE_CALENDAR_EVENT
    assert proposal.arguments["target"] == "Купить сувениры"
    assert proposal.arguments["_id"] == "event-1"
    assert upd.effective_message.waiting.edit_text.await_args.args[0].startswith("🗑 Удалить событие?")
    assert store.load() == before


@pytest.mark.parametrize("events", [
    (),
    (("vova", "event-1", "ТЕСТ — Купить сувениры"),
     ("vova", "event-2", "ДРУГОЙ — Купить сувениры")),
    (("sasha", "event-1", "Купить сувениры"),),
])
def test_calendar_delete_falls_through_without_one_actor_owned_match(monkeypatch, tmp_path, events):
    store = JsonStorage(tmp_path / "data.json")
    store.save(_calendar_delete_data(*events))
    monkeypatch.setattr(nl_assistant, "storage", store)
    parser = FakeParser(ParsedIntent(IntentKind.NO_ACTION, {}))
    nl_assistant._parser = parser

    run(nl_assistant.nl_text_handler(update(text="Удали Купить сувениры"), context()))

    assert [call[0] for call in parser.calls] == ["Удали Купить сувениры"]


def test_no_action_replaces_waiting_message_with_capture_proposal():
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.NO_ACTION, {}))
    upd = update(text="привет")
    run(nl_assistant.nl_text_handler(upd, context()))
    edit = upd.effective_message.waiting.edit_text
    edit.assert_awaited_once()
    assert "🧠 Похоже, это заметка" in edit.await_args.args[0]
    assert "📝 привет" in edit.await_args.args[0]
    assert edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.startswith(
        "cap:confirm:")


def test_attachment_command_caption_calls_parser_once_and_routes_once(monkeypatch):
    parser = FakeParser(ParsedIntent(IntentKind.ATTACH_EVENT_FILE, {
        "target": "Поездка", "semantic_type": "voucher", "transport_type": None,
        "origin": None, "destination": None, "date_expression": None, "person": None,
    }))
    nl_assistant._parser = parser
    begin = AsyncMock(return_value=SECTION)
    monkeypatch.setattr(nl_assistant, "begin_intent_attachment", begin)
    upd = file_update(caption="прикрепи ваучер к поездке")
    assert run(nl_assistant.nl_text_handler(upd, context())) == SECTION
    assert len(parser.calls) == 1
    begin.assert_awaited_once()


def test_attachment_command_without_file_calls_parser_once(monkeypatch):
    parser = FakeParser(ParsedIntent(IntentKind.ATTACH_EVENT_FILE, {
        "target": "Поездка", "semantic_type": "transport_ticket", "transport_type": None,
        "origin": None, "destination": "Воронеж", "date_expression": None, "person": None,
    }))
    nl_assistant._parser = parser
    begin = AsyncMock(return_value=SECTION); monkeypatch.setattr(nl_assistant, "begin_intent_attachment", begin)
    assert run(nl_assistant.nl_text_handler(update(text="прикрепи билеты к поездке"), context())) == SECTION
    assert len(parser.calls) == 1
    begin.assert_awaited_once()


def test_command_looking_caption_non_attachment_falls_back_without_second_call(monkeypatch):
    parser = FakeParser(ParsedIntent(IntentKind.NO_ACTION, {})); nl_assistant._parser = parser
    orphan = AsyncMock(return_value=SECTION); monkeypatch.setattr(nl_assistant, "orphan_attachment_handler", orphan)
    upd = file_update(caption="прикрепи это")
    assert run(nl_assistant.nl_text_handler(upd, context())) == SECTION
    assert len(parser.calls) == 1
    orphan.assert_awaited_once()


def test_no_action_capture_edit_failure_uses_existing_reply_fallback():
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.NO_ACTION, {}))
    upd = update(text="Почему небо голубое?")
    upd.effective_message.waiting.edit_text.side_effect = RuntimeError("telegram unavailable")

    run(nl_assistant.nl_text_handler(upd, context()))

    assert len(nl_assistant._parser.calls) == 1
    assert upd.effective_message.reply_text.await_count == 2
    assert "🧠 Похоже, это заметка" in upd.effective_message.reply_text.await_args.args[0]


@pytest.mark.parametrize("kind", [
    IntentKind.ADD_PURCHASE, IntentKind.UPDATE_PURCHASE,
    IntentKind.ADD_PERSONAL_CALENDAR_EVENT, IntentKind.UPDATE_CALENDAR_EVENT,
    IntentKind.ADD_AFISHA_EVENT, IntentKind.UPDATE_AFISHA_EVENT,
])
def test_storage_visible_nl_titles_uppercase_first_letter_only(kind):
    args = {"title": "iphone 16 Pro", "target": "старый iPhone", "comment": "не ТРОГАТЬ"}
    prepared, _ = nl_assistant._prepare(kind, args, nl_assistant.zoned_now("Europe/Moscow"))
    assert prepared["title"] == "Iphone 16 Pro"
    assert prepared["target"] == "старый iPhone"
    assert prepared["comment"] == "не ТРОГАТЬ"


def test_title_normalization_preserves_acronym_and_internal_capitalization():
    assert nl_assistant.normalize_entity_title("VK Stadium") == "VK Stadium"
    assert nl_assistant.normalize_entity_title("кофемолка") == "Кофемолка"
    assert nl_assistant.normalize_entity_title("Кофемолка") == "Кофемолка"


def test_cancel_and_double_confirm_are_idempotent(monkeypatch):
    nl_assistant._parser = FakeParser(purchase_intent())
    create = Mock(return_value={})
    monkeypatch.setattr(nl_assistant, "create_purchase", create)
    ctx = context()
    run(nl_assistant.nl_text_handler(update(), ctx))
    proposal_id = ctx.user_data["ai_active_proposal_id"]
    assert run(nl_assistant.nl_callback_router(update(callback_data=f"ai:x:{proposal_id}"), ctx)) == MENU
    create.assert_not_called()
    run(nl_assistant.nl_text_handler(update(), ctx))
    proposal_id = ctx.user_data["ai_active_proposal_id"]
    run(nl_assistant.nl_callback_router(update(callback_data=f"ai:c:{proposal_id}"), ctx))
    run(nl_assistant.nl_callback_router(update(callback_data=f"ai:c:{proposal_id}"), ctx))
    create.assert_called_once()


def test_calendar_clarification_continues_same_proposal(monkeypatch):
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.ADD_PERSONAL_CALENDAR_EVENT, {
        "title": "Стоматолог", "date_expression": None, "time_expression": "18:30",
        "end_time_expression": None, "comment": None, "owner": "current_user",
    }))
    create = Mock(return_value={"title": "Стоматолог", "owner": "vova", "date": "2026-08-10", "start_time": "18:30", "end_time": "", "comment": ""})
    monkeypatch.setattr(nl_assistant, "create_personal_calendar_event", create)
    ctx, first = context(), update()
    assert run(nl_assistant.nl_text_handler(first, ctx)) == AI_CLARIFYING
    proposal_id = ctx.user_data["ai_active_proposal_id"]
    assert first.effective_message.waiting.edit_text.await_args.args[0] == "На какую дату поставить событие?"
    assert first.effective_message.waiting.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "❌ Отменить"
    answer = update(text="завтра")
    assert run(nl_assistant.nl_clarification_handler(answer, ctx)) == MENU
    assert ctx.user_data["ai_active_proposal_id"] == proposal_id
    tomorrow = (nl_assistant.zoned_now(nl_assistant.BOT_TIMEZONE) + timedelta(days=1)).strftime("%d.%m.%Y")
    assert tomorrow in answer.effective_message.reply_text.await_args.args[0]
    run(nl_assistant.nl_callback_router(update(callback_data=f"ai:c:{proposal_id}"), ctx))
    create.assert_called_once()


def test_afisha_confirmation_uses_domain_action(monkeypatch):
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.ADD_AFISHA_EVENT, {
        "title": "Щелкунчик", "place": "Большой театр", "date_expression": "20 декабря",
        "time_expression": "19:00", "end_date_expression": None, "end_time_expression": None, "link": None,
    }))
    item = {"title": "Щелкунчик", "place": "Большой театр", "date": "2026-12-20", "time": "19:00", "status": "active", "end_date": "", "end_time": "", "link": ""}
    create = Mock(return_value=item)
    monkeypatch.setattr(nl_assistant, "create_afisha_event", create)
    ctx = context()
    run(nl_assistant.nl_text_handler(update(), ctx))
    create.assert_not_called()
    proposal_id = ctx.user_data["ai_active_proposal_id"]
    run(nl_assistant.nl_callback_router(update(callback_data=f"ai:c:{proposal_id}"), ctx))
    create.assert_called_once()


def test_movie_intent_immediately_hands_raw_query_to_existing_flow(monkeypatch):
    parser = FakeParser(ParsedIntent(IntentKind.ADD_MOVIE_OR_TV, {"query": "ничего хорошего в отеле"}))
    nl_assistant._parser = parser
    begin = AsyncMock(return_value=SELECTING_FILM_METADATA)
    monkeypatch.setattr(nl_assistant, "begin_film_search", begin)
    ctx, upd = context(), update(text="добавь фильм ничего хорошего в отеле")

    assert run(nl_assistant.nl_text_handler(upd, ctx)) == SELECTING_FILM_METADATA

    assert len(parser.calls) == 1
    begin.assert_awaited_once_with(upd, ctx, "ничего хорошего в отеле")
    assert "ai_active_proposal_id" not in ctx.user_data
    upd.effective_message.waiting.delete.assert_awaited_once_with()
    upd.effective_message.waiting.edit_text.assert_not_awaited()


def test_movie_intent_rejects_empty_query_without_starting_search(monkeypatch):
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.ADD_MOVIE_OR_TV, {"query": "  "}))
    begin = AsyncMock()
    monkeypatch.setattr(nl_assistant, "begin_film_search", begin)
    upd = update(text="добавь фильм")

    assert run(nl_assistant.nl_text_handler(upd, context())) == MENU

    begin.assert_not_awaited()
    assert "надёжно разобрать" in upd.effective_message.waiting.edit_text.await_args.args[0]


@pytest.mark.parametrize("kind", [IntentKind.NO_ACTION, IntentKind.UNSUPPORTED])
def test_non_action_intents_never_mutate(monkeypatch, kind):
    arguments = {} if kind is IntentKind.NO_ACTION else {"category": "conversation"}
    nl_assistant._parser = FakeParser(ParsedIntent(kind, arguments))
    create = Mock()
    monkeypatch.setattr(nl_assistant, "create_purchase", create)
    assert run(nl_assistant.nl_text_handler(update(), context())) == MENU
    create.assert_not_called()


@pytest.mark.parametrize(("intent", "expected_state"), [
    (purchase_intent(), ADDING_PURCHASE_TITLE),
    (ParsedIntent(IntentKind.ADD_PERSONAL_CALENDAR_EVENT, {"title": "X", "date_expression": "завтра", "time_expression": "18:00", "end_time_expression": None, "comment": None, "owner": "current_user"}), ADDING_CALENDAR_EVENT_TITLE),
    (ParsedIntent(IntentKind.ADD_AFISHA_EVENT, {"title": "X", "place": None, "date_expression": "завтра", "time_expression": "18:00", "end_date_expression": None, "end_time_expression": None, "link": None}), ADDING_EVENT_TITLE),
])
def test_edit_hands_off_to_native_form(intent, expected_state):
    nl_assistant._parser = FakeParser(intent)
    ctx = context()
    run(nl_assistant.nl_text_handler(update(), ctx))
    proposal_id = ctx.user_data["ai_active_proposal_id"]
    state = run(nl_assistant.nl_callback_router(update(callback_data=f"ai:e:{proposal_id}"), ctx))
    assert state == expected_state


def test_proposal_copy_hides_empty_fields_and_humanizes_changes():
    now = nl_assistant.zoned_now(nl_assistant.BOT_TIMEZONE)
    purchase = nl_assistant.create_proposal({}, intent=IntentKind.ADD_PURCHASE, arguments={
        "title": "чайник", "price": None, "priority": "low", "buyer": "", "link": None, "comment": None,
    }, actor_key="vova", now=now, ttl_seconds=60)
    text = nl_assistant._preview(purchase)
    assert text.startswith("➕ Добавить покупку")
    assert "Стоимость" not in text and "None" not in text and "null" not in text
    assert "Приоритет: Низкий" in text and "Пока ничего не добавлено" in text

    update_proposal = SimpleNamespace(intent=IntentKind.UPDATE_PURCHASE, arguments={
        "_selected": {"title": "Чайник", "priority": "medium", "price": 1000},
        "_changes": {"priority": "high", "price": 2500},
    })
    changed = nl_assistant._preview(update_proposal)
    assert "Приоритет: средний → высокий" in changed
    assert "Стоимость: 1 000 ₽ → 2 500 ₽" in changed
    assert "Пока ничего не изменено" in changed


def test_delete_preview_names_target_and_is_explicitly_pending():
    proposal = SimpleNamespace(intent=IntentKind.DELETE_CALENDAR_EVENT, arguments={
        "_selected": {"title": "Стоматолог", "date": "2026-08-12", "start_time": "18:00"}, "_changes": {},
    })
    text = nl_assistant._preview(proposal)
    assert text.startswith("🗑 Удалить")
    assert "Стоматолог" in text and "12.08.2026 в 18:00" in text
    assert "Пока ничего не удалено" in text


@pytest.mark.parametrize("kind", [IntentKind.DELETE_CALENDAR_EVENT, IntentKind.DELETE_AFISHA_EVENT])
def test_event_delete_preview_warns_only_when_attachments_exist(kind):
    base = {"_selected": {"title": "Поездка", "date": "2026-08-12"}, "_changes": {}}
    without = nl_assistant._preview(SimpleNamespace(intent=kind, arguments=base))
    with_files = nl_assistant._preview(SimpleNamespace(intent=kind, arguments={**base, "_attachment_count": 2}))
    assert "К событию прикреплено" not in without
    assert "К событию прикреплено 2 документов" in with_files
    assert "они тоже исчезнут из бота" in with_files


@pytest.mark.parametrize(("kind", "bucket", "parent_type"), [
    (IntentKind.DELETE_CALENDAR_EVENT, "vova", "calendar"),
    (IntentKind.DELETE_AFISHA_EVENT, "afisha", "afisha"),
])
def test_event_delete_candidate_selection_counts_source_attachments(monkeypatch, kind, bucket, parent_type):
    item = {"id": "event1", "title": "Поездка", "date": "2026-08-12"}
    data = {"afisha": [item] if parent_type == "afisha" else [],
            "calendars": {"vova": [item] if parent_type == "calendar" else [], "sasha": []},
            "event_attachments": [{"id": "att1", "parent_type": parent_type, "parent_event_id": "event1"}]}
    monkeypatch.setattr(nl_assistant, "storage", SimpleNamespace(load=lambda: data))
    proposal = SimpleNamespace(intent=kind, arguments={"target": "Поездка"})
    nl_assistant._select_candidate(proposal, nl_assistant.EntityCandidate("event1", bucket, item), "Вова")
    assert proposal.arguments["_attachment_count"] == 1


def test_calendar_projection_selection_becomes_canonical_afisha_delete(monkeypatch):
    item = {"id": "a1", "title": "Концерт", "date": "2026-08-15", "time": "19:00"}
    monkeypatch.setattr(nl_assistant, "storage", SimpleNamespace(load=lambda: {
        "afisha": [item], "calendars": {"vova": [], "sasha": []}, "event_attachments": [],
    }))
    proposal = SimpleNamespace(intent=IntentKind.DELETE_CALENDAR_EVENT, arguments={"target": "Концерт"})
    nl_assistant._select_candidate(proposal, nl_assistant.EntityCandidate("a1", "afisha", item), "Вова")
    assert proposal.intent is IntentKind.DELETE_AFISHA_EVENT
    assert proposal.arguments["_bucket"] == "afisha"
    assert proposal.arguments["_id"] == "a1"


def test_waiting_edit_failure_falls_back_to_single_reply():
    nl_assistant._parser = FakeParser(purchase_intent())
    upd = update()
    upd.effective_message.waiting.edit_text.side_effect = RuntimeError("telegram edit failed")
    run(nl_assistant.nl_text_handler(upd, context()))
    assert upd.effective_message.reply_text.await_count == 2
    assert upd.effective_message.reply_text.await_args_list[-1].args[0].startswith("➕ Добавить покупку")


def test_clarification_prompts_never_expose_internal_names():
    prompts = [nl_assistant._clarification_prompt(field) for field in ("date", "time", "title", "price", "target", "place")]
    assert all(field not in prompt for field, prompt in zip(("date", "time", "title", "price", "target", "place"), prompts))
    assert prompts == [
        "На какую дату поставить событие?", "Во сколько начнётся событие?", "Как назвать?",
        "Сколько стоит покупка?", "Какую запись нужно изменить?", "Где пройдёт событие?",
    ]


def test_multiple_entity_candidates_are_readable_and_keep_ids_hidden(monkeypatch):
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.DELETE_CALENDAR_EVENT, {"target": "Стоматолог"}))
    candidates = [
        nl_assistant.EntityCandidate("secret-1", "vova", {"title": "Стоматолог", "date": "2026-08-12", "start_time": "18:00"}),
        nl_assistant.EntityCandidate("secret-2", "vova", {"title": "Стоматолог", "date": "2026-08-19", "start_time": "09:30"}),
    ]
    monkeypatch.setattr(nl_assistant, "resolve_entities", lambda *args, **kwargs: candidates)
    monkeypatch.setattr(nl_assistant.storage, "load", lambda: {})
    upd = update(); run(nl_assistant.nl_text_handler(upd, context()))
    text = upd.effective_message.waiting.edit_text.await_args.args[0]
    markup = upd.effective_message.waiting.edit_text.await_args.kwargs["reply_markup"]
    assert "несколько похожих записей" in text
    assert "12.08.2026, 18:00" in text and "19.08.2026, 09:30" in text
    assert "secret-" not in text
    assert markup.inline_keyboard[0][0].text.startswith("1. Стоматолог")
    assert markup.inline_keyboard[-1][0].text == "❌ Отменить"


def test_no_candidate_has_clear_manual_recovery(monkeypatch):
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.DELETE_PURCHASE, {"target": "Телескоп"}))
    monkeypatch.setattr(nl_assistant, "resolve_entities", lambda *args, **kwargs: [])
    monkeypatch.setattr(nl_assistant.storage, "load", lambda: {})
    upd = update(); run(nl_assistant.nl_text_handler(upd, context()))
    assert upd.effective_message.waiting.edit_text.await_args.args[0] == "Не нашёл такую запись. Проверь название или открой нужный раздел вручную."


def test_phase6_list_and_empty_state_replace_waiting(monkeypatch):
    args = {"status": "planned", "priority": "any", "buyer": "any", "operation": "list"}
    nl_assistant._parser = FakeParser(ParsedIntent(IntentKind.QUERY_PURCHASES, args))
    monkeypatch.setattr(nl_assistant.storage, "load", lambda: {})
    monkeypatch.setattr(nl_assistant, "query_purchases", lambda *a, **kw: SimpleNamespace(
        items=[{"title": "Кофе", "price": 1200}], total=1, amount=1200, missing_prices=0))
    upd = update(); run(nl_assistant.nl_text_handler(upd, context()))
    text = upd.effective_message.waiting.edit_text.await_args.args[0]
    assert text.startswith("🛍 Покупки") and "Кофе — 1 200 ₽" in text and "Показано 1 из 1" in text

    monkeypatch.setattr(nl_assistant, "query_purchases", lambda *a, **kw: SimpleNamespace(items=[], total=0, amount=0, missing_prices=0))
    upd = update(); run(nl_assistant.nl_text_handler(upd, context()))
    assert upd.effective_message.waiting.edit_text.await_args.args[0] == "Подходящих покупок пока нет."
