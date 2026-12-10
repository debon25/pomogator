import ctypes
import json
import os
import re
import subprocess
from base64 import b64decode, b64encode
from ctypes import wintypes
from getpass import getpass
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet

from .transport import ReleaseMailbox, ServiceError, Telegram
from .vault import Vault

SECRET_FIELDS = ("telegram_bot_token", "mailbox_token", "mailbox_key")
WORKFLOW_FIELDS = ("telegram_bot_token", "telegram_owner_id", "mailbox_repo", "mailbox_token", "mailbox_key")


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def dpapi(data, protect):
    if os.name != "nt":
        raise ValueError("Локальные секреты DPAPI открываются только в Windows под тем же пользователем.")
    source_buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(source_buffer))
    output = Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = library.CryptProtectData if protect else library.CryptUnprotectData
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(output.data))


def load_config(path):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    for field in SECRET_FIELDS:
        protected = config.pop(f"{field}_dpapi", None)
        if protected is not None:
            config[field] = dpapi(b64decode(protected, validate=True), protect=False).decode()
    return config


def store_config(path, vault, owner, mailbox_repo, task_paths, bot_token, mailbox_token):
    vault = Vault(vault)
    config = load_config(path) if path.exists() else {}
    if not config.get("mailbox_key") and config.get("mailbox_repo"):
        raise ValueError("Для существующей очереди нужен её прежний ключ шифрования.")
    bot_token = bot_token.strip() or config.get("telegram_bot_token")
    mailbox_token = mailbox_token.strip() or config.get("mailbox_token")
    if not bot_token or not mailbox_token or owner < 1:
        raise ValueError("Нужны оба токена и числовой ID владельца Telegram.")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", bot_token):
        raise ValueError("Telegram: вставь полную строку от BotFather. В ней есть цифры, двоеточие и ключ.")
    mailbox_key = config.get("mailbox_key") or Fernet.generate_key().decode()
    try:
        Telegram(bot_token, owner).call("getMe")
    except ServiceError as error:
        if error.status in (401, 404):
            raise ValueError("Telegram отклонил токен. Проверь, что вставлен последний ключ от BotFather целиком.") from None
        raise
    try:
        ReleaseMailbox(mailbox_repo, "inbox", mailbox_token, mailbox_key).release()
    except ServiceError as error:
        if error.status in (401, 403, 404):
            raise ValueError(f"GitHub не дал доступ к очереди. Проверь ключ и право Contents: Read and write для {mailbox_repo}.") from None
        raise
    values = {"vault": str(vault.root), "telegram_owner_id": owner, "mailbox_repo": mailbox_repo,
              "mailbox_release": "inbox", "task_paths": task_paths if task_paths is not None else config.get("task_paths", [])}
    secrets = dict(zip(SECRET_FIELDS, (bot_token, mailbox_token, mailbox_key)))
    for key, value in secrets.items():
        values[f"{key}_dpapi"] = b64encode(dpapi(value.encode(), protect=True)).decode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as temp:
        json.dump(values, temp, ensure_ascii=False, indent=2)
    try:
        os.replace(temp.name, path)
    finally:
        if os.path.exists(temp.name):
            os.unlink(temp.name)


def configure(path, vault, owner, mailbox_repo, task_paths):
    bot_token = getpass("Новый токен Telegram (ввод скрыт): ")
    mailbox_token = getpass("Токен приватного репозитория GitHub (ввод скрыт): ")
    store_config(path, vault, owner, mailbox_repo, task_paths, bot_token, mailbox_token)
    print("Настройки проверены и сохранены. Секреты защищены Windows DPAPI.")


def upload_secrets(path, repository):
    config = load_config(path)
    for field in WORKFLOW_FIELDS:
        name = f"POMOGATOR_{field.upper()}"
        subprocess.run(["gh", "secret", "set", name, "--repo", repository],
                       input=str(config[field]), text=True, check=True)
