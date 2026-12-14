"""Optional server-configured withdrawal. Never retry an uncertain money movement."""

import re
from datetime import datetime
from decimal import Decimal

from finance import cents, money
from shop_time import MSK, midnight


def hour(p):
    return p["hour_msk"] if "hour_msk" in p else (p["hour_utc"] + 3) % 24


def validate(p):
    if ("hour_msk" in p) == ("hour_utc" in p):
        raise ValueError("specify one payout hour")
    slot = "hour_msk" if "hour_msk" in p else "hour_utc"
    for k in ("account", "lot_id", "minimum", "limit", "reserve", slot):
        if type(p[k]) is not int or p[k] < 0:
            raise ValueError("payout")
    if (
        p["mode"] not in ("simulate", "live")
        or not p["account"]
        or not p["lot_id"]
        or p["currency"] not in ("RUB", "USD", "EUR")
        or not 0 < p["minimum"] <= p["limit"]
        or p[slot] > 23
    ):
        raise ValueError("payout")
    if p["mode"] == "live":
        if p.get("confirm") != "I_ACCEPT_REAL_PAYOUTS" or not re.fullmatch(
            r"[0-9]{13,19}", p.get("address", "")
        ):
            raise ValueError("live payout")


def preview(p, fp):
    if fp.id != p["account"]:
        raise ValueError("wrong seller")
    funds = getattr(fp.get_balance(p["lot_id"]), "available_" + p["currency"].lower())
    if funds is None:
        raise ValueError("missing balance")
    amount = min(int(Decimal(str(funds))) - p["reserve"], p["limit"])
    return amount if amount >= p["minimum"] else 0


def tick(p, db, fp, clock=None):
    from FunPayAPI import enums

    if not p or db.get("run") != "1" or db.get("payout_pause") == "1":
        return
    validate(p)
    ts = clock.astimezone(MSK) if clock else datetime.now(MSK)
    day = ts.date().isoformat()
    if ts.hour != hour(p) or db.rows(
        "SELECT 1 FROM payouts WHERE day=? OR created>=? OR state='pending'",
        day,
        midnight(ts.timestamp()),
    ):
        return
    amount = preview(p, fp)
    currency = p["currency"]
    state = "pending" if p["mode"] == "live" else "simulate"
    if not amount:
        state = "below"
    with db.tx() as conn:
        if not conn.execute(
            """INSERT OR IGNORE INTO payouts(day,state,amount,currency,created)
            SELECT ?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM payouts WHERE state='pending')
            AND EXISTS(SELECT 1 FROM meta WHERE k='run' AND v='1')
            AND NOT EXISTS(SELECT 1 FROM meta WHERE k='payout_pause' AND v='1')""",
            (day, state, amount * 100, currency, int(ts.timestamp())),
        ).rowcount:
            return
    if state != "pending":
        return
    try:
        actual = fp.withdraw(
            enums.Currency[currency],
            enums.Wallet["CARD_" + currency],
            amount,
            p["address"],
        )
        received = cents(actual)
        if received <= 0:
            raise ValueError("missing receipt")
    except Exception:
        recover(db)
        return
    with db.tx() as conn:
        conn.execute(
            "UPDATE payouts SET state='accepted',received=? WHERE day=?",
            (received, day),
        )
    db.alert(
        "payout",
        f"Заявка на вывод принята · {money(received)} {currency} после комиссии.",
        "payout",
    )


def recover(db):
    with db.tx() as conn:
        if conn.execute("SELECT 1 FROM payouts WHERE state='pending'").fetchone():
            conn.execute("UPDATE payouts SET state='uncertain' WHERE state='pending'")
            conn.execute("INSERT OR REPLACE INTO meta VALUES('payout_pause','1')")
            conn.execute("""INSERT INTO notices(topic,body,action) VALUES('issues',
            '⚠️ Результат вывода неизвестен. Вывод заблокирован до ручной сверки на VPS.','payout')""")


def show(p, db):
    text = "<b>Вывод  /  FunPay</b>"
    if not p:
        return text + "\nМодуль выключен. Для настройки откройте инструкцию на VPS."
    mode = "Симуляция" if p["mode"] == "simulate" else "Реальные заявки"
    text += f"\n{mode} · {hour(p):02}:00 МСК\nЛимит {p['limit']} {p['currency']} · оставить {p['reserve']}"
    if db.get("payout_pause") == "1":
        text += "\n⏸ Заблокировано до сверки на сервере"
    names = {
        "simulate": "Расчёт",
        "below": "Ниже порога",
        "accepted": "Принято",
        "uncertain": "Проверить",
        "pending": "Отправка",
    }
    for r in db.rows("SELECT * FROM payouts ORDER BY day DESC LIMIT 7"):
        text += f"\n{datetime.fromtimestamp(r['created'], MSK):%Y-%m-%d} · {names[r['state']]} · {money(r['amount'])} {r['currency']}"
    return text
