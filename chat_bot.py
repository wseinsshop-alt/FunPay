"""Private, owner-only inbox. A separate token never grants shop controls."""

import os
import re
import threading
from pathlib import Path

import telebot

TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]{25,}")


class Relay:
    def __init__(self, owner_ui):
        self.parent = owner_ui
        self.path = Path(owner_ui.db.path).with_name("chat.token")
        self.ui = None
        self.name = ""
        self.stop = None

    def restore(self):
        if self.path.is_file():
            try:
                self.connect(self.path.read_text().strip(), False)
            except Exception:
                self.parent.db.alert(
                    "issues",
                    "⚠️ Не удалось запустить бота переписки. Проверьте подключение.",
                    "inbox",
                )

    def connect(self, token, save=True):
        from dashboard import Dashboard

        parent = self.parent
        if (
            not TOKEN.fullmatch(token)
            or token.partition(":")[0] == parent.c["token"].partition(":")[0]
        ):
            raise ValueError("separate bot required")
        bot = telebot.TeleBot(token, threaded=False, parse_mode="HTML")
        user = bot.get_me()
        if (
            bot.get_webhook_info().url
            or str(user.id) == parent.c["token"].partition(":")[0]
        ):
            raise ValueError("bot unavailable")
        ui = Dashboard({"owner": parent.owner}, parent.db, bot, chat_only=True)
        ui.inbox = parent.inbox
        if save:
            ui.send(
                "◆ Pulse · Чаты подключены. Откройте /start для просмотра переписки."
            )
            tmp = self.path.with_suffix(".tmp")
            try:
                with os.fdopen(
                    os.open(
                        tmp,
                        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                        0o600,
                    ),
                    "w",
                ) as f:
                    f.write(token)
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)
            parent.db.set("inbox", 1)
            parent.db.set("notice:chat", 1)
        if self.stop:
            self.stop.set()
        self.stop = threading.Event()
        self.ui, self.name = ui, user.username
        threading.Thread(target=self.listen, args=(ui, self.stop), daemon=True).start()

    def listen(self, ui, stop):
        bot = ui.bot
        offset = -1
        warned = False
        while not stop.is_set():
            try:
                updates = bot.get_updates(
                    offset=offset,
                    timeout=25,
                    long_polling_timeout=15,
                    allowed_updates=["message", "callback_query"],
                )
                if stop.is_set():
                    break
                if updates:
                    offset = updates[-1].update_id + 1
                    bot.process_new_updates(updates)
                warned = False
            except Exception:
                if not warned and not stop.is_set():
                    ui.db.alert(
                        "issues",
                        "⚠️ Бот переписки недоступен. Повторю подключение.",
                        "inbox",
                    )
                    warned = True
                stop.wait(30)

    def remove(self):
        if self.stop:
            self.stop.set()
        self.path.unlink(missing_ok=True)
        self.ui = None
        self.name = ""
        self.parent.db.set("notice:chat", 0)
