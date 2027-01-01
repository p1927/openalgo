from marshmallow import (
    EXCLUDE,
    Schema,
    ValidationError,
    fields,
    post_load,
    pre_load,
    validate,
    validates_schema,
)

from restx_api.idempotency_key import IdempotencyKeyMixin
from utils.constants import CRYPTO_EXCHANGES, VALID_EXCHANGES


class Quantity(fields.Float):
    """A number of units. A JSON boolean is refused rather than read as 1 or 0."""

    def _deserialize(self, value, attr, data, **kwargs):
        if isinstance(value, bool):
            raise self.make_error("invalid", input=value)
        return super()._deserialize(value, attr, data, **kwargs)


class WholeNumber(Quantity):
    """A whole number of units: a fraction is refused, never rounded down."""

    def _deserialize(self, value, attr, data, **kwargs):
        number = super()._deserialize(value, attr, data, **kwargs)
        if not number.is_integer():
            raise ValidationError(f"Fractional value ({value}) is not allowed.")
        return int(number)


def order_quantity_refusal(quantity, exchange) -> str | None:
    """Why a quantity cannot be sent on this exchange, else None. For a path that loads no schema."""
    field = Quantity() if exchange in CRYPTO_EXCHANGES else WholeNumber()
    try:
        if field.deserialize(quantity) > 0:
            return None
    except ValidationError:
        pass
    return f"Quantity must be a positive whole number (fractions only on crypto), got {quantity!r}"


def _coerce_quantity_to_int(data, field="quantity"):
    """Convert an order size from float to int for non-crypto exchanges.

    Raises ValidationError if a fractional size (e.g. 1.9) is sent
    to a non-crypto exchange, since brokers like Zerodha only accept integers.
    """
    if data.get("exchange") not in CRYPTO_EXCHANGES and field in data:
        value = data[field]
        if value != int(value):
            raise ValidationError(
                {field: [f"Fractional {field} ({value}) is not allowed for non-crypto exchanges."]}
            )
        data[field] = int(value)
    return data


class OrderSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))
    symbol = fields.Str(required=True)
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    quantity = Quantity(
        required=True, validate=validate.Range(min=0, min_inclusive=False, error="Quantity must be a positive number.")
    )
    pricetype = fields.Str(
        missing="MARKET", validate=validate.OneOf(["MARKET", "LIMIT", "SL", "SL-M"])
    )
    product = fields.Str(missing="MIS", validate=validate.OneOf(["MIS", "NRML", "CNC"]))
    price = fields.Float(
        missing=0.0, validate=validate.Range(min=0, error="Price must be a non-negative number.")
    )
    trigger_price = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="Trigger price must be a non-negative number."),
    )
    disclosed_quantity = WholeNumber(
        missing=0,
        validate=validate.Range(min=0, error="Disclosed quantity must be a non-negative integer."),
    )
    underlying_ltp = fields.Float(
        missing=None, allow_none=True
    )  # Optional: passed from options order for execution reference
    # Sent by a caller that means paper: refuse rather than send live if the mode changed since.
    require_analyze = fields.Bool()
    # The replay pass a screen composed the order under (/sandbox/api/simulator/status `replay_pass`);
    # the sandbox refuses it (409) once another pass is running. Absent: follows the current pass.
    replay_pass = fields.Str(missing=None, allow_none=True)
    # Fork (absent by default): this order closes something. Checked when a queued order is
    # approved (services/reduce_only_service.py); it never skips approval.
    reduce_only = fields.Bool()

    @post_load
    def coerce_quantity(self, data, **kwargs):
        return _coerce_quantity_to_int(data)


class SmartOrderSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))
    symbol = fields.Str(required=True)
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    quantity = Quantity(
        required=True,
        validate=validate.Range(min=0, error="Quantity must be a non-negative number."),
    )
    position_size = Quantity(required=True)
    pricetype = fields.Str(
        missing="MARKET", validate=validate.OneOf(["MARKET", "LIMIT", "SL", "SL-M"])
    )
    product = fields.Str(missing="MIS", validate=validate.OneOf(["MIS", "NRML", "CNC"]))
    price = fields.Float(
        missing=0.0, validate=validate.Range(min=0, error="Price must be a non-negative number.")
    )
    trigger_price = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="Trigger price must be a non-negative number."),
    )
    disclosed_quantity = WholeNumber(
        missing=0,
        validate=validate.Range(min=0, error="Disclosed quantity must be a non-negative integer."),
    )
    # Sent by a caller that means paper: refuse rather than send live if the mode changed since.
    require_analyze = fields.Bool()

    @post_load
    def coerce_quantity(self, data, **kwargs):
        return _coerce_quantity_to_int(_coerce_quantity_to_int(data), "position_size")


class ModifyOrderSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    # A paper caller's modify: refuse rather than modify at the broker if the mode changed (D582).
    require_analyze = fields.Bool()
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))
    symbol = fields.Str(required=True)
    orderid = fields.Str(required=True)
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    product = fields.Str(required=True, validate=validate.OneOf(["MIS", "NRML", "CNC"]))
    pricetype = fields.Str(
        required=True, validate=validate.OneOf(["MARKET", "LIMIT", "SL", "SL-M"])
    )
    price = fields.Float(
        required=True, validate=validate.Range(min=0, error="Price must be a non-negative number.")
    )
    quantity = Quantity(
        required=True, validate=validate.Range(min=0, min_inclusive=False, error="Quantity must be a positive number.")
    )
    disclosed_quantity = WholeNumber(
        required=True,
        validate=validate.Range(min=0, error="Disclosed quantity must be a non-negative integer."),
    )
    trigger_price = fields.Float(
        required=True,
        validate=validate.Range(min=0, error="Trigger price must be a non-negative number."),
    )

    @post_load
    def coerce_quantity(self, data, **kwargs):
        return _coerce_quantity_to_int(data)


class CancelOrderSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    orderid = fields.Str(required=True)
    # A paper caller's cancel: refuse rather than cancel at the broker if the mode changed (D582).
    require_analyze = fields.Bool(load_default=False)


class ClosePositionSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)


class CancelAllOrderSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)


class BasketOrderItemSchema(Schema):
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))
    symbol = fields.Str(required=True)
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    quantity = Quantity(
        required=True, validate=validate.Range(min=0, min_inclusive=False, error="Quantity must be a positive number.")
    )
    pricetype = fields.Str(
        missing="MARKET", validate=validate.OneOf(["MARKET", "LIMIT", "SL", "SL-M"])
    )
    product = fields.Str(missing="MIS", validate=validate.OneOf(["MIS", "NRML", "CNC"]))
    price = fields.Float(
        missing=0.0, validate=validate.Range(min=0, error="Price must be a non-negative number.")
    )
    trigger_price = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="Trigger price must be a non-negative number."),
    )
    disclosed_quantity = WholeNumber(
        missing=0,
        validate=validate.Range(min=0, error="Disclosed quantity must be a non-negative integer."),
    )
    # Fork (absent by default): this leg closes something. Checked when a queued basket is
    # approved (services/reduce_only_service.py); it never skips approval.
    reduce_only = fields.Bool()

    @post_load
    def coerce_quantity(self, data, **kwargs):
        return _coerce_quantity_to_int(data)


class BasketOrderSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    # min=1 matches every other collection endpoint - multiquotes and
    # multioptiongreeks symbols, optionsmultiorder legs, margin positions.
    # Without it an empty list validated, the service iterated nothing and
    # returned success, so a caller whose order list came out empty was told
    # the basket had been placed. No maximum: none is documented for this
    # endpoint and none is enforced downstream, so adding one here would
    # reject baskets that work today.
    orders = fields.List(
        fields.Nested(BasketOrderItemSchema),
        required=True,
        validate=validate.Length(min=1, error="Orders must contain at least 1 item."),
    )  # List of order details
    # Carries the pass that a replay-bound caller used to prepare the whole basket.
    replay_pass = fields.Str()
    # The caller confirmed a paper order: refuse rather than send live if the mode changed since.
    require_analyze = fields.Bool(load_default=False)
    # Fork: the caller confirmed a live order: refuse rather than send to the sandbox if the mode changed since.
    require_live = fields.Bool()
    # Fork (both absent by default). stop_loss_exit asks semi-auto to send without approval;
    # reduce_only asks that a queued order still only close something when it is approved.
    # Neither is trusted: services/reduce_only_service.py proves it against the live position.
    stop_loss_exit = fields.Bool()
    reduce_only = fields.Bool()
    # Fork (absent by default): send only if the whole basket is proven to close, in every order mode.
    require_reduce_only = fields.Bool()
    # Fork: display only. Shown on the Action Center row of a queued basket; never read by order handling.
    warning = fields.Str()
    # Fork (absent by default): ISO time after which a queued entry is withdrawn, never sent
    # (services/pending_order_expiry.py). Never set on an order that closes.
    expires_at = fields.Str()


class SplitOrderSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))
    symbol = fields.Str(required=True)
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    quantity = Quantity(
        required=True,
        validate=validate.Range(min=0, min_inclusive=False, error="Total quantity must be a positive number."),
    )  # Total quantity to split
    splitsize = WholeNumber(
        required=True,
        validate=validate.Range(min=1, error="Split size must be a positive integer."),
    )  # Size of each split
    pricetype = fields.Str(
        missing="MARKET", validate=validate.OneOf(["MARKET", "LIMIT", "SL", "SL-M"])
    )
    product = fields.Str(missing="MIS", validate=validate.OneOf(["MIS", "NRML", "CNC"]))
    price = fields.Float(
        missing=0.0, validate=validate.Range(min=0, error="Price must be a non-negative number.")
    )
    trigger_price = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="Trigger price must be a non-negative number."),
    )
    disclosed_quantity = WholeNumber(
        missing=0,
        validate=validate.Range(min=0, error="Disclosed quantity must be a non-negative integer."),
    )

    @post_load
    def coerce_quantity(self, data, **kwargs):
        return _coerce_quantity_to_int(data)


class OptionsOrderSchema(IdempotencyKeyMixin, Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    underlying = fields.Str(
        required=True
    )  # Underlying symbol (NIFTY, BANKNIFTY, RELIANCE, or NIFTY28NOV24FUT)
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))  # Exchange (NSE_INDEX, NSE, BSE_INDEX, BSE, NFO, BFO)
    expiry_date = fields.Str(
        required=False
    )  # Optional if underlying includes expiry (DDMMMYY format)
    strike_int = fields.Int(
        required=False, validate=validate.Range(min=1), allow_none=True
    )  # OPTIONAL: Strike interval. If not provided, actual strikes from database will be used (RECOMMENDED for accuracy)
    offset = fields.Str(required=True)  # ATM, ITM1-ITM50, OTM1-OTM50
    option_type = fields.Str(
        required=True, validate=validate.OneOf(["CE", "PE", "ce", "pe"])
    )  # Call or Put
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    quantity = WholeNumber(
        required=True, validate=validate.Range(min=1, error="Quantity must be a positive integer.")
    )
    splitsize = WholeNumber(
        missing=0,
        validate=validate.Range(min=0, error="Split size must be a non-negative integer."),
        allow_none=True,
    )  # Optional: If > 0, splits order into multiple orders of this size
    pricetype = fields.Str(
        missing="MARKET", validate=validate.OneOf(["MARKET", "LIMIT", "SL", "SL-M"])
    )
    product = fields.Str(
        missing="MIS", validate=validate.OneOf(["MIS", "NRML"])
    )  # Options only support MIS and NRML
    price = fields.Float(
        missing=0.0, validate=validate.Range(min=0, error="Price must be a non-negative number.")
    )
    trigger_price = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="Trigger price must be a non-negative number."),
    )
    disclosed_quantity = WholeNumber(
        missing=0,
        validate=validate.Range(min=0, error="Disclosed quantity must be a non-negative integer."),
    )


class OptionsMultiOrderLegSchema(Schema):
    """Schema for a single leg in options multi-order.

    A leg names its contract one of three ways (the service resolves them in the order
    symbol, strike, offset; see services/options_multiorder_service.resolve_leg_symbol):
    an explicit option ``symbol`` (how a close leg names the exact open contract), an
    absolute ``strike``, or an ``offset`` off the live underlying.
    """

    offset = fields.Str(required=False)  # ATM, ITM1-ITM50, OTM1-OTM50
    symbol = fields.Str(required=False, validate=validate.Length(min=1, max=50))
    strike = fields.Float(
        required=False, validate=validate.Range(min=0, min_inclusive=False, error="Strike must be positive.")
    )
    exchange = fields.Str(required=False, validate=validate.OneOf(VALID_EXCHANGES))
    option_type = fields.Str(
        required=True, validate=validate.OneOf(["CE", "PE", "ce", "pe"])
    )  # Call or Put
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    quantity = WholeNumber(
        required=True, validate=validate.Range(min=1, error="Quantity must be a positive integer.")
    )
    splitsize = WholeNumber(
        missing=0,
        validate=validate.Range(min=0, error="Split size must be a non-negative integer."),
        allow_none=True,
    )  # Optional: If > 0, splits leg into multiple orders of this size
    expiry_date = fields.Str(
        required=False
    )  # Optional per-leg expiry (DDMMMYY format) - for diagonal/calendar spreads
    pricetype = fields.Str(
        missing="MARKET", validate=validate.OneOf(["MARKET", "LIMIT", "SL", "SL-M"])
    )
    product = fields.Str(
        missing="MIS", validate=validate.OneOf(["MIS", "NRML"])
    )  # Options only support MIS and NRML
    price = fields.Float(
        missing=0.0, validate=validate.Range(min=0, error="Price must be a non-negative number.")
    )
    trigger_price = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="Trigger price must be a non-negative number."),
    )
    disclosed_quantity = WholeNumber(
        missing=0,
        validate=validate.Range(min=0, error="Disclosed quantity must be a non-negative integer."),
    )

    @validates_schema
    def _leg_names_a_contract(self, data, **kwargs):
        if not (data.get("offset") or data.get("symbol") or data.get("strike") is not None):
            raise ValidationError("A leg needs one of offset, strike or symbol.", "offset")


