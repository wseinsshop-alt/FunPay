"""Local tools for the VPS owner. No API responses or secrets are printed."""

import argparse
import logging
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import telebot

import catalog
import kosell
import supplier
from settings import read
from shop import Store, api, connect
from shop_time import MSK


def backup(source, folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = folder / datetime.now(MSK).strftime("pulse-%Y%m%d-%H%M%S-%f.sqlite")
    file.touch(mode=0o600, exist_ok=False)
    try:
        with (
            closing(
                sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
            ) as src,
            closing(sqlite3.connect(file)) as dst,
        ):
            src.backup(dst)
            dst.execute("INSERT OR REPLACE INTO meta VALUES('run','0')")
            dst.execute("INSERT OR REPLACE INTO meta VALUES('payout_pause','1')")
            dst.execute("INSERT OR REPLACE INTO meta VALUES('publish','0')")
            dst.commit()
            if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("invalid copy")
    except Exception:
        file.unlink(missing_ok=True)
        raise
    return file


def doctor(c):
    bot = telebot.TeleBot(c["token"])
    if bot.get_webhook_info().url:
        raise SystemExit("✗ Для этого токена включён webhook.")
    print("✓ Telegram @" + bot.get_me().username)
    fp = connect(c)
    fp.get_sales(state="paid")
    print(f"✓ FunPay ID {fp.id} · заказы доступны")
    for name, p in c["panels"].items():
        if name == "reloadly":
            supplier.client(p)("/accounts/balance")["balance"]
        elif name == "kosell":
            kosell.call(p, "account/balance")["balance_rub"]
        else:
            api(p, "balance")["balance"]
        print("✓ Баланс доступен · " + name)


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=["doctor", "backup", "check", "stock", "unlock-payout", "ready"],
    )
    parser.add_argument("sku", nargs="?")
    args = parser.parse_args()
    file = Path("/var/lib/funpay-pulse/pulse.sqlite")
    if args.action == "backup":
        print(backup(file, Path("/var/backups/funpay-pulse")))
        return
    c = read("/etc/funpay-pulse/config.toml")
    if args.action == "doctor":
        return doctor(c)
    if not file.is_file():
        raise SystemExit("База ещё не создана.")
    db = Store(file)
    products = catalog.products(c, db)
    if args.action == "ready":
        if (
            db.get("run") == "1"
            or db.rows("SELECT 1 FROM sales WHERE state='sending'")
            or db.rows("SELECT 1 FROM payouts WHERE state='pending'")
        ):
            raise SystemExit("Обновление отложено. Поставьте бота на паузу.")
        print("✓ Магазин на паузе")
    elif args.action == "unlock-payout":
        if db.get("run") == "1" or db.rows(
            "SELECT 1 FROM payouts WHERE state='pending'"
        ):
            raise SystemExit("Поставьте бота на паузу и дождитесь завершения операции.")
        if input("После сверки истории FunPay введите СВЕРЕНО › ") == "СВЕРЕНО":
            db.set("payout_pause", 0)
            print(
                "Блокировка снята. Операции за текущую дату повторяться не будут, если уже есть запись."
            )
    elif args.action == "check":
        print(f"✓ Конфигурация и привязки · {len(products)}")
    elif args.action == "stock":
        if args.sku not in products or "panel" in products[args.sku]:
            raise SystemExit("Укажите код складского товара.")
        if sys.stdin.isatty():
            raise SystemExit("Подайте коды через перенаправление стандартного ввода.")
        added = db.add(args.sku, sys.stdin)
        print(f"✓ Добавлено {added} · доступно {db.count(args.sku)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(
            f"✗ Ошибка проверки или операции ({type(exc).__name__})"
        ) from None
