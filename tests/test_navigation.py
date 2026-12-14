from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dashboard import Dashboard
from shop import Store, now


@pytest.fixture
def ui(tmp_path):
    db = Store(tmp_path / "store.sqlite")
    cfg = dict(owner=77, interval=180, panels={}, products={}, categories=[])
    return Dashboard(cfg, db, Mock())


def actions(markup):
    return [button.callback_data for row in markup.keyboard for button in row]


def test_shortcuts_and_first_steps(ui):
    for cmd, expected in (
        ("/help", "Первая продажа"),
        ("/settings", "Настройки магазина"),
    ):
        ui.message(SimpleNamespace(text=cmd))
        assert expected in ui.bot.send_message.call_args.args[1]
    assert "вручную" in ui.home()[0]
    assert "lots" in actions(ui.page("stock")[1])
    assert "uploads" in actions(ui.page("lots")[1])
    assert "stats" in actions(ui.page("finance")[1])
    assert {"automation", "notices", "panels", "status"} <= set(
        actions(ui.page("settings")[1])
    )
    assert not ui.db.get("run")


def test_daily_home_and_attention(ui):
    db = ui.db
    db.set("sync", now())
    db.set("run", 1)
    today = now() // 86400 * 86400
    for oid, state, price, cur, created in [
        ("A", "done", 1280, "RUB", today),
        ("B", "done", 2, "USD", today),
        ("C", "done", 500, "RUB", today - 1),
        ("D", "new", 120, "RUB", today),
    ]:
        db.rows(
            "INSERT INTO sales(id,state,price,currency,created) VALUES(?,?,?,?,?)",
            oid,
            state,
            price,
            cur,
            created,
        )
    text, menu = ui.home()
    assert "1 280.00 RUB" in text and "2.00 USD" in text
    assert "Выдано заказов · 2" in text
    assert len(menu.keyboard) == 5 and "attention" not in actions(menu)
    db.rows("UPDATE sales SET state='unknown' WHERE id='D'")
    assert actions(ui.home()[1])[0] == "attention"
    text, menu = ui.page("ask:D")
    assert "повторно" in text and "sale:D" in actions(menu)
    assert "queue:D" not in actions(menu)
    assert db.rows("SELECT state FROM sales WHERE id='D'")[0][0] == "unknown"
    db.set("fp_after", now() + 300)
    text, menu = ui.home()
    assert "Ждём FunPay" in text and "status" in actions(menu)


def test_stock_recovery(ui):
    db = ui.db
    ui.c["products"]["sku"] = {"title": "Pass <B>", "section": 1}
    db.rows(
        "INSERT INTO sales(id,state,sku,price,currency,created) VALUES('Z','empty','sku',15,'RUB',?)",
        now(),
    )
    assert "add:sku" in actions(ui.page("sale:Z")[1])
    assert "item:sku" in actions(ui.page("stock")[1])
    assert "Pass &lt;B&gt;" in ui.page("item:sku")[0]
    assert ui.pending is None
    ui.page("add:sku")
    ui.message(SimpleNamespace(message_id=15, text=" "))
    assert ui.pending
    ui.message(SimpleNamespace(message_id=16, text="stock-code"))
    text, menu = ui.page("commit:" + ui.draft[0])
    assert "stock-code" not in text and db.count("sku") == 1
    assert "attention" in actions(menu)
    assert db.rows("SELECT state FROM sales WHERE id='Z'")[0][0] == "empty"
