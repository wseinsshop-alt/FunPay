import argparse
import fcntl
import logging
import os
import threading
import time
from pathlib import Path

import telebot
from telebot.types import BotCommand

import catalog
from dashboard import Dashboard
from settings import read
from shop import Store, Worker, connect, now


def poll(worker, ui):
    db, c = worker.db, worker.c
    while True:
        try:
            if not worker.fp:
                worker.fp = connect(c)
                if db.get("account", str(worker.fp.id)) != str(worker.fp.id):
                    db.set("run", 0)
                    raise ValueError("account changed")
            if (
                now() - int(db.get("catalog", "0")) >= 3600
                and now() - int(db.get("last_catalog_attempt", "0")) >= 60
            ):
                db.set("last_catalog_attempt", now())
                try:
                    lots = worker.fp.get_user(worker.fp.id).get_common_lots()
                    db.set("catalog_v2", catalog.snapshot(lots))
                    db.set("catalog", now())
                    db.set("catalog_error", "")
                except Exception as exc:
                    db.set("catalog_error", type(exc).__name__)
            worker.sync()
            if db.get("error"):
                ui.report("✓ Синхронизация FunPay восстановлена.")
            db.set("error", "")
            if db.get("inbox") == "1":
                try:
                    ui.inbox.sync(worker.fp, ui.report)
                    db.set("inbox_sync", now())
                    db.set("inbox_error", "")
                except Exception as exc:
                    db.set("inbox_error", type(exc).__name__)
        except Exception as exc:
            print("FunPay sync:", type(exc).__name__, flush=True)
            if not db.get("error"):
                ui.report(
                    "⚠️ Ошибка синхронизации FunPay. Проверьте раздел «Система» и авторизацию."
                )
            db.set("error", type(exc).__name__)
            worker.fp = None
        time.sleep(c["interval"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--data", default="data")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        c = read(args.config)
    except Exception as e:
        raise SystemExit(f"Проверьте config.toml ({type(e).__name__})") from None
    if args.check:
        print("✓ Формат настроек проверен. Сетевых запросов не было.")
        return
    folder = Path(args.data)
    folder.mkdir(parents=True, exist_ok=True)
    lock = (folder / "run.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = Store(folder / "pulse.sqlite")
    catalog.products(c, db)
    recovered = db.recover()
    bot = telebot.TeleBot(c["token"], threaded=False, parse_mode="HTML")
    ui = Dashboard(c, db, bot)
    try:
        if bot.get_webhook_info().url:
            raise SystemExit("Используйте токен без webhook.")
        bot.set_my_commands([BotCommand("start", "Открыть панель управления")])
    except Exception as e:
        raise SystemExit(f"Telegram недоступен ({type(e).__name__})") from None
    for r in recovered:
        ui.notify(r["id"])
    worker = Worker(c, db, ui.notify)
    threading.Thread(target=poll, args=(worker, ui), daemon=True).start()
    bot.infinity_polling(
        skip_pending=True, allowed_updates=["message", "callback_query"]
    )


if __name__ == "__main__":
    main()
