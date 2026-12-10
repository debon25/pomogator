import tkinter as tk
from queue import Empty, Queue
from threading import Thread
from tkinter import ttk

from .transport import ServiceError
from .windows_config import store_config


def configure_window(path, vault, owner, mailbox_repo, task_paths):
    root = tk.Tk()
    root.title("Помогатор — ввод ключей")
    root.minsize(660, 280)
    root.resizable(True, False)
    root.columnconfigure(0, weight=1)

    panel = ttk.Frame(root, padding=22)
    panel.grid(sticky="nsew")
    panel.columnconfigure(0, weight=1)
    ttk.Label(panel, text="Подключить Помогатор", font=("Segoe UI", 17, "bold")).grid(sticky="w")
    ttk.Label(panel, text="Скопируй каждый ключ и нажми «Вставить» рядом с его полем.").grid(sticky="w", pady=(2, 14))
    status = tk.StringVar(value="Ключи сохраняются в Windows под защитой DPAPI.")

    def token_field(row, label):
        ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w")
        entry = ttk.Entry(panel, show="•", width=58)
        entry.grid(row=row + 1, column=0, sticky="ew", pady=(2, 12))
        shown = tk.BooleanVar()

        def paste():
            try:
                value = root.clipboard_get().strip()
            except tk.TclError:
                value = ""
            if not value:
                status.set("В буфере обмена нет текста. Скопируй ключ и снова нажми «Вставить».")
            else:
                entry.delete(0, tk.END)
                entry.insert(0, value)
                status.set(f"Вставлено в поле «{label}».")
            return "break"

        def on_control_key(event):
            if event.keycode == 86 or event.keysym.lower() == "v":
                return paste()
            return None

        entry.bind("<Control-KeyPress>", on_control_key)
        entry.bind("<Shift-Insert>", lambda _event: paste())
        paste_button = ttk.Button(panel, text="Вставить", command=paste)
        paste_button.grid(row=row + 1, column=1, padx=(12, 0), pady=(2, 12), sticky="w")
        toggle = ttk.Checkbutton(panel, text="Показать", variable=shown,
                                 command=lambda: entry.configure(show="" if shown.get() else "•"))
        toggle.grid(row=row + 1, column=2, padx=(12, 0), pady=(2, 12), sticky="w")
        return entry, paste_button, toggle, shown

    telegram, telegram_paste, telegram_toggle, telegram_shown = token_field(2, "Токен Telegram от BotFather")
    github, github_paste, github_toggle, github_shown = token_field(4, f"Токен GitHub для {mailbox_repo}")
    ttk.Label(panel, textvariable=status, wraplength=560).grid(row=6, column=0, columnspan=3, sticky="w")
    results = Queue()

    def verify(bot, queue):
        try:
            store_config(path, vault, owner, mailbox_repo, task_paths, bot, queue)
        except (ServiceError, OSError, ValueError) as error:
            results.put(str(error))
        else:
            results.put(None)

    def receive():
        try:
            error = results.get_nowait()
        except Empty:
            root.after(100, receive)
            return
        if error:
            status.set(error)
            submit.configure(state="normal")
        else:
            for entry, paste_button, toggle, shown in (
                    (telegram, telegram_paste, telegram_toggle, telegram_shown),
                    (github, github_paste, github_toggle, github_shown)):
                entry.delete(0, tk.END)
                shown.set(False)
                entry.configure(state="disabled", show="•")
                paste_button.configure(state="disabled")
                toggle.configure(state="disabled")
            status.set("Оба ключа проверены и сохранены.")
            submit.configure(state="normal", text="Закрыть", command=root.destroy)

    def save():
        submit.configure(state="disabled")
        status.set("Проверяю Telegram и доступ к приватной очереди…")
        Thread(target=verify, args=(telegram.get(), github.get()), daemon=True).start()
        root.after(100, receive)

    submit = ttk.Button(panel, text="Проверить и сохранить", command=save)
    submit.grid(row=7, column=0, sticky="w", pady=(14, 0))
    telegram.focus_set()
    root.attributes("-topmost", True)
    root.after(900, lambda: root.attributes("-topmost", False))
    root.mainloop()
