import os

from flask import Response, jsonify, make_response, request, stream_with_context
from flask_restx import Namespace, Resource

from limiter import limiter
from services.scheduler_registry_service import (
    list_scheduler_registry,
    pause_scheduler_job,
    resume_scheduler_job,
    stream_scheduler_run_log,
    trigger_scheduler_job_now,
    validate_stream_access,
)
from utils import stream_registry
from utils.logging import get_logger

API_RATE_LIMIT = os.getenv("API_RATE_LIMIT", "10 per second")
api = Namespace("scheduler/registry", description="Aggregated scheduler registry API")

logger = get_logger(__name__)

#: Under gthread each open tail holds a request thread, so only this many at once.
LOG_STREAM_MAX = 6
_STREAM_KIND = "scheduler_log_sse"


@api.route("/", strict_slashes=False)
class SchedulerRegistry(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """List every job across openalgo's scheduler instances."""
        try:
            data = request.json or {}
            _ok, response_data, status_code = list_scheduler_registry(data.get("apikey"))
            return make_response(jsonify(response_data), status_code)
        except Exception:
            logger.exception("Unexpected error in scheduler registry listing endpoint")
            return make_response(
                jsonify({"status": "error", "message": "An unexpected error occurred"}), 500
            )


@api.route("/pause", strict_slashes=False)
class SchedulerRegistryPause(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """Pause a single job on one of openalgo's scheduler instances."""
        try:
            data = request.json or {}
            _ok, response_data, status_code = pause_scheduler_job(
                data.get("apikey"), data.get("source"), data.get("job_id")
            )
            return make_response(jsonify(response_data), status_code)
        except Exception:
            logger.exception("Unexpected error in scheduler registry pause endpoint")
            return make_response(
                jsonify({"status": "error", "message": "An unexpected error occurred"}), 500
            )


@api.route("/resume", strict_slashes=False)
class SchedulerRegistryResume(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """Resume a single job on one of openalgo's scheduler instances."""
        try:
            data = request.json or {}
            _ok, response_data, status_code = resume_scheduler_job(
                data.get("apikey"), data.get("source"), data.get("job_id")
            )
            return make_response(jsonify(response_data), status_code)
        except Exception:
            logger.exception("Unexpected error in scheduler registry resume endpoint")
            return make_response(
                jsonify({"status": "error", "message": "An unexpected error occurred"}), 500
            )


@api.route("/trigger", strict_slashes=False)
class SchedulerRegistryTrigger(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """Trigger a single job on one of openalgo's scheduler instances to run now."""
        try:
            data = request.json or {}
            _ok, response_data, status_code = trigger_scheduler_job_now(
                data.get("apikey"), data.get("source"), data.get("job_id")
            )
            return make_response(jsonify(response_data), status_code)
        except Exception:
            logger.exception("Unexpected error in scheduler registry trigger endpoint")
            return make_response(
                jsonify({"status": "error", "message": "An unexpected error occurred"}), 500
            )


@api.route("/<string:source>/<string:job_id>/stream", strict_slashes=False)
class SchedulerRegistryStream(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def get(self, source, job_id):
        """Live-log-tail SSE for one Flow/Historify job.

        apikey arrives as a query param (``?apikey=...``), not the JSON body
        the other routes on this namespace use — an ``EventSource`` can't
        send a request body or a custom header. Matches this project's own
        documented pattern for platforms that can't set headers (see
        CLAUDE.md's "External platforms ... send API keys in the JSON body
        or URL query params").
        """
        ok, message = validate_stream_access(request.args.get("apikey"), source)
        if not ok:
            return make_response(jsonify({"status": "error", "message": message}), 403)
        ticket = stream_registry.admit(_STREAM_KIND, stream_registry.enforced_limit(LOG_STREAM_MAX))
        if ticket is None:
            message = "Too many windows are showing a live log. Close one and try again."
            return make_response(jsonify({"status": "error", "message": message}), 503)

        def frames():
            try:
                yield from stream_scheduler_run_log(job_id)
            finally:
                ticket.release()

        response = Response(
            stream_with_context(frames()),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        # A generator never started (the client left first) never runs its finally.
        response.call_on_close(ticket.release)
        return response
