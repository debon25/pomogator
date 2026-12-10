import hashlib
import logging
import re
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, time as wall_time
from html import escape

from .transport import ServiceError
from .vault import MINSK, Vault, monday

LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS applied (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_state (
    id TEXT PRIMARY KEY, due TEXT, revision TEXT NOT NULL, changed TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS moves (id TEXT NOT NULL, day TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS moves_by_id_day ON moves(id, day);
CREATE TABLE IF NOT EXISTS hidden (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS posted (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sent (id TEXT PRIMARY KEY);
"""


def observe(db, tasks, today):
    unique = {task.key: task for task in tasks}
    signals = []
    day = today.isoformat()
    first = monday(today).isoformat()
    for key, task in unique.items():
        if task.created and task.created > today:
            continue
        due = task.due.isoformat() if task.due else None
        revision = hashlib.sha256(f"{due}\n{task.next_step}\n{task.gist}".encode()).hexdigest()
        previous = db.execute("SELECT due, revision, changed FROM task_state WHERE id = ?", (key,)).fetchone()
        if previous is None:
            changed = day
        else:
            old_due, old_revision, old_changed = previous
            changed = old_changed if old_revision == revision else day
            if old_due and due and due > old_due:
                db.execute("INSERT INTO moves VALUES (?, ?)", (key, day))
        db.execute("INSERT INTO task_state VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                   "due=excluded.due, revision=excluded.revision, changed=excluded.changed",
                   (key, due, revision, changed))
        count = db.execute("SELECT COUNT(*) FROM moves WHERE id = ? AND day BETWEEN ? AND ?",
                           (key, first, day)).fetchone()[0]
        stale = (today - date.fromisoformat(changed)).days >= 7
        if task.due and task.due < today:
            label = "Просрочено с прошлой недели или раньше" if task.due < monday(today) else "Просрочено"
            rank, reason = 0, f"{label}, срок {task.due:%d.%m}. Уточни срок или закрой, если уже готово."
            cause = "overdue"
        elif count >= 2:
            rank, reason = 1, f"Переносов срока на этой неделе: {count}. Реши, какой шаг разблокирует задачу."
            cause = f"moves-{count}"
        elif stale:
            rank, reason = 2, "Состояние не менялось минимум неделю. Выбери следующий шаг или отложи."
            cause = "stale"
        elif not task.next_step:
            rank, reason = 3, "Следующий шаг не записан. Выбери одно конкретное действие."
            cause = "missing"
        elif task.idea:
            rank, reason = 4, "Идея открыта. Выбери, когда заняться первым шагом."
            cause = "idea"
        else:
            continue
        fingerprint = hashlib.sha256(f"{revision}/{cause}".encode()).hexdigest()[:12]
        signals.append((rank, task.due or date.max, task, fingerprint, reason))
    return sorted(signals, key=lambda row: (row[0], row[1], row[2].title.casefold(), row[2].key))


def concise_gist(text):
    text = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]|\[([^\]]+)\]\([^)]*\)",
                  lambda match: next(part for part in (match[2], match[1], match[3]) if part), text)
    text = " ".join(text.replace("**", "").replace("`", "").split())
    first_sentence = re.split(r"(?<=[.!?])\s+(?=[А-ЯЁA-Z])", text, maxsplit=1)[0]
    if len(first_sentence) <= 165:
        return first_sentence
    return first_sentence[:164].rsplit(" ", 1)[0] + "…"


def review_messages(signals, today):
    heading = f"📋 <b>Обзор · {monday(today):%d.%m}–{today:%d.%m}</b>"
    if not signals:
        return [(heading + "\n\nНет открытых идей или задач.", None)]
    if all(item[2].idea for item in signals):
        heading = f"💡 <b>Идеи · {len(signals)}</b>"
    pages = []
    for offset in range(0, len(signals), 10):
        lines, buttons = [], []
        for number, (_, _, task, fingerprint, reason) in enumerate(signals[offset:offset + 10], offset + 1):
            title = f"<b>{number}. {escape(task.title[:135])}</b>"
            if task.idea:
                gist = concise_gist(task.gist)
                if gist:
                    title += f"\n{escape(gist)}"
            elif task.due and task.due < today:
                label = "Просрочено с прошлой недели" if task.due < monday(today) else "Просрочено"
                title += f"\n{label} · {task.due:%d.%m}"
            elif reason:
                title += f"\n{escape(reason.split('. ', 1)[0])}"
            if not task.idea:
                buttons.append({"text": f"🙈 Скрыть {number}", "callback_data": f"hide:{task.key}:{fingerprint}"})
            lines.append(title)
        keyboard = {"inline_keyboard": [buttons[i:i + 2] for i in range(0, len(buttons), 2)]} if buttons else None
        suffix = f" · {offset // 10 + 1}/{(len(signals) + 9) // 10}" if len(signals) > 10 else ""
        pages.append(("\n\n".join([heading + suffix, *lines]), keyboard))
    return pages


class Bridge:
    def __init__(self, telegram, mailbox, config, db_path):
        self.telegram = telegram
        self.mailbox = mailbox
        self.config = config
        self.db_path = db_path

    def run(self, once=False):
        while True:
            try:
                self.sync(datetime.now(MINSK))
            except (OSError, sqlite3.Error, ServiceError, ValueError) as error:
                if once:
                    raise
                LOG.warning("Следующая попытка синхронизации через минуту: %s", error)
            if once:
                return
            time.sleep(60)

    def sync(self, now):
        vault = Vault(self.config["vault"])
        vault.ensure_inbox()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path, timeout=30)) as db:
            db.executescript(SCHEMA)
            self.import_events(db, vault, now)
            if now.weekday() == 6 and now.time() >= wall_time(19):
                preference = db.execute("SELECT value FROM preferences WHERE name = 'weekly'").fetchone()
                if preference is None or preference[0] == 'on':
                    self.send_review(db, vault, now.date(), f"weekly/{now.date()}", automatic=True)

            # Keep sampling to measure moves and days without activity between reviews.
            with db:
                observe(db, vault.tasks(self.config.get("task_paths", [])), now.date())

    def import_events(self, db, vault, now):
        events = sorted(self.mailbox.events(), key=lambda item: item[1]["kind"] == "review")
        for asset, event in events:
            key, kind = event["id"], event["kind"]
            if not db.execute("SELECT 1 FROM applied WHERE id = ?", (key,)).fetchone():
                if kind == "review":
                    requested = datetime.fromtimestamp(event["timestamp"], MINSK)
                    if requested.date() == now.date():
                        self.send_review(db, vault, requested.date(), f"manual/{key}")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if not db.execute("SELECT 1 FROM applied WHERE id = ?", (key,)).fetchone():
                        self.apply_event(db, vault, event)
                        db.execute("INSERT INTO applied VALUES (?)", (key,))
            self.mailbox.remove(asset)

    def apply_event(self, db, vault, event):
        kind = event["kind"]
        if kind == "capture":
            vault.capture(event)
        elif kind in ("weekly_off", "weekly_on"):
            db.execute("REPLACE INTO preferences VALUES ('weekly', ?)", (kind.removeprefix("weekly_"),))
        elif kind.startswith("hide:"):
            _, task_id, fingerprint = kind.split(":")
            db.execute("REPLACE INTO hidden VALUES (?, ?)", (task_id, fingerprint))
        elif kind != "review":
            raise ValueError("Запись очереди имеет неизвестный тип.")

    def send_review(self, db, vault, today, message_id, automatic=False):
        with db:
            db.execute("BEGIN IMMEDIATE")
            all_signals = observe(db, vault.tasks(self.config.get("task_paths", [])), today)
            hidden = set(db.execute("SELECT id, fingerprint FROM hidden"))
            posted = set(db.execute("SELECT id, fingerprint FROM posted")) if automatic else set()
            signals = [item for item in all_signals if (item[2].key, item[3]) not in hidden | posted]
            if automatic:
                signals = signals[:5]
        if automatic and not signals:
            return
        for index, (body, buttons) in enumerate(review_messages(signals, today)):
            part = message_id if index == 0 else f"{message_id}/{index}"
            self.send_part(db, body, buttons, part, signals[index * 10:(index + 1) * 10])

    def send_part(self, db, body, buttons, message_id, signals):
        with db:
            reserved = db.execute("INSERT OR IGNORE INTO sent VALUES (?)", (message_id,)).rowcount
        if not reserved:
            return
        try:
            self.telegram.send(body, buttons, html=True)
        except ServiceError as error:
            # Only an explicit rate limit confirms Telegram did not send the message.
            # An ambiguous response is left reserved, preventing duplicate push messages.
            if error.status == 429:
                with db:
                    db.execute("DELETE FROM sent WHERE id = ?", (message_id,))
            raise
        with db:
            db.executemany("REPLACE INTO posted VALUES (?, ?)", [(item[2].key, item[3]) for item in signals])
