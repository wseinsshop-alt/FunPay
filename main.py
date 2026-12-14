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
import finance
import notices
import payout
import publishing
import renewals
import support
from dashboard import Dashboard
from settings import read
from shop import Store, Worker, connect, now


def poll(worker, ui):
    db, c = worker.db, worker.c
    next_orders = next_publish = next_inbox = 0
    while True:
        try:
            if int(db.get("fp_after", 0)) > now():
                time.sleep(10)
                continue
            if not worker.fp:
                worker.fp = connect(c, db)
                if db.get("account", str(worker.fp.id)) != str(worker.fp.id):
                    db.set("run", 0)
                    raise ValueError("account changed")
                ui.sections = {
                    s.id: f"{s.category.name} · {s.name}"
                    for s in worker.fp.subcategories
                    if s.type.name == "COMMON"
                }
                ui.currency = worker.fp.currency.name
            catalog_meta = db.settings(
                "catalog", "refresh_catalog", "last_catalog_attempt"
            )
            if (
                now() - int(catalog_meta.get("catalog", "0")) >= 3600
                or catalog_meta.get("refresh_catalog") == "1"
            ) and now() - int(catalog_meta.get("last_catalog_attempt", "0")) >= 900:
                db.set("last_catalog_attempt", now())
                try:
                    lots = worker.fp.get_user(worker.fp.id).get_common_lots()
                    db.set("catalog_v2", catalog.snapshot(lots))
                    db.set("catalog", now())
                    db.set("refresh_catalog", 0)
                    db.set("catalog_error", "")
                except Exception as exc:
                    db.set("catalog_error", type(exc).__name__)
            if time.monotonic() >= next_orders:
                worker.sync()
                next_orders = time.monotonic() + c["interval"]
            if db.get("error"):
                db.alert("system", "✓ Синхронизация FunPay восстановлена.", "status")
                db.set("error", "")
            if publishing.running(db) and time.monotonic() >= next_publish:
                renewals.prepare(c, db, worker.fp)
                publishing.step(
                    db,
                    worker.fp,
                    lambda text: db.alert(
                        "uploads" if text.startswith("✓") else "issues", text, "uploads"
                    ),
                )
                next_publish = time.monotonic() + c.get("publish_interval", 90)
            if db.get("inbox") == "1" and time.monotonic() >= next_inbox:
                try:
                    ui.inbox.sync(worker.fp, ui.report, c)
                    db.set("inbox_sync", now())
                    db.set("inbox_error", "")
                    next_inbox = time.monotonic() + c.get("chat_interval", 90)
                except Exception as exc:
                    db.set("inbox_error", type(exc).__name__)
                    next_inbox = time.monotonic() + max(60, c["interval"])
            if c.get("payout") and support.claim(db, "payout_check", 600):
                try:
                    payout.tick(c["payout"], db, worker.fp)
                except Exception:
                    db.alert(
                        "issues",
                        "⚠️ Вывод не выполнен. Проверьте баланс и настройки.",
                        "payout",
                    )
            if db.get("run") == "1" and support.claim(db, "refund_check", 3600):
                try:
                    finance.check_refunds(db, worker.fp)
                    db.set("refund_error", "")
                except Exception as exc:
                    db.set("refund_error", type(exc).__name__)
            if support.enabled(db, "reviews") and support.claim(
                db, "review_check", 1800
            ):
                try:
                    support.scan_reviews(
                        c,
                        db,
                        worker.fp,
                        lambda text: db.alert(
                            "reviews" if text.startswith("✓") else "issues",
                            text,
                            "automation",
                        ),
                    )
                    db.set("review_error", "")
                except Exception as exc:
                    db.set("review_error", type(exc).__name__)
        except Exception as exc:
            print("FunPay sync:", type(exc).__name__, flush=True)
            if not db.get("error"):
                db.alert(
                    "system",
                    "⚠️ Ошибка синхронизации FunPay. Проверьте раздел «Система» и авторизацию.",
                )
            db.set("error", type(exc).__name__)
            worker.fp = None
        time.sleep(5 if worker.fp else c["interval"])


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
    db.recover()
    payout.recover(db)
    bot = telebot.TeleBot(c["token"], threaded=False, parse_mode="HTML")
    ui = Dashboard(c, db, bot)
    try:
        if bot.get_webhook_info().url:
            raise SystemExit("Используйте токен без webhook.")
    except Exception as e:
        raise SystemExit(f"Telegram недоступен ({type(e).__name__})") from None
    try:
        bot.set_my_commands(
            [
                BotCommand(cmd, title)
                for cmd, title in [
                    ("start", "◆ Главная"),
                    ("pause", "⏸ Пауза автоматизации"),
                    ("orders", "Заказы"),
                    ("stock", "Склад"),
                    ("profit", "Чистая прибыль"),
                    ("uploads", "Публикации"),
                    ("alerts", "Уведомления"),
                    ("settings", "Настройки магазина"),
                    ("help", "Как начать"),
                    ("check", "Проверить магазин"),
                ]
            ]
        )
    except Exception as e:
        print(
            f"Меню Telegram не обновлено ({type(e).__name__}). Используйте /start.",
            flush=True,
        )
    ui.relay.restore()
    worker = Worker(c, db, lambda oid: None)
    threading.Thread(target=notices.watch, args=(ui,), daemon=True).start()
    threading.Thread(target=poll, args=(worker, ui), daemon=True).start()
    bot.infinity_polling(
        skip_pending=True, allowed_updates=["message", "callback_query"]
    )


if __name__ == "__main__":
    main()
