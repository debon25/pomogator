import json
import tempfile
import unittest
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

from pomogator.bot import Bot, REVIEW
from pomogator.bridge import Bridge
from pomogator.transport import ReleaseMailbox, ServiceError
from pomogator.vault import INBOX_FOLDER, INBOX_INDEX, MINSK
from pomogator.windows_config import dpapi, store_config


class MemoryMailbox:
    def __init__(self):
        self.pending = {}
        self.offline = False
        self.fail_delete = False

    def enqueue(self, event):
        if self.offline:
            raise ServiceError("GitHub", "save")
        self.pending.setdefault(event["id"], event)

    def events(self):
        return list(self.pending.items())

    def remove(self, asset):
        if self.fail_delete:
            raise ServiceError("GitHub", "delete")
        self.pending.pop(asset, None)


class PomogatorTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.vault = self.root / "Vault"
        (self.vault / ".obsidian").mkdir(parents=True)
        self.telegram = Mock(owner=42)
        self.mailbox = MemoryMailbox()
        self.bot = Bot(self.telegram, self.mailbox, 99)
        self.bridge = self.new_bridge()
        self.friday = datetime(2026, 12, 11, 12, tzinfo=MINSK)

    def new_bridge(self):
        return Bridge(self.telegram, self.mailbox,
                      {"vault": self.vault, "task_paths": ["Задачи.md"]}, self.root / "state.sqlite3")

    def message(self, body, message_id=1, sender=42):
        return {"update_id": message_id, "message": {
            "from": {"id": sender}, "chat": {"id": sender, "type": "private"},
            "message_id": message_id, "date": int(self.friday.timestamp()), "text": body,
        }}

    def callback(self, action, callback_id="1"):
        return {"update_id": 204, "callback_query": {"id": callback_id, "from": {"id": 42},
                "message": {"chat": {"id": 42, "type": "private"}}, "data": action}}

    def test_receive_and_retry_after_local_write_and_manual_move(self):
        text = "Мысль без структуры\r\n```\n  https://example.org/путь  "
        update = self.message(text)
        update["message"]["entities"] = [{"type": "text_link", "url": "https://example.org/hidden"}]
        self.bot.handle(self.message("Чужой чат", sender=99))
        self.bot.handle(update)
        self.bot.handle(update)
        self.assertEqual(len(self.mailbox.pending), 1)
        self.assertEqual(self.telegram.call.call_args.args[0], "setMessageReaction")
        self.mailbox.fail_delete = True
        with self.assertRaises(ServiceError):
            self.bridge.sync(self.friday)
        [note] = (self.vault / INBOX_FOLDER).glob("*.md")
        contents = note.read_bytes().decode()
        self.assertIn(text, contents)
        self.assertIn("2026-12-11T12:00:00+03:00", contents)
        self.assertIn("https://example.org/hidden", contents)
        self.assertIn("path:", (self.vault / INBOX_INDEX).read_text(encoding="utf-8"))
        moved = self.vault / "Разобрано.md"
        note.rename(moved)
        (self.vault / "Задачи.md").touch()
        self.mailbox.fail_delete = False
        self.new_bridge().sync(self.friday)
        self.assertFalse(note.exists())
        self.assertTrue(moved.exists())
        self.assertFalse(self.mailbox.pending)

    def test_no_ack_when_durable_write_failed(self):
        self.mailbox.offline = True
        with self.assertRaises(ServiceError):
            self.bot.handle(self.message("Нужно сохранить"))
        self.telegram.call.assert_not_called()

    def test_friday_review_uses_active_ideas_and_keeps_old_overdue(self):
        (self.vault / "Новые идеи.md").write_text(
            "- [[Идеи подробно#Новая идея|Подробнее]]\n", encoding="utf-8")
        (self.vault / "На потом.md").write_text("- [[Идеи подробно#Позже]]\n", encoding="utf-8")
        (self.vault / "Идеи подробно.md").write_text(
            "## Новая идея\n- **Статус:** Новые идеи\n- **Суть:** Описать сценарий. Служебные детали.\n"
            "## Позже\n- **Суть идеи:** Разобрать ссылки.\n"
            "## Подидея без ссылки\n- **Что осталось:** Проверить таймер.\n", encoding="utf-8")
        (self.vault / "Задачи.md").write_text(
            "- [ ] Старая просрочка 📅 2026-12-03\n- [x] Закрытая 📅 2026-12-01\n"
            "```markdown\n- [ ] Образец из кода\n```\n", encoding="utf-8")
        self.bot.handle(self.message(REVIEW, message_id=5))
        self.bridge.sync(self.friday)
        self.new_bridge().sync(self.friday)
        self.telegram.send.assert_called_once()
        body, buttons = self.telegram.send.call_args.args
        for expected in ("07.12–11.12", "Старая просрочка", "Новая идея", "с прошлой недели",
                         "Позже", "Разобрать ссылки.", "Подидея без ссылки", "Проверить таймер.", "Описать сценарий."):
            self.assertIn(expected, body)
        for excluded in ("Закрытая", "Образец из кода", "Служебные детали", "Идеи подробно.md"):
            self.assertNotIn(excluded, body)
        self.bot.handle(self.callback(buttons["inline_keyboard"][0][0]["callback_data"]))
        self.bot.handle(self.message(REVIEW, message_id=6))
        self.bridge.sync(self.friday)
        self.assertNotIn("Старая просрочка", self.telegram.send.call_args.args[0])

    def test_manual_review_shows_all_ideas_without_weekly_cap(self):
        (self.vault / "Задачи.md").touch()
        (self.vault / "Идеи подробно.md").write_text("\n".join(
            f"## Идея {number:02}\n- **Суть:** Содержание {number:02}." for number in range(23)
        ), encoding="utf-8")
        self.bot.handle(self.message(REVIEW, message_id=5))
        self.bridge.sync(self.friday)
        pages = [call.args[0] for call in self.telegram.send.call_args_list]
        self.assertEqual(len(pages), 3)
        self.assertIn("23. Идея 22", pages[-1])
        self.assertTrue(all(call.args[1] is None for call in self.telegram.send.call_args_list))

    def test_sunday_uses_local_switch_and_does_not_repeat(self):
        (self.vault / "Задачи.md").write_text("- [ ] Дело 📅 2026-12-10\n", encoding="utf-8")
        self.bot.handle(self.callback("weekly_off", "off"))
        early = datetime(2026, 12, 13, 18, 59, tzinfo=MINSK)
        self.bridge.sync(early)
        self.bridge.sync(early.replace(hour=19))
        self.telegram.send.assert_not_called()
        self.bot.handle(self.callback("weekly_on", "on"))
        self.bridge.sync(early.replace(hour=19))
        self.new_bridge().sync(early.replace(hour=20))
        self.new_bridge().sync(datetime(2026, 12, 20, 19, tzinfo=MINSK))
        self.telegram.send.assert_called_once()

    def test_repeated_moves_are_counted_in_calendar_week(self):
        note = self.vault / "Задачи.md"
        for day, due in ((7, 11), (8, 12), (9, 13)):
            note.write_text(f"- [ ] Сделать 📅 2026-12-{due} next:: Открыть черновик\n", encoding="utf-8")
            self.bridge.sync(self.friday.replace(day=day))
        self.bot.handle(self.message(REVIEW))
        self.bridge.sync(self.friday)
        self.assertIn("Переносов срока на этой неделе: 2", self.telegram.send.call_args.args[0])


