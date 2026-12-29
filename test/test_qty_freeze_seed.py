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
