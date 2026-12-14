from shop import Store


def test_reads_during_reserved_write_see_only_committed_settings(tmp_path):
    store = Store(tmp_path / "test.sqlite")
    store.set("sync", 1)
    with store.tx() as conn:
        conn.execute("UPDATE meta SET v='2' WHERE k='sync'")
        assert store.settings("sync", "missing") == {"sync": "1"}
    assert store.get("sync") == "2"


def test_repeated_settings_do_not_touch_disk(tmp_path):
    store = Store(tmp_path / "test.sqlite")
    store.set("error", "")
    with store.tx(immediate=False) as observer:

        def version():
            return observer.execute("PRAGMA data_version").fetchone()[0]

        before = version()
        store.set("error", "")
        assert version() == before
        store.set("error", "offline")
        assert version() != before
