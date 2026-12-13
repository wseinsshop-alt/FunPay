import argparse
import fcntl
import json
import logging
import os
import threading
import time
from pathlib import Path

import telebot
from FunPayAPI import Account
from telebot.types import BotCommand

from dashboard import Dashboard
from settings import read
from shop import Store, Worker, now


def poll(worker):
    db, c = worker.db, worker.c
    while True:
        try:
            if not worker.fp:
                worker.fp = Account(
                    c["golden_key"],
                    c["user_agent"],
                    locale="ru",
                    max_retries=0,
                    wait_on_429=False,
                ).get()
            worker.sync()
            db.set("error", "")
        except Exception as exc:
            print("FunPay sync:", type(exc).__name__, flush=True)
            db.set("error", type(exc).__name__)
            worker.fp = None
        if worker.fp and now() - int(db.get("catalog", "0")) >= 3600:
            db.set("catalog", now())
            try:
                lots = worker.fp.get_user(worker.fp.id).get_common_lots()
                db.set(
                    "lots",
                    json.dumps(
                        [
                            (
                                lot.subcategory.category.id,
                                lot.subcategory.id,
                                lot.title or "",
                                f"{lot.price} {lot.currency.name}",
                            )
                            for lot in lots
                        ]
                    ),
                )
            except Exception as exc:
                print("Catalog:", type(exc).__name__, flush=True)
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
    db.rows(
        "UPDATE sales SET state='unknown',note='Запуск после сбоя' WHERE state='sending'"
    )
    bot = telebot.TeleBot(c["token"], threaded=False, parse_mode="HTML")
    ui = Dashboard(c, db, bot)
    try:
        bot.set_my_commands([BotCommand("start", "Открыть панель управления")])
    except Exception as e:
        raise SystemExit(f"Telegram недоступен ({type(e).__name__})") from None
    worker = Worker(c, db, ui.notify)
    threading.Thread(target=poll, args=(worker,), daemon=True).start()
    bot.infinity_polling(
        skip_pending=True, allowed_updates=["message", "callback_query"]
    )


if __name__ == "__main__":
    main()
