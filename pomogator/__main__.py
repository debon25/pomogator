import argparse
import logging
import os
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .bot import Bot
from .bridge import Bridge
from .transport import ReleaseMailbox, ServiceError, Telegram
from .vault import Vault
from .windows_config import configure, load_config, upload_secrets


def make_services(config):
    telegram = Telegram(config["telegram_bot_token"], int(config["telegram_owner_id"]))
    mailbox = ReleaseMailbox(config["mailbox_repo"], config.get("mailbox_release", "inbox"),
                             config["mailbox_token"], config["mailbox_key"])
    return telegram, mailbox


def from_environment():
    return {
        key: os.environ[f"POMOGATOR_{key.upper()}"]
        for key in ("telegram_bot_token", "telegram_owner_id", "mailbox_repo", "mailbox_token", "mailbox_key")
    } | {"mailbox_release": os.getenv("POMOGATOR_MAILBOX_RELEASE", "inbox")}


def main(argv=None):
    state_dir = Path(os.getenv("LOCALAPPDATA", Path.home() / ".local" / "state")) / "Pomogator"
    parser = argparse.ArgumentParser(prog="pomogator")
    commands = parser.add_subparsers(dest="command", required=True)
    bot_parser = commands.add_parser("bot", help="Принимать сообщения Telegram")
    bot_parser.add_argument("--minutes", type=int, default=0, help="0 — до остановки процесса")
    bridge_parser = commands.add_parser("bridge", help="Переносить записи в Obsidian и собирать обзор")
    bridge_parser.add_argument("--config", type=Path, default=state_dir / "settings.json")
    bridge_parser.add_argument("--once", action="store_true", help="Один цикл синхронизации")
    vault_parser = commands.add_parser("init-vault", help="Создать в Obsidian папку и заметку инбокса")
    vault_parser.add_argument("vault", type=Path)
    configure_parser = commands.add_parser("configure-windows", help="Ввести токены локально и сохранить их в DPAPI")
    configure_parser.add_argument("--config", type=Path, default=state_dir / "settings.json")
    configure_parser.add_argument("--vault", required=True, type=Path)
    configure_parser.add_argument("--owner", required=True, type=int)
    configure_parser.add_argument("--mailbox", required=True)
    configure_parser.add_argument("--task-path", action="append")
    configure_parser.add_argument("--gui", action="store_true", help="Окно с проверяемым вводом ключей")
    secrets_parser = commands.add_parser("upload-secrets", help="Записать локальные секреты в GitHub Actions")
    secrets_parser.add_argument("--config", type=Path, default=state_dir / "settings.json")
    secrets_parser.add_argument("repository")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.command == "init-vault":
            Vault(args.vault).ensure_inbox()
            return 0
        if args.command == "configure-windows":
            if args.gui:
                from .windows_ui import configure_window

                configure_window(args.config, args.vault, args.owner, args.mailbox, args.task_path)
            else:
                configure(args.config, args.vault, args.owner, args.mailbox, args.task_path)
            return 0
        if args.command == "upload-secrets":
            upload_secrets(args.config, args.repository)
            return 0
        if args.command == "bot":
            telegram, mailbox = make_services(from_environment())
            bot_id = telegram.call("getMe")["id"]
            Bot(telegram, mailbox, bot_id).run(args.minutes)
            return 0
        config = load_config(args.config)
        if not args.once:
            log_handler = RotatingFileHandler(args.config.parent / "bridge.log", maxBytes=1_000_000,
                                              backupCount=2, encoding="utf-8")
            log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logging.getLogger().addHandler(log_handler)
        telegram, mailbox = make_services(config)
        Bridge(telegram, mailbox, config, args.config.parent / "bridge.sqlite3").run(once=args.once)
    except (OSError, KeyError, ValueError, ServiceError, subprocess.CalledProcessError) as error:
        logging.error("Помогатор: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
