"""Per-order profit ledger. All money is stored in integer minor units."""

import re
import time
from decimal import ROUND_HALF_UP, Decimal
from html import escape

from shop_time import midnight

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger(
    oid TEXT PRIMARY KEY, gross INTEGER NOT NULL,fee INTEGER,cost INTEGER,refund INTEGER DEFAULT 0,
    checked INTEGER DEFAULT 0,manual INTEGER DEFAULT 0,refund_state TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS payouts(
    day TEXT PRIMARY KEY, state TEXT NOT NULL, amount INTEGER NOT NULL, currency TEXT NOT NULL,
    created INTEGER NOT NULL,received INTEGER
);
"""


def cents(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0 or amount > 10000000000:
        raise ValueError("amount")
    return int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def money(amount):
    return "—" if amount is None else f"{amount / 100:,.2f}".replace(",", " ")


def seed(conn, oid, qty, rule):
    price, currency = conn.execute(
        "SELECT price,currency FROM sales WHERE id=?", (oid,)
    ).fetchone()
    if price is None:
        return
    gross = cents(price)
    fee = cost = None
    if "fee_percent" in rule:
        fee = cents(Decimal(str(price)) * Decimal(str(rule["fee_percent"])) / 100)
    if "unit_cost" in rule and rule.get("cost_currency") == currency:
        cost = cents(rule["unit_cost"]) * qty
    conn.execute(
        "INSERT OR IGNORE INTO ledger(oid,gross,fee,cost) VALUES(?,?,?,?)",
        (oid, gross, fee, cost),
    )


def provider_cost(db, oid, amount, currency):
    if amount is None or currency not in ("RUB", "USD", "EUR"):
        return
    try:
        value = cents(amount)
    except ArithmeticError:
        return
    except ValueError:
        return
    db.rows(
        "UPDATE ledger SET cost=? WHERE oid=? AND manual=0 AND EXISTS (SELECT 1 FROM sales WHERE id=? AND currency=?)",
        value,
        oid,
        oid,
        currency,
    )


def parse_adjustment(text, price):
    values = [v.strip().replace(",", ".") for v in text.split(";")]
    if len(values) != 3 or not all(
        re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", x) for x in values
    ):
        raise ValueError("Введите три суммы через точку с запятой.")
    fee, cost, refund = map(cents, values)
    if refund > cents(price) or fee > cents(price):
        raise ValueError("Комиссия и возврат не могут превышать выручку.")
    return fee, cost, refund


def adjust(db, oid, values):
    with db.tx() as conn:
        sale = conn.execute(
            "SELECT price FROM sales WHERE id=? AND state IN ('done','manual')", (oid,)
        ).fetchone()
        if not sale:
            raise ValueError("order")
        conn.execute(
            """INSERT INTO ledger(oid,gross,fee,cost,refund,manual)
            VALUES(?,?,?,?,?,1) ON CONFLICT(oid) DO UPDATE SET
            fee=excluded.fee,cost=excluded.cost,refund=excluded.refund,manual=1""",
            (oid, cents(sale[0]), *values),
        )


def record_status(db, oid, status):
    db.rows("UPDATE ledger SET checked=? WHERE oid=?", int(time.time()), oid)
    if status not in ("REFUNDED", "PARTIALLY_REFUNDED"):
        return
    if db.rows(
        """UPDATE ledger SET refund=CASE WHEN ?='REFUNDED' THEN gross ELSE NULL END,
        refund_state=? WHERE oid=? AND refund_state!=? RETURNING oid""",
        status,
        status,
        oid,
        status,
    ):
        db.alert(
            "issues",
            f"↩️ Возврат по #{escape(oid)}. Сверьте комиссию, закупку и сумму возврата.",
            "sale:" + oid,
        )


def check_refunds(db, fp):
    ts = int(time.time())
    rows = db.rows(
        """SELECT oid FROM ledger JOIN sales ON id=oid
        WHERE state IN ('done','manual') AND created>? AND checked<? AND refund_state!='REFUNDED'
        ORDER BY checked,created DESC LIMIT 10""",
        ts - 2592000,
        ts - 21600,
    )
    if not rows:
        return
    orders = fp.get_orders_by_ids(*(r[0] for r in rows))
    for oid, order in orders.items():
        if order.seller_id == fp.id and order.id == oid:
            record_status(db, oid, order.status.name)


def profit(db, days, offset):
    if days not in (1, 7, 30) or offset < 0:
        raise ValueError
    since = midnight(time.time(), days)
    condition = """ FROM sales LEFT JOIN ledger ON sales.id=oid WHERE sales.state IN ('done','manual')
        AND created>=?"""
    valid = "fee IS NOT NULL AND cost IS NOT NULL AND refund IS NOT NULL"
    missing = db.rows(
        "SELECT id" + condition + " AND NOT (" + valid + ") ORDER BY created DESC",
        since,
    )
    totals = db.rows(
        "SELECT currency,sum(gross-fee-cost-refund)"
        + condition
        + " AND "
        + valid
        + " GROUP BY currency ORDER BY currency!='RUB',currency",
        since,
    )
    lots = db.rows(
        "SELECT sku,currency,count(*),sum(gross),sum(fee),sum(cost),sum(refund),sum(gross-fee-cost-refund) AS profit"
        + condition
        + " AND "
        + valid
        + " GROUP BY sku,currency ORDER BY currency!='RUB',currency,profit DESC,sku LIMIT 7 OFFSET ?",
        since,
        offset,
    )
    text = f"<b>Чистая прибыль · {days} дн.</b>   /   МСК\n"
    for cur, net in totals:
        text += f"\n<b>{money(net)} {escape(cur)}</b>"
    if not totals:
        text += "\nНет заказов с полным расчётом."
    text += f"\nНе учтено без данных · {len(missing)}"
    for sku, cur, n, g, f, c, r, p in lots[:6]:
        text += f"\n\n<b>{escape(sku or 'Вручную')}  ·  {money(p)} {escape(cur)}</b>\nЗаказов {n}   /   выручка {money(g)}\nКомиссия {money(f)} · закупка {money(c)} · возвраты {money(r)}"
    return text, missing, len(lots) > 6
