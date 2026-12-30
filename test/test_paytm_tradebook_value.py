"""Paytm's trade book values a completed order by its quantity, and no other order at all."""

from broker.paytm.mapping.order_data import transform_tradebook_data


def test_a_completed_order_is_worth_its_whole_quantity():
    [trade] = transform_tradebook_data(
        [
            {
                "display_status": "Successful",
                "quantity": 75,
                "remaining_quantity": 0,
                "avg_traded_price": 10.0,
            }
        ]
    )
    assert trade["trade_value"] == 750.0


def test_an_unfinished_order_has_no_known_value():
    rows = [
        {
            "display_status": status,
            "quantity": 75,
            "remaining_quantity": 25,
            "avg_traded_price": 10.0,
        }
        for status in ("Pending", "Cancelled", "Rejected")
    ]
    rows.append({"display_status": "Successful", "quantity": 75})  # no price stated
    assert [t["trade_value"] for t in transform_tradebook_data(rows)] == [None] * 4
