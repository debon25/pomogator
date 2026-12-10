import hashlib
import json
import re

import requests
from cryptography.fernet import Fernet, InvalidToken


class ServiceError(RuntimeError):
    def __init__(self, service, operation, status=None):
        super().__init__(f"{service} {operation}" + (f" (HTTP {status})" if status else " (связь)"))
        self.status = status


def request(session, service, operation, method, url, *, allowed=(200,), **kwargs):
    try:
        response = session.request(method, url, timeout=kwargs.pop("timeout", 18), **kwargs)
    except requests.RequestException:
        # Telegram puts the bot token in the URL. Never log the exception or URL.
        raise ServiceError(service, operation) from None
    if response.status_code not in allowed:
        raise ServiceError(service, operation, response.status_code)
    return response


def event_id(bot_id, event_type, identifier):
    return hashlib.sha256(f"{bot_id}/{event_type}/{identifier}".encode()).hexdigest()


class Telegram:
    def __init__(self, token, owner):
        self.url = f"https://api.telegram.org/bot{token}"
        self.owner = owner
        self.session = requests.Session()

    def call(self, operation, *, request_timeout=18, **data):
        response = request(self.session, "Telegram", operation, "POST", f"{self.url}/{operation}",
                           timeout=request_timeout, json=data).json()
        if not response.get("ok"):
            raise ServiceError("Telegram", operation, response.get("error_code"))
        return response["result"]

    def send(self, body, keyboard=None, *, html=False):
        options = {"disable_notification": True, "link_preview_options": {"is_disabled": True}}
        if keyboard:
            options["reply_markup"] = keyboard
        if html:
            options["parse_mode"] = "HTML"
        return self.call("sendMessage", chat_id=self.owner, text=body, **options)


class ReleaseMailbox:
    """Immutable, encrypted events. A private release is a queue, Git is not the database."""

    def __init__(self, repository, tag, token, key):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository) or not re.fullmatch(r"[\w.-]+", tag):
            raise ValueError("Укажи GitHub repository как владелец/репозиторий и простой тег Release.")
        self.api = f"https://api.github.com/repos/{repository}"
        self.uploads = f"https://uploads.github.com/repos/{repository}/releases"
        self.tag = tag
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}",
                                     "Accept": "application/vnd.github+json"})
        self.cipher = Fernet(key)
        self.release_id = None

    def release(self):
        if self.release_id is None:
            response = self._api("GET", "", "видимость очереди").json()
            if response.get("private") is not True:
                raise ValueError("Для очереди нужен отдельный приватный репозиторий GitHub.")
            self.release_id = self._api("GET", f"/releases/tags/{self.tag}", "открытие очереди").json()["id"]
        return self.release_id

    def _api(self, method, path, operation, **kwargs):
        return request(self.session, "GitHub", operation, method, self.api + path, **kwargs)

    def assets(self):
        page = 1
        while True:
            batch = self._api("GET", f"/releases/{self.release()}/assets", "чтение очереди",
                              params={"per_page": 100, "page": page}).json()
            yield from (item for item in batch if re.fullmatch(r"event-[0-9a-f]{64}\.bin", item["name"]))
            if len(batch) < 100:
                break
            page += 1

    def read(self, asset):
        blob = self._api("GET", f"/releases/assets/{asset['id']}", "скачивание записи",
                         headers={"Accept": "application/octet-stream"}).content
        try:
            event = json.loads(self.cipher.decrypt(blob))
        except (InvalidToken, ValueError):
            raise ValueError("Запись очереди не прошла проверку шифрования.") from None
        if asset["name"] != f"event-{event['id']}.bin":
            raise ValueError("Идентификатор записи не совпал с именем файла.")
        return event

    def enqueue(self, event):
        name = f"event-{event['id']}.bin"
        blob = self.cipher.encrypt(json.dumps(event, ensure_ascii=False).encode())
        try:
            request(self.session, "GitHub", "сохранение записи", "POST",
                    f"{self.uploads}/{self.release()}/assets", allowed=(201,),
                    params={"name": name}, data=blob, headers={"Content-Type": "application/octet-stream"})
        except ServiceError as error:
            if error.status not in (422, 502):
                raise
            existing = next((item for item in self.assets() if item["name"] == name), None)
            if existing and existing["state"] == "starter":
                self.remove(existing)
            if not existing or existing["state"] != "uploaded" or self.read(existing) != event:
                raise error from None

    def events(self):
        # Finish pagination before deleting any processed assets.
        assets = [item for item in self.assets() if item["state"] == "uploaded"]
        for item in sorted(assets, key=lambda item: (item["created_at"], item["id"])):
            try:
                event = self.read(item)
            except ServiceError as error:
                if error.status != 404:
                    raise
            else:
                yield item, event

    def remove(self, asset):
        self._api("DELETE", f"/releases/assets/{asset['id']}", "подтверждение записи", allowed=(204, 404))
