from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest

import finance
import payout
from dashboard import Dashboard
from shop import Store, now


@pytest.fixture
def db(tmp_path):
    d = Store(tmp_path / "store")
    d.set("run", 1)
    d.rows(
        "INSERT INTO sales(id,price,currency,created,state) VALUES('AB',100.50,'RUB',?,'new')",
        now(),
    )
    return d


def test_net_profit(db):
    db.add("keys", ["code", "code2"])
    db.reserve(
        "AB", "keys", 2, None, dict(fee_percent=5, unit_cost=20, cost_currency="RUB")
    )
    db.rows("UPDATE sales SET state='done'")
    text, missing, _ = finance.profit(db, 7, 0)
    assert "55.47" in text and "5.03" in text and not missing
    finance.record_status(db, "AB", "PARTIALLY_REFUNDED")
    assert finance.profit(db, 7, 0)[1]
    finance.adjust(db, "AB", finance.parse_adjustment("4;40;20,50", 100.50))
    finance.record_status(db, "AB", "PARTIALLY_REFUNDED")
    assert "36.00" in finance.profit(db, 7, 0)[0]
    finance.record_status(db, "AB", "REFUNDED")
    assert "-44.00" in finance.profit(db, 7, 0)[0]


def test_provider_currency_and_edit(db):
    db.reserve("AB", "ext", 2, "panel", dict(fee_percent=0))
    db.rows("UPDATE sales SET state='done'")
    finance.provider_cost(db, "AB", "20", "USD")
    assert len(finance.profit(db, 1, 0)[1]) == 1
    finance.provider_cost(db, "AB", "33.90", "RUB")
    assert "66.60" in finance.profit(db, 1, 0)[0]
    ui = Dashboard(dict(owner=77, products={}), db, Mock())
    ui.page("expenses:AB")
    ui.message(Obj(text="3;20;0"))
    assert "77.50" in ui.page("commit:" + ui.draft[0])[0]
    finance.provider_cost(db, "AB", "33.90", "RUB")
    assert "77.50" in ui.page("finance")[0]


def test_refund_batch(db):
    db.reserve(
        "AB",
        "ext",
        1,
        "provider",
        dict(fee_percent=0, unit_cost=10, cost_currency="RUB"),
    )
    db.rows("UPDATE sales SET state='done'")
    fp = Mock(id=42)
    fp.get_orders_by_ids.return_value = {
        "AB": Obj(id="AB", seller_id=42, status=Obj(name="REFUNDED"))
    }
    finance.check_refunds(db, fp)
    finance.check_refunds(db, fp)
    fp.get_orders_by_ids.assert_called_once()
    assert "-10.00" in finance.profit(db, 1, 0)[0]


@pytest.fixture
def cfg():
    return dict(
        account=42,
        hour_utc=11,
        currency="RUB",
        minimum=200,
        limit=500,
        reserve=100,
        lot_id=7,
        mode="simulate",
    )


T = datetime(2026, 1, 5, 11, 0, tzinfo=UTC)


def test_simulation(db, cfg):
    fp = Mock(id=42)
    fp.get_balance.return_value.available_rub = 467.9
    payout.tick(cfg, db, fp, T)
    payout.tick(cfg, db, fp, T)
    fp.withdraw.assert_not_called()
    fp.get_balance.assert_called_once()
    assert dict(db.rows("SELECT * FROM payouts")[0])["amount"] == 36700


@pytest.mark.parametrize("fail", [True, False])
def test_one_withdrawal(db, cfg, fail):
    cfg.update(mode="live", address="0000000000000000", confirm="I_ACCEPT_REAL_PAYOUTS")
    fp = Mock(id=42)
    fp.get_balance.return_value.available_rub = 20000
    fp.withdraw.return_value = 470
    if fail:
        fp.withdraw.side_effect = TimeoutError
    payout.tick(cfg, db, fp, T)
    payout.tick(cfg, Store(db.path), fp, T)
    if fail:
        payout.tick(cfg, db, fp, T + timedelta(days=1))
        assert db.get("payout_pause") == "1"
    fp.withdraw.assert_called_once()
    assert fp.withdraw.call_args.args[2] == 500
    assert "0000000000000000" not in payout.show(cfg, db)


def test_no_live_by_accident(db, cfg):
    with pytest.raises(ValueError):
        payout.tick(dict(cfg, mode="live"), db, Mock(), T)
    db.rows("INSERT INTO payouts VALUES('yesterday','pending',100,'RUB',0,NULL)")
    payout.recover(db)
    fp = Mock()
    payout.tick(cfg, db, fp, T)
    fp.get_balance.assert_not_called()
    assert db.rows("SELECT state FROM payouts")[0][0] == "uncertain"


def test_pricing_via_menu(db):
    import json

    import catalog

    c = dict(owner=77, products={})
    db.set(
        "bindings", json.dumps({"fp17": {"section": 11, "source": 17, "title": "Test"}})
    )
    ui = Dashboard(c, db, Mock())
    ui.page("pricing:fp17")
    ui.message(Obj(text="5;40;RUB"))
    ui.page("commit:" + ui.draft[0])
    assert catalog.products(c, db)["fp17"]["unit_cost"] == 40


def test_install_without_dependencies(tmp_path, monkeypatch):
    import configure
    from settings import read

    path = tmp_path / "config.toml"
    monkeypatch.setattr("builtins.input", Mock(side_effect=["77", "Browser", "Test"]))
    monkeypatch.setattr(
        "configure.getpass",
        Mock(side_effect=["1234:" + "A" * 35, "test", "panel", "one,two"]),
    )
    configure.setup(path, extras=True)
    parsed = read(path)
    assert parsed["assistant"]["keys"] == ["one", "two"]
    assert parsed["panels"]["kosell"]["key"] == "panel"


def test_moscow_midnight(db, cfg):
    from dashboard import stamp
    from shop_time import midnight

    start = datetime(2026, 1, 1, 21, tzinfo=UTC)
    ts = int(start.timestamp())
    assert midnight(ts) == ts and midnight(ts - 1) == ts - 86400
    assert stamp(ts) == "02.01 · 00:00"
    fp = Mock(id=42)
    fp.get_balance.return_value.available_rub = 600
    cfg["hour_utc"] = 21
    payout.tick(cfg, db, fp, start)
    del cfg["hour_utc"]
    cfg["hour_msk"] = 0
    payout.tick(cfg, db, fp, start)
    fp.get_balance.assert_called_once()
    assert db.rows("SELECT day FROM payouts")[0][0] == "2026-01-02"
