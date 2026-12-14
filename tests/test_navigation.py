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
    from shop_time import midnight

    today = midnight(now())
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


def test_chat_bot(ui, monkeypatch):
    ui.c["token"] = "111:" + "A" * 32
    bot = Mock()
    bot.get_me.return_value = SimpleNamespace(id=222, username="SecondBot")
    bot.get_webhook_info.return_value.url = ""
    monkeypatch.setattr("chat_bot.telebot.TeleBot", Mock(return_value=bot))
    monkeypatch.setattr("chat_bot.threading.Thread", Mock())
    ui.page("chatconnect")
    ui.message(SimpleNamespace(text="222:" + "B" * 32, message_id=5))
    ui.bot.delete_message.assert_called_once_with(77, 5)
    assert ui.relay.path.stat().st_mode & 0o777 == 0o600
    ui.db.set("run", 1)
    assert "Входящие" in ui.relay.ui.page("off")[0]
    assert ui.db.get("run") == "1"
    ui.report("preview", "1-2")
    assert bot.send_message.call_args.args == (77, "preview")
    assert b"B" * 32 not in ui.db.path.read_bytes()
    ui.page("chatforget")
    assert not ui.relay.path.exists() and ui.relay.ui is None


def test_limits(ui):
    import supplier

    ui.c["panels"]["a"] = {}
    ui.page("limitset:a")
    ui.message(SimpleNamespace(text="10,25 RUB"))
    ui.page("commit:" + ui.draft[0])
    supplier.check_limit(ui.db, "a", "RUB", "12.25", 2)
    with pytest.raises(supplier.LowBalance):
        supplier.check_limit(ui.db, "a", "RUB", "12.24", 2)
    with pytest.raises(ValueError):
        supplier.check_limit(ui.db, "a", "USD", "12.25", 2)
    ui.page("limitoff:a")
    supplier.check_limit(ui.db, "a", "RUB", "12.24", 2)
    ui.page("limiton:a")
    assert ui.db.get("floor:a") == "1025"


@pytest.mark.parametrize("key", ["steam", "game", "gift", "sub", "ai"])
def test_listing_draft(ui, key, monkeypatch):
    ui.c["assistant"] = {"keys": ["test"]}
    ui.sections = {2: "Товары"}
    ui.currency = "RUB"
    ui.page("upai:2:0" if key == "ai" else f"uppreset:{key}:2:0")
    response = Mock()
    response.json.return_value = {
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": '{"1":{"title":"Pass","description":"Описание"}}',
                    }
                ],
            }
        ],
    }
    ask = Mock(return_value=response)
    monkeypatch.setattr("support.ask_ai", ask)
    ui.message(
        SimpleNamespace(
            text="100;2;Товар" if key == "ai" else "100;2;Товар;США;Платформа"
        )
    )
    assert ask.call_count == int(key == "ai")
    assert not ui.db.rows("SELECT * FROM uploads")
    ui.page("commit:" + ui.draft[0])
    row = ui.db.rows("SELECT * FROM uploads")[0]
    assert (
        row["price"] == "100"
        and row["qty"] == 2
        and row["section"] == 2
        and row["description"]
    )


def test_brand_is_optional(ui):
    ui.page("brand")
    ui.bot.set_my_name.assert_not_called()
    ui.page("applybrand")
    ui.bot.set_my_profile_photo.assert_called_once()
    ui.bot.set_my_description.assert_called_once()


def test_paused_shortcut_and_first_sync(ui):
    assert "check" in actions(ui.home()[1])
    text, menu = ui.page("check")
    assert "Первая синхронизация" in text and "нет данных МСК" not in text
    assert {"status", "lots", "home"} <= set(actions(menu))
    assert "check" in actions(ui.page("help")[1])
    assert not ui.db.get("run")


def test_check_distinguishes_cooldown_from_success(ui):
    ui.bot.reset_mock()  # Ignore Telegram handler registration during setup.
    ui.db.set("sync", now())
    assert "🟢" in ui.page("check")[0]
    ui.db.set("fp_after", now() + 180)
    text, menu = ui.page("check")
    assert "на паузе до" in text and "🟢" not in text
    assert "status" in actions(menu)
    assert not ui.bot.mock_calls


def test_attention_before_connection_actions(ui):
    ui.db.rows("INSERT INTO sales(id,state) VALUES('pending','unknown')")
    ui.db.set("error", "offline")
    text, menu = ui.home()
    assert actions(menu)[:2] == ["attention", "status"]
    assert (
        text.index("Требуют проверки · 1")
        < text.index("Сегодня")
        < text.index("Сейчас")
    )
    assert "offline" not in text
    assert "Проверьте подключение" in ui.page("check")[0]