class OptionsMultiOrderSchema(IdempotencyKeyMixin, Schema):
    """Schema for options multi-order with multiple legs sharing common underlying"""

    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    underlying = fields.Str(required=True)  # Underlying symbol (NIFTY, BANKNIFTY, RELIANCE)
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))  # Exchange (NSE_INDEX, NSE, BSE_INDEX, BSE)
    expiry_date = fields.Str(
        required=False
    )  # Optional if underlying includes expiry (DDMMMYY format)
    strike_int = fields.Int(
        required=False, validate=validate.Range(min=1), allow_none=True
    )  # Optional strike interval
    legs = fields.List(
        fields.Nested(OptionsMultiOrderLegSchema),
        required=True,
        validate=validate.Length(min=1, max=20, error="Legs must contain 1 to 20 items."),
    )


class SyntheticFutureSchema(Schema):
    """Schema for synthetic future calculation"""

    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    underlying = fields.Str(required=True)  # Underlying symbol (NIFTY, BANKNIFTY, RELIANCE)
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))  # Exchange (NSE_INDEX, NSE, BSE_INDEX, BSE)
    expiry_date = fields.Str(required=True)  # Expiry date in DDMMMYY format (e.g., 28OCT25)


class MarginPositionSchema(Schema):
    """Schema for a single position in margin calculation"""

    symbol = fields.Str(
        required=True,
        validate=validate.Length(
            min=1, max=50, error="Symbol must be between 1 and 50 characters."
        ),
    )
    exchange = fields.Str(
        required=True, validate=validate.OneOf(VALID_EXCHANGES)
    )
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    quantity = fields.Str(required=True)  # String to match API contract, validated in service layer
    product = fields.Str(required=True, validate=validate.OneOf(["MIS", "NRML", "CNC"]))
    pricetype = fields.Str(
        required=True, validate=validate.OneOf(["MARKET", "LIMIT", "SL", "SL-M"])
    )
    price = fields.Str(missing="0")  # String to match API contract
    trigger_price = fields.Str(missing="0")  # String to match API contract


class MarginCalculatorSchema(Schema):
    """Schema for margin calculator request"""

    apikey = fields.Str(
        required=True, validate=validate.Length(min=1, max=256, error="API key must be between 1 and 256 characters.")
    )
    positions = fields.List(
        fields.Nested(MarginPositionSchema),
        required=True,
        validate=validate.Length(min=1, max=50, error="Positions must contain 1 to 50 items."),
    )


class ChargesSchema(Schema):
    """Schema for the charges request: one order, as it would be placed"""

    apikey = fields.Str(
        required=True, validate=validate.Length(min=1, max=256, error="API key must be between 1 and 256 characters.")
    )
    symbol = fields.Str(
        required=True,
        validate=validate.Length(
            min=1, max=50, error="Symbol must be between 1 and 50 characters."
        ),
    )
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    product = fields.Str(required=True, validate=validate.OneOf(["MIS", "NRML", "CNC"]))
    quantity = Quantity(
        required=True,
        validate=validate.Range(min=0, min_inclusive=False, error="Quantity must be a positive number."),
    )
    # Required and above zero: charges are a share of the trade value, so a
    # MARKET order is priced at the price it is expected to trade at.
    price = fields.Float(
        required=True,
        validate=validate.Range(min=0, min_inclusive=False, error="Price must be a positive number."),
    )

    @post_load
    def coerce_quantity(self, data, **kwargs):
        return _coerce_quantity_to_int(data)