class ReleaseTest(unittest.TestCase):
    def test_setup_explains_telegram_404_without_returning_the_key(self):
        token = "123:synthetic_token"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / ".obsidian").mkdir()
            config = path / "settings.json"
            with patch("pomogator.windows_config.Telegram") as telegram:
                telegram.return_value.call.side_effect = ServiceError("Telegram", "getMe", 404)
                with self.assertRaisesRegex(ValueError, "Telegram отклонил токен") as error:
                    store_config(config, path, 42, "owner/private", [], token, "synthetic_gh")
                self.assertNotIn(token, str(error.exception))
            self.assertFalse(config.exists())

    @unittest.skipUnless(os.name == "nt", "DPAPI requires Windows")
    def test_windows_protects_local_credentials(self):
        plain = b"test-only secret"
        protected = dpapi(plain, protect=True)
        self.assertNotIn(plain, protected)
        self.assertEqual(dpapi(protected, protect=False), plain)

    def test_release_receives_only_ciphertext_and_can_restore_it(self):
        key = Fernet.generate_key()
        mailbox = ReleaseMailbox("owner/private", "inbox", "fake-token", key)
        event = {"id": "a" * 64, "text": "Конфиденциальная мысль"}
        with patch.object(mailbox, "_api") as api, patch("pomogator.transport.request") as send:
            api.side_effect = [Mock(**{"json.return_value": {"private": True}}),
                               Mock(**{"json.return_value": {"id": 5}})]
            mailbox.enqueue(event)
            blob = send.call_args.kwargs["data"]
            self.assertNotIn(event["text"].encode(), blob)
            self.assertEqual(json.loads(Fernet(key).decrypt(blob)), event)
            api.side_effect = [Mock(content=blob)]
            self.assertEqual(mailbox.read({"name": f"event-{event['id']}.bin", "id": 1}), event)


if __name__ == "__main__":
    unittest.main()
