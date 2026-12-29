# Pending order status

What became of an order that semi-auto mode queued in the Action Center. Read only: it cannot
approve, reject or modify anything, and it returns only orders of the API key's own user.

```http
POST /api/v1/pendingorderstatus
```

```json
{"apikey": "<your_app_apikey>", "pending_order_id": 42}
```

```json
{
  "status": "success",
  "data": {
    "pending_order_id": 42,
    "api_type": "basketorder",
    "order_status": "approved",
    "broker_status": "open",
    "broker_order_ids": ["240101000001"],
    "broker_order_ids_truncated": false,
    "rejected_reason": null,
    "strategy": "Python",
    "orders": [{"symbol": "BHEL", "exchange": "NSE", "action": "BUY", "quantity": 1}]
  }
}
```

`order_status` is `pending`, `approved` or `rejected`. An approved order with no broker order id
and no `broker_status` is still being sent. A broker order id is not a fill: read the order book.
`broker_status` `blocked` means a queued close no longer reduced the position and nothing was sent.
`no_orders` (baskets) means every leg was answered with an error, or the basket was refused before
sending: nothing was placed. `rejected` without order ids may hide a send with an unknown outcome.
Unknown ids, and another user's ids, answer 404.

## Exits on `/basketorder`

Two optional booleans, both checked against the live position and never trusted:

- `stop_loss_exit`: in semi-auto mode the basket is sent without approval only when every leg is a
  MARKET order that reduces the position held, counting exits already in flight. Otherwise the
  answer is 409 with `error_code` `stop_loss_not_verified` and nothing is sent or queued.
- `reduce_only`: a queued basket is checked when it is approved: each leg must still reduce the
  position (any price type, since a person approved it). On a basket that also opens something, set
  it on the closing legs only (`orders[].reduce_only`); a refusal sends none of the basket.

## Withdraw

```http
POST /api/v1/withdrawpendingorder
{"apikey": "...", "pending_order_id": 12, "strategy": "my-strategy", "reason": "position already closed"}
```

Rejects your own order while it is still pending, so it cannot be approved. It never places or approves anything.
`404` when the id or strategy does not match, `409` when the order is no longer pending.
