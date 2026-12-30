"""An API key that cannot be read is not "no key": nothing may mint over it."""

from unittest.mock import patch

import pytest

import utils.trade_api_key_sync as trade_api_key_sync
from database import auth_db


class _Row:
    api_key_encrypted = "not a fernet token"


@pytest.mark.parametrize("stored", [RuntimeError("database is locked"), _Row()])
def test_unreadable_key_raises_and_a_login_does_not_replace_it(stored):
    with patch.object(auth_db, "ApiKeys") as keys, patch.object(auth_db, "upsert_api_key") as upsert:
        first = keys.query.filter_by.return_value.first
        if isinstance(stored, Exception):
            first.side_effect = stored
        else:
            first.return_value = stored

        with pytest.raises(auth_db.ApiKeyUnreadable):
            auth_db.get_api_key_for_tradingview("someuser")
        trade_api_key_sync.sync_api_key_to_trade("someuser")

    upsert.assert_not_called()
