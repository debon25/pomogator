import logging
import re
import time

from .transport import ServiceError, event_id

INBOX = "📥 Инбокс"
REVIEW = "📋 Обзор сейчас"
SETTINGS = "⚙️ Настройки"
MENU = {
    "keyboard": [[{"text": INBOX}, {"text": REVIEW}], [{"text": SETTINGS}]],
    "resize_keyboard": True,
    "is_persistent": True,
    "input_field_placeholder": "Мысль, идея или ссылка…",
}
SETTINGS_MENU = {"inline_keyboard": [[
    {"text": "🔔 Включить", "callback_data": "weekly_on"},
    {"text": "🔕 Выключить", "callback_data": "weekly_off"},
]]}
LOG = logging.getLogger(__name__)


class Bot:
    def __init__(self, telegram, mailbox, bot_id):
        self.telegram = telegram
        self.mailbox = mailbox
        self.bot_id = bot_id

    def enqueue(self, kind, identifier, update_id, timestamp, **fields):
        self.mailbox.enqueue({
            "id": event_id(self.bot_id, kind, identifier),
            "kind": kind,
            "order": update_id,
            "timestamp": timestamp,
            **fields,
        })

    def handle(self, update):
        update_id = update["update_id"]
        callback = update.get("callback_query")
        if callback:
            self.handle_callback(callback, update_id)
            return
        message = update.get("message", {})
        if (message.get("chat", {}).get("type") != "private"
                or message.get("from", {}).get("id") != self.telegram.owner
                or message["chat"]["id"] != self.telegram.owner):
            return
        body = message.get("text")
        if not body:
            self.telegram.send("📎 Пока сохраняю текст и ссылки. Пришли нужное обычным сообщением.")
            return
        command = body.split(maxsplit=1)[0].split("@", 1)[0] if body.startswith("/") else body
        match command:
            case "/start" | "/menu" | "/help":
                self.telegram.send(
                    "<b>Помогатор</b>\n\n"
                    "Пиши сюда мысли, идеи и ссылки. 👍 на сообщении означает, что оно сохранено.\n\n"
                    "Windows перенесёт записи в «Инбокс Telegram» в Obsidian. "
                    "Чтобы посмотреть задачи, нажми «📋 Обзор сейчас».", MENU, html=True)
            case x if x == INBOX:
                self.telegram.send("📥 <b>Инбокс Telegram</b>\n\n"
                                   "Открой одноимённую заметку в Obsidian. "
                                   "Новые записи появляются после синхронизации Windows.", MENU, html=True)
            case x if x == REVIEW:
                self.enqueue("review", message["message_id"], update_id, message["date"])
                self.ack(message["message_id"])
            case x if x == SETTINGS:
                self.telegram.send("⚙️ <b>Недельный обзор</b>\n\n"
                                   "Воскресенье, 19:00 по Минску. При выключенном ПК обзор "
                                   "придёт после включения в тот же вечер. Пустую сводку пропускаю. "
                                   "Кнопка «Обзор сейчас» доступна в любом режиме.", SETTINGS_MENU, html=True)
            case _:
                self.enqueue("capture", message["message_id"], update_id, message["date"],
                             text=body, message_id=message["message_id"],
                             entities=message.get("entities", []))
                self.ack(message["message_id"])

    def ack(self, message_id):
        try:
            self.telegram.call("setMessageReaction", chat_id=self.telegram.owner,
                               message_id=message_id, reaction=[{"type": "emoji", "emoji": "👍"}])
        except ServiceError:
            LOG.warning("Сохранено, реакцию Telegram поставить не удалось.")

    def handle_callback(self, callback, update_id):
        chat = callback.get("message", {}).get("chat", {})
        if (callback.get("from", {}).get("id") != self.telegram.owner
                or chat.get("type") != "private" or chat.get("id") != self.telegram.owner):
            return
        kind = callback.get("data")
        if isinstance(kind, str) and (kind in ("weekly_on", "weekly_off")
                                     or re.fullmatch(r"hide:[a-f0-9]{32}:[a-f0-9]{12}", kind)):
            # callback_query has no timestamp. The original settings message can be old.
            self.enqueue(kind, callback["id"], update_id, None)
            try:
                self.telegram.call("answerCallbackQuery", callback_query_id=callback["id"],
                                   text="Сохранено. Настройка применится после синхронизации Windows.")
            except ServiceError:
                LOG.warning("Настройка сохранена, ответ на кнопку недоступен.")

    def run(self, minutes):
        offset = None
        stop_at = time.monotonic() + 60 * minutes if minutes else float("inf")
        while time.monotonic() < stop_at:
            try:
                options = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
                if offset is not None:
                    options["offset"] = offset
                updates = self.telegram.call("getUpdates", request_timeout=40, **options)
                for update in updates:
                    self.handle(update)
                    # A queued message is acknowledged only after the remote write.
                    offset = update["update_id"] + 1
            except (ServiceError, ValueError) as error:
                LOG.warning("Повтор приёма через 10 секунд: %s", error)
                time.sleep(10)
