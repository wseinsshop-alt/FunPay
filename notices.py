"""Transactional Telegram outbox. Buyer text and issued codes never enter this queue."""

import time

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

TOPICS = {
    "issues": "Нужна проверка",
    "stock": "Низкий остаток",
    "system": "Сеть и синхронизация",
    "ai": "Ошибки ИИ",
    "payout": "Вывод средств",
    "orders": "Новые заказы и выдачи",
    "reviews": "Отзывы",
    "uploads": "Ход публикации",
    "guard": "Коды аренды",
    "chat": "Превью чатов",
}
DEFAULT = {"issues", "stock", "system", "ai"}


def enabled(db, topic):
    return db.get("notice:" + topic, "1" if topic in DEFAULT else "0") == "1"


def send_next(ui):
    db = ui.db
    now = int(time.time())
    rs = db.rows("SELECT * FROM notices WHERE due<=? ORDER BY id LIMIT 1", now)
    if not rs or int(db.get("tg_after", 0)) > now:
        return
    r = rs[0]
    if enabled(db, r["topic"]):
        kb = InlineKeyboardMarkup()
        kb.row(InlineKeyboardButton("Открыть ›", callback_data=r["action"]))
        try:
            ui.send(r["body"], kb)
        except Exception as exc:
            delay = min(3600, 15 * 2 ** min(8, r["attempts"]))
            if getattr(exc, "error_code", 0) == 429:
                delay = max(
                    delay,
                    int(exc.result_json.get("parameters", {}).get("retry_after", 60)),
                )
                db.set("tg_after", now + delay)
            db.rows(
                "UPDATE notices SET due=?, attempts=attempts+1 WHERE id=?",
                now + delay,
                r["id"],
            )
            db.set("alert_failed", now)
            return
    db.rows("DELETE FROM notices WHERE id=?", r["id"])


def watch(ui):
    db = ui.db
    start = int(time.time())
    while True:
        try:
            now = int(time.time())
            snapshot = db.settings("sync", "stale", "watch_due")
            last = int(snapshot.get("sync", start))
            if now - last > max(600, ui.c["interval"] * 3) and not snapshot.get(
                "stale"
            ):
                db.alert(
                    "system",
                    "🔴 Заказы давно не синхронизировались. Проверьте соединение FunPay.",
                    "status",
                )
                db.set("stale", 1)
            if now - last <= ui.c["interval"] and snapshot.get("stale"):
                db.set("stale", "")
            if now >= int(snapshot.get("watch_due", 0)):
                db.set("watch_due", now + 60)
                if db.get("run") == "1":
                    with db.tx() as conn:
                        for r in conn.execute(
                            """SELECT id FROM sales WHERE state IN ('sending','new','panel')
                        AND created<? AND NOT EXISTS(SELECT 1 FROM meta WHERE k='stuck:'||sales.id)""",
                            (now - 1800,),
                        ).fetchall():
                            conn.execute(
                                "INSERT INTO meta VALUES(?,?)",
                                ("stuck:" + r["id"], str(now)),
                            )
                            conn.execute(
                                "INSERT INTO notices(topic,body,action) VALUES('issues',?,?)",
                                (
                                    f"⏳ Заказ #{r['id']} ждёт более 30 минут",
                                    "sale:" + r["id"],
                                ),
                            )
            send_next(ui)
        except Exception as exc:
            print("Notifications:", type(exc).__name__, flush=True)
        time.sleep(2)


TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS sale_attention AFTER UPDATE OF state ON sales
WHEN NEW.state!=OLD.state AND NEW.state IN ('review','unknown','empty')
BEGIN
INSERT INTO notices(topic,body,action) VALUES ('issues',
    CASE NEW.state WHEN 'unknown' THEN '⚠️ Неясно, прошла ли выдача. Повтор заблокирован.'
    WHEN 'empty' THEN '📦 Не хватает товара.' ELSE '🔎 Заказ требует проверки.' END
    ||' Заказ #'||NEW.id,'sale:'||NEW.id);
END;
CREATE TRIGGER IF NOT EXISTS sale_new AFTER INSERT ON sales
WHEN NEW.state='new' AND EXISTS(SELECT 1 FROM meta WHERE k='notice:orders' AND v='1')
BEGIN
INSERT INTO notices(topic,body,action) VALUES('orders','🧾 Оплачен заказ #'||NEW.id,'sale:'||NEW.id);
END;
CREATE TRIGGER IF NOT EXISTS sale_done AFTER UPDATE OF state ON sales
WHEN NEW.state='done' AND OLD.state!='done' AND EXISTS(SELECT 1 FROM meta WHERE k='notice:orders' AND v='1')
BEGIN
INSERT INTO notices(topic,body,action) VALUES('orders','✓ Выполнен заказ #'||NEW.id,'sale:'||NEW.id);
END;
"""