# -----------------------------------------------------------------------------
# GTT (Good Till Triggered) Schemas
# -----------------------------------------------------------------------------

def _validate_gtt_place_request(data):
    """Validate flat GTT-place fields and normalise.

    Field semantics:
        ``price``            — entry/SINGLE limit price.
        ``triggerprice_sl``  — stoploss leg trigger.
        ``stoploss``         — stoploss leg limit price.
        ``triggerprice_tg``  — target leg trigger.
        ``target``           — target leg limit price.

    SINGLE: exactly one of ``triggerprice_sl`` / ``triggerprice_tg`` must be
    non-zero; the other is cleared. The resolved trigger is stored in
    ``trigger_price`` (legacy alias) so downstream broker mappers stay simple.
    OCO: all four (``triggerprice_sl``, ``stoploss``, ``triggerprice_tg``,
    ``target``) are required, and ``triggerprice_sl < triggerprice_tg``.
    """
    trigger_type = (data.get("trigger_type") or "").upper()
    if trigger_type not in ("SINGLE", "OCO"):
        raise ValidationError({"trigger_type": ["Must be 'SINGLE' or 'OCO'."]})
    data["trigger_type"] = trigger_type

    sl_trigger = data.get("triggerprice_sl")
    tg_trigger = data.get("triggerprice_tg")

    if trigger_type == "OCO":
        stoploss = data.get("stoploss")
        target = data.get("target")
        if sl_trigger in (None, 0, 0.0):
            raise ValidationError({"triggerprice_sl": ["Required for OCO (stoploss trigger)."]})
        if stoploss in (None, 0, 0.0):
            raise ValidationError({"stoploss": ["Required for OCO (stoploss leg limit)."]})
        if tg_trigger in (None, 0, 0.0):
            raise ValidationError({"triggerprice_tg": ["Required for OCO (target trigger)."]})
        if target in (None, 0, 0.0):
            raise ValidationError({"target": ["Required for OCO (target leg limit)."]})
        if float(sl_trigger) >= float(tg_trigger):
            raise ValidationError({
                "triggerprice_sl": [
                    "Stoploss trigger must be less than target trigger (triggerprice_tg)."
                ]
            })
        # Legacy alias used by broker mappers / event payloads.
        data["trigger_price"] = float(tg_trigger)
    else:  # SINGLE — exactly one of triggerprice_sl / triggerprice_tg is the trigger.
        sl_v = float(sl_trigger) if sl_trigger not in (None, "", 0, 0.0) else 0.0
        tg_v = float(tg_trigger) if tg_trigger not in (None, "", 0, 0.0) else 0.0
        if sl_v <= 0 and tg_v <= 0:
            raise ValidationError({
                "triggerprice_sl": [
                    "SINGLE GTT requires a positive triggerprice_sl or triggerprice_tg."
                ]
            })
        resolved = sl_v if sl_v > 0 else tg_v
        data["triggerprice_sl"] = sl_v if sl_v > 0 else None
        data["triggerprice_tg"] = tg_v if sl_v <= 0 else None
        data["stoploss"] = None
        data["target"] = None
        data["trigger_price"] = resolved  # legacy alias

    exchange = data.get("exchange")
    qty = data.get("quantity")
    if qty is not None and exchange and exchange not in CRYPTO_EXCHANGES:
        if qty != int(qty):
            raise ValidationError({
                "quantity": [f"Fractional quantity ({qty}) is not allowed for non-crypto exchanges."]
            })
        data["quantity"] = int(qty)

    data["action"] = data["action"].upper()
    return data


