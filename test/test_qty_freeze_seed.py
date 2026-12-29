"""Both F&O exchanges get their shipped freeze quantities, including on a database already holding NFO."""

import database.qty_freeze_db as db


def test_bfo_is_seeded_beside_an_already_loaded_nfo():
    db.init_db()
    db.QtyFreeze.query.delete()  # conftest points DATABASE_URL at a per-process tmp dir
    db.db_session.add(db.QtyFreeze(exchange="NFO", symbol="NIFTY", freeze_qty=1234))  # an admin's edit
    db.db_session.commit()
    try:
        db.ensure_qty_freeze_tables_exists()
        assert db.get_freeze_qty_for_option("SENSEX05JAN2780000CE", "BFO") == 1000
        assert db.get_freeze_qty("BANKEX", "BFO") == 900
        assert db.get_freeze_qty("NIFTY", "NFO") == 1234
    finally:
        db.QtyFreeze.query.delete()
        db.db_session.commit()
        db.load_freeze_qty_cache()


def test_the_nfo_seed_carries_nse_contract_file_limits():
    """NSE_FO_contract_28122026.csv.gz (MaxTradQty - 1); NSE discontinued qtyfreeze.csv (NSE/FAOP/61157)."""
    db.init_db()
    db.QtyFreeze.query.delete()
    db.db_session.commit()
    try:
        db.ensure_qty_freeze_tables_exists()
        got = {s: db.get_freeze_qty(s, "NFO") for s in ("NIFTY", "NIFTYFPI", "RELIANCE", "SBIN")}
        assert got == {"NIFTY": 1800, "NIFTYFPI": 8500, "RELIANCE": 20000, "SBIN": 22500}
    finally:
        db.QtyFreeze.query.delete()
        db.db_session.commit()
        db.load_freeze_qty_cache()


def test_a_loaded_database_gets_the_newer_seed_once_and_keeps_admin_edits():
    db.init_db()
    db.QtyFreeze.query.delete()
    db.QtyFreezeSeed.query.delete()
    # Seeded by the previous file (ABB 5000, RELIANCE 15000, CYIENT since dropped); SBIN edited by
    # an admin, and the admin deleted AXISBANK.
    for symbol, qty in (("ABB", 5000), ("RELIANCE", 15000), ("CYIENT", 21250), ("SBIN", 111)):
        db.db_session.add(db.QtyFreeze(exchange="NFO", symbol=symbol, freeze_qty=qty))
    db.db_session.commit()
    try:
        db.ensure_qty_freeze_tables_exists()
        got = db.get_all_freeze_qty("NFO")
        assert (got["ABB"], got["RELIANCE"], got["SBIN"], got["NIFTYFPI"]) == (3750, 20000, 111, 8500)
        assert "CYIENT" not in got and "AXISBANK" not in got

        # Applied once: a later edit back to an old shipped value survives the next restart
        db.QtyFreeze.query.filter_by(exchange="NFO", symbol="ABB").update({"freeze_qty": 5000})
        db.db_session.commit()
        db.ensure_qty_freeze_tables_exists()
        assert db.get_freeze_qty("ABB", "NFO") == 5000
    finally:
        db.QtyFreeze.query.delete()
        db.QtyFreezeSeed.query.delete()
        db.db_session.commit()
        db.load_freeze_qty_cache()


def test_a_failed_first_load_is_not_filled_with_only_the_new_symbols(monkeypatch):
    db.init_db()
    db.QtyFreeze.query.delete()
    db.QtyFreezeSeed.query.delete()
    db.db_session.commit()
    monkeypatch.setattr(db, "load_freeze_qty_from_csv", lambda *a: False)
    db.ensure_qty_freeze_tables_exists()
    assert db.get_all_freeze_qty("NFO") == {}
    assert db.db_session.get(db.QtyFreezeSeed, "NFO") is None


def test_startup_and_migrate_all_correct_the_same_old_index_limits():
    """An install that never runs migrate_all gets every older index value the migration replaces."""
    import os
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "upgrade"))
    import migrate_qty_freeze_dec_2026 as migration

    data = os.path.join(os.path.dirname(db.__file__), "..", "data")
    seed = dict(db._read_freeze_csv(os.path.join(data, "qtyfreeze.csv")))
    superseded = set(db._read_freeze_csv(os.path.join(data, "qtyfreeze_superseded.csv")))

    for symbol, (new, replaces) in migration.REVISION.items():
        assert seed[symbol] == new
        if symbol == "NIFTYFPI":  # in superseded it would count as shipped, and a missing row would not be added
            continue
        assert {(symbol, old) for old in replaces} <= superseded, symbol
