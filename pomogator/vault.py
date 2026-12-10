import hashlib
import os
import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

MINSK = ZoneInfo("Europe/Minsk")
INBOX_FOLDER = "Инбокс Telegram/К разбору"
INBOX_INDEX = "Инбокс Telegram.md"
INDEX = f"""---
tags: [telegram]
---

# Инбокс Telegram

Исходные мысли и ссылки из Telegram. После разбора перенеси исходную заметку в папку
`Инбокс Telegram/Разобрано`. Она исчезнет из списка и останется в хранилище.

```query
path:"{INBOX_FOLDER}/"
```
"""

CHECKBOX = re.compile(r"^\s*[-+*]\s+\[ \]\s+(.+)")
DATE = r"\d{4}-\d{2}-\d{2}"
MARKER = re.compile(rf"\s+(?:📅|⏳|🛫|➕)\s*{DATE}|\s+(?:next|следующий шаг)::", re.I)
BLOCK_ID = re.compile(r"\s+\^([a-zA-Z0-9-]+)\s*$")
DETAIL_LINK = re.compile(r"\[\[Идеи подробно#([^\]|]+)(?:\|[^\]]+)?\]\]")
FIELD = re.compile(r"^\s*-\s*\*\*([^:*]+):\*\*\s*(.*?)\s*$")
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")


@dataclass(frozen=True)
class Task:
    title: str
    path: str
    reference: str
    due: date | None = None
    created: date | None = None
    next_step: str = ""
    idea: bool = False
    gist: str = ""

    @property
    def key(self):
        return hashlib.sha256(f"{self.path}\n{self.reference}".encode()).hexdigest()[:32]


def as_date(text):
    match = re.search(DATE, text)
    if match:
        with suppress(ValueError):
            return date.fromisoformat(match[0])
    return None


def monday(day):
    return day - timedelta(days=day.weekday())


def write_new_file(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".pomogator-", suffix=".tmp",
                            delete=False, mode="w", encoding="utf-8", newline="") as temp:
        temporary = Path(temp.name)
        try:
            temp.write(body)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        if os.name == "nt":
            temporary.rename(path)  # Atomic, and on Windows it fails if the destination exists.
        else:
            os.link(temporary, path)  # Publish a complete file without replacing an existing note.
    except FileExistsError:
        return False
    finally:
        temporary.unlink(missing_ok=True)
    return True


def literal_markdown(text):
    length = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(length + 1, 3)
    end = "" if text.endswith("\n") else "\n"
    return f"{fence}text\n{text}{end}{fence}\n"


class Vault:
    def __init__(self, path):
        self.root = Path(path).resolve()
        if not (self.root / ".obsidian").is_dir():
            raise ValueError("Обсидиан-хранилище недоступно. Проверь путь в настройках Windows.")

    def path(self, relative):
        result = (self.root / relative).resolve()
        if not result.is_relative_to(self.root):
            raise ValueError("Файл должен находиться внутри хранилища Obsidian.")
        return result

    def ensure_inbox(self):
        self.path(INBOX_FOLDER).mkdir(parents=True, exist_ok=True)
        index = self.path(INBOX_INDEX)
        if not index.exists():
            write_new_file(index, INDEX)

    def capture(self, event):
        sent = datetime.fromtimestamp(event["timestamp"], MINSK)
        name = f"{sent:%Y-%m-%d %H-%M-%S} · {event['id'][:12]}.md"
        time_label = sent.isoformat(timespec="seconds")
        body = (f"---\nsource: telegram\ndate: {time_label}\n"
                f"telegram_message_id: {event['message_id']}\n---\n\n"
                f"%%pomogator:{event['id']}%%\n\n"
                f"# {sent:%d.%m.%Y %H:%M}\n\n{literal_markdown(event['text'])}")
        links = [entity['url'] for entity in event.get('entities', []) if entity.get('type') == 'text_link']
        if links:
            body += "\nСсылки из сообщения\n\n" + literal_markdown("\n".join(links))
        path = self.path(f"{INBOX_FOLDER}/{name}")
        if not write_new_file(path, body) and f"%%pomogator:{event['id']}%%" not in path.read_text(encoding="utf-8"):
            raise ValueError("Имя заметки Telegram уже занято другой записью.")

    def read(self, relative):
        path = self.path(relative)
        return path.read_text(encoding="utf-8-sig") if path.is_file() else ""

    def ideas(self):
        details_path = "Идеи подробно.md"
        details = {}
        section = None
        for line in markdown_lines(self.read(details_path)):
            heading = HEADING.match(line)
            field = FIELD.match(line)
            if heading and line.startswith("## "):
                section = details.setdefault(heading[1], {})
            elif field and section is not None:
                section[field[1].casefold()] = field[2]

        indexed = {}
        for index in ("На проверку.md", "Новые идеи.md", "На потом.md", "Спорные.md"):
            for line in markdown_lines(self.read(index)):
                if not line.lstrip().startswith(("- ", "* ")):
                    continue
                link = DETAIL_LINK.search(line)
                if link and not re.match(r"^\s*[-*]\s+\[[xX]\]", line):
                    gist = line[:link.start()].strip(" *-·")
                    indexed.setdefault(link[1], (index, gist))

        for title in dict.fromkeys((*indexed, *details)):
            fields = details.get(title, {})
            if not fields and title not in indexed:
                continue
            if re.fullmatch(r"(?:закрыт[оа]?|готово|сделано|отменено|архив)\s*[.!]?",
                            fields.get("статус", ""), re.I):
                continue
            index, index_gist = indexed.get(title, (details_path, ""))
            gist = (fields.get("суть") or fields.get("суть идеи") or fields.get("что осталось")
                    or fields.get("польза") or index_gist)
            yield Task(title, details_path if title in details else index, title,
                       as_date(fields.get("срок", fields.get("дедлайн", ""))),
                       as_date(fields.get("дата", "")),
                       fields.get("следующий шаг", fields.get("первый шаг", "")), True, gist)

    def tasks(self, paths):
        yield from self.ideas()
        visited = set()
        for relative in paths:
            source = self.path(relative)
            if not source.exists():
                raise ValueError("Указанный файл или папка задач отсутствует в Obsidian.")
            notes = sorted(source.rglob("*.md")) if source.is_dir() else [source]
            for note in notes:
                if note.is_symlink() or note in visited:
                    continue
                visited.add(note)
                relative_note = note.relative_to(self.root).as_posix()
                if relative_note.startswith(("Инбокс Telegram/", ".obsidian/")):
                    continue
                for line in markdown_lines(self.read(relative_note)):
                    match = CHECKBOX.match(line)
                    if not match:
                        continue
                    body = match[1]
                    anchor = BLOCK_ID.search(body)
                    if anchor:
                        body = body[:anchor.start()]
                    title = MARKER.split(body, maxsplit=1)[0].strip()
                    due = re.search(rf"📅\s*({DATE})", body)
                    created = re.search(rf"➕\s*({DATE})", body)
                    next_step = re.search(r"(?:next|следующий шаг)::\s*(.+)", body, re.I)
                    if title:
                        yield Task(title, relative_note, anchor[1] if anchor else title,
                                   as_date(due[1]) if due else None, as_date(created[1]) if created else None,
                                   next_step[1].strip() if next_step else "")


def markdown_lines(body):
    fence = None
    for line in body.splitlines():
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
        else:
            yield line