class PlaceGTTOrderSchema(IdempotencyKeyMixin, Schema):
    """Schema for placing a GTT in the flat shape.

    Required fields (all GTTs): apikey, strategy, trigger_type ('SINGLE' or
    'OCO'), exchange, symbol, action, product, quantity, pricetype, price.

    Trigger fields:
        ``triggerprice_sl`` — stoploss leg trigger
        ``triggerprice_tg`` — target leg trigger
        ``stoploss``        — stoploss leg limit (OCO only)
        ``target``          — target leg limit (OCO only)

    SINGLE: pass exactly one of triggerprice_sl / triggerprice_tg (the other
    may be 0 or omitted). OCO: all four are required.

    ``last_price`` is fetched server-side from the quotes API and should not
    be sent by clients.
    """

    class Meta:
        unknown = EXCLUDE

    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    trigger_type = fields.Str(required=True)
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))
    symbol = fields.Str(required=True)
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    product = fields.Str(
        required=True,
        validate=validate.OneOf(
            ["NRML", "CNC"],
            error="GTT supports only CNC (delivery) or NRML (overnight F&O); MIS is intraday-only.",
        ),
    )
    quantity = Quantity(
        required=True,
        validate=validate.Range(min=0, min_inclusive=False, error="Quantity must be a positive number."),
    )
    pricetype = fields.Str(missing="LIMIT", validate=validate.OneOf(["LIMIT", "MARKET"]))
    price = fields.Float(
        required=True,
        validate=validate.Range(min=0, error="Price must be a non-negative number."),
    )
    triggerprice_sl = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="triggerprice_sl must be non-negative."),
    )
    triggerprice_tg = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="triggerprice_tg must be non-negative."),
    )
    stoploss = fields.Float(missing=None, allow_none=True)
    target = fields.Float(missing=None, allow_none=True)
    expires_at = fields.Str(missing=None, allow_none=True)
    # A Sandbox screen's assertion: refused (409) rather than placed live, as on placeorder.
    require_analyze = fields.Bool()
    # The replay pass the screen composed the GTT under; see OrderSchema.replay_pass.
    replay_pass = fields.Str(missing=None, allow_none=True)

    @pre_load
    def coerce_empty_to_none(self, data, **kwargs):
        if isinstance(data, dict):
            for key in ("stoploss", "target", "triggerprice_sl", "triggerprice_tg"):
                if data.get(key) == "":
                    data[key] = None if key in ("stoploss", "target") else 0.0
        return data

    @post_load
    def post_process(self, data, **kwargs):
        return _validate_gtt_place_request(data)


class ModifyGTTOrderSchema(IdempotencyKeyMixin, Schema):
    """Schema for modifying an active GTT in the flat shape.

    Same fields as :class:`PlaceGTTOrderSchema`, plus ``trigger_id``. Modify
    is a full replacement: the broker's PUT semantics replace trigger prices,
    last price, and order params atomically.
    """

    class Meta:
        unknown = EXCLUDE

    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    trigger_id = fields.Str(required=True, validate=validate.Length(min=1))
    trigger_type = fields.Str(required=True)
    exchange = fields.Str(required=True, validate=validate.OneOf(VALID_EXCHANGES))
    symbol = fields.Str(required=True)
    action = fields.Str(required=True, validate=validate.OneOf(["BUY", "SELL", "buy", "sell"]))
    product = fields.Str(
        required=True,
        validate=validate.OneOf(
            ["NRML", "CNC"],
            error="GTT supports only CNC (delivery) or NRML (overnight F&O); MIS is intraday-only.",
        ),
    )
    quantity = Quantity(
        required=True,
        validate=validate.Range(min=0, min_inclusive=False, error="Quantity must be a positive number."),
    )
    pricetype = fields.Str(missing="LIMIT", validate=validate.OneOf(["LIMIT", "MARKET"]))
    price = fields.Float(
        required=True,
        validate=validate.Range(min=0, error="Price must be a non-negative number."),
    )
    triggerprice_sl = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="triggerprice_sl must be non-negative."),
    )
    triggerprice_tg = fields.Float(
        missing=0.0,
        validate=validate.Range(min=0, error="triggerprice_tg must be non-negative."),
    )
    stoploss = fields.Float(missing=None, allow_none=True)
    target = fields.Float(missing=None, allow_none=True)
    # Refused (409) rather than modified live, as on placegttorder.
    require_analyze = fields.Bool()

    @pre_load
    def coerce_empty_to_none(self, data, **kwargs):
        if isinstance(data, dict):
            for key in ("stoploss", "target", "triggerprice_sl", "triggerprice_tg"):
                if data.get(key) == "":
                    data[key] = None if key in ("stoploss", "target") else 0.0
        return data

    @post_load
    def post_process(self, data, **kwargs):
        return _validate_gtt_place_request(data)


class CancelGTTOrderSchema(IdempotencyKeyMixin, Schema):
    """Schema for cancelling an active GTT."""

    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    strategy = fields.Str(required=True)
    trigger_id = fields.Str(required=True, validate=validate.Length(min=1))


class GTTOrderBookSchema(Schema):
    """Schema for listing GTT triggers for a user.

    ``status`` defaults to ``active``, the shape every consumer relied on before
    the field existed. ``all`` adds the history (triggered, cancelled, expired,
    rejected) so a caller can see what fired and what it produced.
    """

    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    status = fields.Str(load_default="active", validate=validate.OneOf(["active", "all"]))
