"""Fork sidecar: ``/api/v1/pendingorderstatus`` (a queued order's fate) and ``/api/v1/withdrawpendingorder``."""

import os

from flask import jsonify, make_response, request
from flask_restx import Namespace, Resource
from marshmallow import Schema, ValidationError, fields, validate

from limiter import limiter
from services.pending_order_status_service import (
    get_pending_order_status,
    withdraw_pending_order,
)

API_RATE_LIMIT = os.getenv("API_RATE_LIMIT", "10 per second")
api = Namespace("pendingorderstatus", description="Pending (Action Center) order status API")


class PendingOrderStatusSchema(Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    pending_order_id = fields.Int(required=True, strict=False, validate=validate.Range(min=1))


schema = PendingOrderStatusSchema()


@api.route("/", strict_slashes=False)
class PendingOrderStatus(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """Whether a queued order was approved, rejected or is still waiting"""
        try:
            data = schema.load(request.get_json(silent=True) or {})
        except ValidationError as err:
            return make_response(jsonify({"status": "error", "message": str(err.messages)}), 400)
        _, response, status_code = get_pending_order_status(
            data["apikey"], data["pending_order_id"]
        )
        return make_response(jsonify(response), status_code)


withdraw_api = Namespace("withdrawpendingorder", description="Withdraw an own pending order")


class WithdrawPendingOrderSchema(PendingOrderStatusSchema):
    strategy = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    reason = fields.Str(required=True, validate=validate.Length(min=1, max=500))


withdraw_schema = WithdrawPendingOrderSchema()


@withdraw_api.route("/", strict_slashes=False)
class WithdrawPendingOrder(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """Reject your own still-pending order so it cannot be approved"""
        try:
            data = withdraw_schema.load(request.get_json(silent=True) or {})
        except ValidationError as err:
            return make_response(jsonify({"status": "error", "message": str(err.messages)}), 400)
        _, response, status_code = withdraw_pending_order(
            data["apikey"], data["pending_order_id"], data["strategy"], data["reason"]
        )
        return make_response(jsonify(response), status_code)
